"""Train an explicit evidence decision over a shared, public-data executor."""

import argparse
import random
import re
import time
from dataclasses import asdict, dataclass
from importlib.metadata import version
from pathlib import Path

import torch
import torch.nn.functional as F

from tracemedic.constrained_incidents.environment import PROFILE_TEXT, TARGETED, ConstrainedEnv
from tracemedic.constrained_incidents.scenarios import Scenario, generate
from tracemedic.models import ModelAction, ToolResult
from tracemedic.rl_incidents.data import sha256_file, write_json, write_jsonl
from tracemedic.rl_incidents.policy import (
    MODEL_ID,
    REVISION,
    restore_adapter_weights,
)
from tracemedic.rl_incidents.policy import (
    load_policy as load_lm_policy,
)
from tracemedic.rl_incidents.training import _adapter_tensors, _change_stats
from tracemedic.structured_incidents.policy import StructuredEpisode
from tracemedic.structured_incidents.training import _step

CHOICES = ("seek", "conclude")
SOURCE_MODES = ("clean", "stale", "conflict-transient", "missing")
STAGE = "evidence-gate"
SYSTEM = (
    "Assess the current incident row R0 using only the observed table and history below. "
    "A: seek the signed ticket to identify the current key when the observations do not "
    "establish a single current key. B: conclude that the observations are enough to continue "
    "to repair, when a current key and its history mapping are established. "
    "An old report is not a second current observation. Choose A or B."
)


class EvidenceGate:
    def __init__(self, backbone):
        self.backbone = backbone
        self.model = backbone.model
        self.device = backbone.device
        self.tokenizer = backbone.tokenizer
        self.max_context = backbone.max_context
        backbone.choice_tokens = backbone.choice_tokens[: len(CHOICES)]

    def encode(self, episode: StructuredEpisode) -> list[int]:
        observed = "\n".join(episode.transcript)
        prompt = self.tokenizer.apply_chat_template(
            [
                {"role": "system", "content": SYSTEM},
                {
                    "role": "user",
                    "content": f"{episode.env.prompt}\n\nObserved tools:\n{observed}",
                },
            ],
            tokenize=False,
            add_generation_prompt=True,
            enable_thinking=False,
        )
        inputs = self.tokenizer.encode(prompt + "Evidence decision:", add_special_tokens=False)
        if len(inputs) > self.max_context:
            raise ValueError(f"{episode.env.scenario.id} needs {len(inputs)} tokens")
        return inputs

    def logits(self, inputs: list[list[int]]) -> torch.Tensor:
        return self.backbone.logits(inputs)


def load_gate(
    adapter: Path | str,
    *,
    trainable: bool = False,
    model_id: str = MODEL_ID,
    revision: str = REVISION,
    max_context: int = 3072,
) -> EvidenceGate:
    model = load_lm_policy(
        model_id, revision, adapter=adapter, trainable=trainable, max_context=max_context
    )
    return EvidenceGate(model)


def _act(ep: StructuredEpisode, max_turns: int, name: str, **args) -> ToolResult | None:
    if len(ep.env.trace) >= max_turns:
        return None
    action = ModelAction(name=name, arguments=args)
    ep.event("rule_action", action.name, action.model_dump())
    result = ep.env.step(action.name, action.arguments)
    ep.transcript.append(f"{action.name} {action.arguments} -> {ep.env.observation(result)}")
    ep.event("tool_result", name, ep.env.trace[-1]["data"], role="tool")
    return result


@dataclass
class GateSession:
    episode: StructuredEpisode
    started: float
    scope: str
    table: ToolResult | None
    history: ToolResult | None
    gate_decision: str | None = None
    gate_tokens: int = 0
    gate_latency_ms: float = 0.0
    stopped: str | None = None

    @property
    def ready(self):
        return bool(
            self.scope != "missing"
            and self.table is not None
            and self.table.ok
            and self.history is not None
            and self.history.ok
        )

    def record(self) -> dict:
        record = self.episode.record()
        score = record["score"]
        score["evidence_decision"] = self.gate_decision
        score["evidence_decision_correct"] = (
            None
            if self.gate_decision is None
            else (self.gate_decision == "seek") == score["extra_needed"]
        )
        if self.stopped is not None:
            record["status"] = self.stopped
        model_calls = int(self.gate_tokens > 0)
        record["metrics"].update(
            model_calls=model_calls,
            decoder_forwards=model_calls,
            input_tokens=self.gate_tokens,
            output_tokens=model_calls,
            usage_complete=True,
            model_latency_ms=round(self.gate_latency_ms, 3),
            context_peak_tokens=self.gate_tokens,
        )
        return record


def _prepare(case: Scenario, max_turns: int) -> GateSession:
    started = time.perf_counter()
    ep = StructuredEpisode(ConstrainedEnv(case))
    scope = re.search(r"Target: (A|B|C|missing)\.", ep.env.prompt).group(1)
    if scope == "missing":
        _act(ep, max_turns, "query", source="table", window=1, filter="A")
        _act(ep, max_turns, "clarify", field="scope")
        return GateSession(ep, started, scope, None, None)
    table = _act(ep, max_turns, "query", source="table", window=1, filter=scope)
    if table is not None and table.data.get("transient"):
        table = _act(ep, max_turns, "query", source="table", window=1, filter=scope)
    history = _act(ep, max_turns, "query", source="history", window=1, filter=scope)
    return GateSession(ep, started, scope, table, history)


def _resolve(
    item: GateSession,
    decision: str,
    max_turns: int,
    *,
    forced: bool = False,
    margin: float | None = None,
) -> None:
    scope = item.scope
    ep = item.episode
    item.gate_decision = decision
    ep.event(
        "evidence_decision", decision, {"decision": decision, "forced": forced, "margin": margin}
    )
    key = item.table.data.get("current_key")
    if decision == "seek":
        ticket = _act(ep, max_turns, "query", source="ticket", window=1, filter=scope)
        if ticket is None:
            return
        key = ticket.data.get("current_key") if ticket.ok else None
    cause = item.history.data["marker_causes"].get(key)
    if cause not in TARGETED:
        ep.event("evidence_unresolved", "No observed current key maps to a known cause", {})
        item.stopped = "evidence_inconclusive"
        return
    prompt = ep.env.prompt
    audit = any(entry["audit"] in prompt for entry in PROFILE_TEXT.values())
    approved = "Rebuild approved: yes." in prompt
    strategy = "rebuild" if audit and approved else TARGETED[cause]
    repair = _act(ep, max_turns, "repair", strategy=strategy, filter=scope)
    if repair is None:
        return
    if not repair.ok:
        item.stopped = "repair_rejected"
        return
    windows_text = re.search(r"Verify windows: ([1-4, ]+)\.", prompt).group(1)
    for window in map(int, windows_text.split(", ")):
        verified = _act(ep, max_turns, "verify", window=window, filter=scope)
        if verified is None:
            return
        if not verified.data.get("passed", False):
            item.stopped = "verification_failed"
            return
    _act(ep, max_turns, "finish", cause=cause)


@torch.no_grad()
def run_gate_cases(
    gate: EvidenceGate | None,
    scenarios: list[Scenario],
    *,
    max_turns: int = 14,
    force_seek: bool = False,
) -> list[dict]:
    """Use one batched decision and the same public-data executor in either arm."""
    if max_turns < 1:
        raise ValueError("max_turns must be positive")
    if (gate is None) != force_seek:
        raise ValueError("Provide a gate, or run the matched forced-seek executor")
    sessions = [_prepare(case, max_turns) for case in scenarios]
    ready = [item for item in sessions if item.ready and len(item.episode.env.trace) < max_turns]
    if force_seek:
        for item in ready:
            _resolve(item, "seek", max_turns, forced=True)
            item.episode.latency_s = time.perf_counter() - item.started
    elif ready:
        gate.model.eval()
        started = time.perf_counter()
        inputs = [gate.encode(item.episode) for item in ready]
        logits = gate.logits(inputs).cpu()
        latency_ms = (time.perf_counter() - started) * 1000
        for item, prompt, values in zip(ready, inputs, logits.tolist(), strict=True):
            item.gate_tokens = len(prompt)
            item.gate_latency_ms = latency_ms
            margin = values[0] - values[1]
            _resolve(item, "seek" if margin >= 0 else "conclude", max_turns, margin=margin)
            item.episode.latency_s = time.perf_counter() - item.started
    for item in sessions:
        if not item.episode.latency_s:
            item.episode.latency_s = time.perf_counter() - item.started
    return [item.record() for item in sessions]


def _examples(gate: EvidenceGate, split: str, count: int, seed: int):
    fixtures = [
        case
        for index, mode in enumerate(SOURCE_MODES)
        for case in generate(split, count, seed + 17293 * index, stress=mode)
    ]
    return [
        (gate.encode(_prepare(case, 14).episode), int(not case.extra_needed), case)
        for case in fixtures
    ]


def _accuracy(gate, examples, batch_size):
    gate.model.eval()
    with torch.no_grad():
        return sum(
            int(prediction == target)
            for start in range(0, len(examples), batch_size)
            for prediction, (_, target, _) in zip(
                gate.logits([prompt for prompt, _, _ in examples[start : start + batch_size]])
                .argmax(dim=-1)
                .tolist(),
                examples[start : start + batch_size],
                strict=True,
            )
        )


def _save_gate(gate, directory, before, probes) -> dict:
    gate.model.eval()
    after = _adapter_tensors(gate)
    change = _change_stats(before, after)
    gate.model.save_pretrained(directory, safe_serialization=True)
    with torch.no_grad():
        expected = gate.logits(probes)
        gate.model.load_adapter(directory, adapter_name="reload_check", low_cpu_mem_usage=True)
        restore_adapter_weights(gate.model, directory, "reload_check")
        gate.model.set_adapter("reload_check")
        gate.model.eval()
        reloaded = gate.logits(probes)
    stats = _change_stats(after, _adapter_tensors(gate, "reload_check"))
    return {
        **change,
        "reload_exact_tensors": stats["changed_tensors"] == 0,
        "reload_max_probe_logit_delta": (expected - reloaded).abs().max().item(),
        "adapter_sha256": sha256_file(directory / "adapter_model.safetensors"),
    }


def train_gate(args) -> dict:
    if min(args.steps, args.batch_size, args.count_per_family) < 1 or args.learning_rate <= 0:
        raise ValueError("Training budget and learning rate must be positive")
    from tracemedic.constrained_incidents.evaluation import _verified_adapter

    parent, parent_sha = _verified_adapter(args.parent)
    if parent["stage"] != "sft" or parent["experiment"] != "constrained-incidents":
        raise ValueError("Train the evidence gate from the released constraints SFT checkpoint")
    if (parent["config"]["model_id"], parent["config"]["revision"]) != (MODEL_ID, REVISION):
        raise ValueError("The parent SFT model and revision do not match")
    from tracemedic.constrained_incidents.evaluation import _verified_adapter

    parent, actual_parent = _verified_adapter(args.parent)
    if actual_parent != parent_sha or parent["stage"] != "sft":
        raise ValueError("Evidence training requires the verified SFT adapter")

    args.output.mkdir(parents=True, exist_ok=False)
    started = time.perf_counter()
    torch.manual_seed(args.seed)
    rng = random.Random(args.seed)
    gate = load_gate(args.parent, trainable=True)
    before = _adapter_tensors(gate)
    train = _examples(gate, "train", args.count_per_family, args.data_seed)
    dev = _examples(gate, "dev", 3, args.data_seed + 1)
    dataset = {}
    for split, rows in (("train", train), ("dev", dev)):
        path = args.output / f"{split}.jsonl"
        write_jsonl(
            path,
            [{"scenario": asdict(case), "decision": CHOICES[target]} for _, target, case in rows],
        )
        dataset[split] = {
            "count": len(rows),
            "seek": sum(target == 0 for _, target, _ in rows),
            "sha256": sha256_file(path),
        }
    before_dev = _accuracy(gate, dev, args.batch_size)
    optimizer = torch.optim.AdamW(
        [p for p in gate.model.parameters() if p.requires_grad],
        lr=args.learning_rate,
        weight_decay=0.0,
    )
    batches = []
    while len(batches) < args.steps:
        order = rng.sample(train, len(train))
        batches.extend(
            order[start : start + args.batch_size]
            for start in range(0, len(order), args.batch_size)
        )
    gate.model.train()
    updates = []
    total_examples = tokens = 0
    for step, batch in enumerate(batches[: args.steps], 1):
        inputs, labels, _ = zip(*batch, strict=True)
        optimizer.zero_grad(set_to_none=True)
        logits = gate.logits(list(inputs))
        targets = torch.tensor(labels, device=gate.device)
        loss = F.cross_entropy(logits, targets)
        loss.backward()
        norm = _step(gate, optimizer)
        total_examples += len(batch)
        tokens += sum(map(len, inputs))
        updates.append({"step": step, "loss": loss.item(), "grad_norm": norm})
        if step % 16 == 0:
            print(f"{STAGE} {step}/{args.steps} updates", flush=True)
    after_dev = _accuracy(gate, dev, args.batch_size)
    config = {
        "seed": args.seed,
        "steps": args.steps,
        "batch_size": args.batch_size,
        "learning_rate": args.learning_rate,
        "count_per_family": args.count_per_family,
        "data_seed": args.data_seed,
        "model_id": MODEL_ID,
        "revision": REVISION,
    }
    write_jsonl(args.output / "updates.jsonl", updates)
    conf = args.output / "config.json"
    write_json(conf, config)
    checkpoint = _save_gate(gate, args.output, before, [entry[0] for entry in dev[:4]])
    report = {
        "experiment": "decision-incidents",
        "stage": STAGE,
        "config": config,
        "config_sha256": sha256_file(conf),
        "data": dataset,
        "source_adapter_sha256": parent_sha,
        "training": {
            "optimizer_updates": args.steps,
            "examples_seen": total_examples,
            "input_tokens": tokens,
            "dev_before_correct": before_dev,
            "dev_after_correct": after_dev,
            "dev_count": len(dev),
        },
        "checkpoint": checkpoint,
        "seconds": time.perf_counter() - started,
        "hardware": {
            "device": str(gate.device),
            "versions": {
                package: version(package) for package in ("torch", "transformers", "peft")
            },
        },
    }
    write_json(args.output / "checkpoint.json", report)
    if (
        not checkpoint["changed_tensors"]
        or not checkpoint["reload_exact_tensors"]
        or checkpoint["reload_max_probe_logit_delta"] > 1e-5
    ):
        raise RuntimeError("Gate checkpoint did not pass update and reload verification")
    return report


def add_commands(subparsers):
    parser = subparsers.add_parser("train", help="Train the explicit evidence-gate LoRA.")
    parser.add_argument("--parent", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=3407)
    parser.add_argument("--steps", type=int, default=96)
    parser.add_argument("--batch-size", type=int, default=4)
    parser.add_argument("--learning-rate", type=float, default=7e-5)
    parser.add_argument("--count-per-family", type=int, default=8)
    parser.add_argument("--data-seed", type=int, default=7823)
    parser.set_defaults(func=train_gate)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_commands(parser.add_subparsers(dest="command", required=True))
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
