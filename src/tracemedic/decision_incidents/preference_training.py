"""Learn a counterfactual repair preference from matched lawful profile pairs."""

import argparse
import gc
import json
import random
import time
from dataclasses import asdict
from pathlib import Path

import torch
import torch.nn.functional as F

from tracemedic.constrained_incidents.evaluation import _verified_adapter
from tracemedic.decision_incidents.policy import load_preference_policy
from tracemedic.decision_incidents.preferences import PreferenceEnv, generate_pairs, repair_examples
from tracemedic.decision_incidents.prior_replay import SFT_SHA
from tracemedic.rl_incidents.data import sha256_file, write_json, write_jsonl
from tracemedic.rl_incidents.training import _adapter_tensors
from tracemedic.structured_incidents.policy import StructuredEpisode
from tracemedic.structured_incidents.training import _save, _step


def _render_pairs(policy, pairs):
    rendered = []
    for pair in pairs:
        rows, trace = [], []
        for example in repair_examples(pair):
            episode = StructuredEpisode(PreferenceEnv(example.scenario))
            for action in example.evidence:
                policy.apply(episode, action)
            if not episode.env.repair_allowed(example.repair):
                raise ValueError("A training contrast must consist of authorized alternatives")
            rows.append(policy.demonstration(episode, example.repair))
            trace.append(
                {
                    "scenario": asdict(example.scenario),
                    "prefix": [action.model_dump(exclude_none=True) for action in example.evidence],
                    "repair": example.repair.model_dump(exclude_none=True),
                }
            )
        if (
            len(rows) != 2
            or rows[0].slots != rows[1].slots
            or rows[0].values[1] == rows[1].values[1]
        ):
            raise ValueError("A training contrast must require different repair strategies")
        rendered.append((rows, {"pair": pair.id, "examples": trace}))
    return rendered


def pair_loss(policy, decisions, cfg):
    logits = policy.logits([decision.inputs for decision in decisions])
    strategy = decisions[0].slots[1]
    expected = torch.tensor([decision.values[1] for decision in decisions], device=policy.device)
    choice_logits = logits[:, strategy]
    cross_entropy = F.cross_entropy(choice_logits, expected)
    # Opposite labels on the same incident make the margin depend on profile.
    margins = choice_logits.gather(1, expected[:, None]) - choice_logits.gather(
        1, expected.flip(0)[:, None]
    )
    contrast = F.softplus(1.0 - margins).mean()
    anchors = []
    for i, decision in enumerate(decisions):
        slots = (decision.slots[0], decision.slots[2])
        targets = torch.tensor((decision.values[0], decision.values[2]), device=policy.device)
        anchors.append(F.cross_entropy(logits[i, slots, :], targets))
    anchor = torch.stack(anchors).mean()
    return cross_entropy + cfg["contrast_weight"] * contrast + cfg["anchor_weight"] * anchor


def train(args):
    cfg = json.loads(args.config.read_bytes())
    if args.seed not in (cfg["first_seed"], cfg["second_seed"]):
        raise ValueError("Use one of the two frozen training seeds")
    parent, parent_sha = _verified_adapter(args.parent)
    if parent_sha != SFT_SHA or parent["stage"] != "sft":
        raise ValueError("Expected the released e6a4450 SFT checkpoint")
    if min(cfg["steps"], cfg["count_per_family"]) < 1 or cfg["learning_rate"] <= 0:
        raise ValueError("Invalid training budget")
    args.output.mkdir(parents=True, exist_ok=False)
    started = time.perf_counter()
    torch.manual_seed(args.seed)
    randomizer = random.Random(args.seed)
    policy = load_preference_policy(
        cfg["model_id"],
        cfg["revision"],
        args.parent,
        trainable=True,
        max_context=cfg["max_context"],
    )
    before = _adapter_tensors(policy)
    pairs = generate_pairs("train", count_per_family=cfg["count_per_family"], seed=cfg["data_seed"])
    if any(pair.fast.split != "train" or pair.audit.split != "train" for pair in pairs):
        raise ValueError("Only training pairs may enter optimization")
    rendered = _render_pairs(policy, pairs)
    write_jsonl(args.output / "pairs.jsonl", (row for _, row in rendered))
    optimizer = torch.optim.AdamW(
        [p for p in policy.model.parameters() if p.requires_grad],
        lr=cfg["learning_rate"],
        weight_decay=0.0,
    )
    indices = list(range(len(rendered)))
    tokens = 0
    with (args.output / "updates.jsonl").open("w", encoding="utf-8", newline="\n") as log:
        for step in range(cfg["steps"]):
            if step % len(indices) == 0:
                randomizer.shuffle(indices)
            batch, record = rendered[indices[step % len(indices)]]
            optimizer.zero_grad(set_to_none=True)
            loss = pair_loss(policy, batch, cfg)
            loss.backward()
            norm = _step(policy, optimizer)
            tokens += sum(len(decision.inputs) for decision in batch)
            print(
                json.dumps(
                    {
                        "step": step + 1,
                        "pair": record["pair"],
                        "loss": loss.item(),
                        "grad_norm": norm,
                    }
                ),
                file=log,
                flush=True,
            )
            if (step + 1) % 40 == 0:
                print(f"seed {args.seed}: {step + 1}/{cfg['steps']} updates", flush=True)
    del optimizer
    gc.collect()
    ckpt = _save(policy, args.output, before, rendered[0][0][0].inputs)
    hardware = {"device": str(policy.device)}
    if policy.device.type == "cuda":
        hardware.update(
            {
                "gpu": torch.cuda.get_device_name(),
                "cuda": torch.version.cuda,
                "gpu_peak_allocated_bytes": torch.cuda.max_memory_allocated(),
                "gpu_peak_reserved_bytes": torch.cuda.max_memory_reserved(),
            }
        )
    metadata = {
        "experiment": "decision-incidents",
        "stage": "paired-preference",
        "config": {**cfg, "seed": args.seed},
        "config_sha256": sha256_file(args.config),
        "data": {"pairs": len(pairs), "sha256": sha256_file(args.output / "pairs.jsonl")},
        "source_adapter_sha256": parent_sha,
        "training": {
            "optimizer_updates": cfg["steps"],
            "pairs_seen": cfg["steps"],
            "distinct_pairs": len(pairs),
            "input_tokens": tokens,
        },
        "checkpoint": ckpt,
        "hardware": hardware,
        "seconds": time.perf_counter() - started,
    }
    write_json(args.output / "checkpoint.json", metadata)
    print(json.dumps(metadata), flush=True)
    if (
        not ckpt["changed_tensors"]
        or not ckpt["reload_exact_tensors"]
        or ckpt["reload_max_probe_logit_delta"] > 1e-5
    ):
        raise RuntimeError("The paired adapter failed its update or reload check")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--parent", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--seed", type=int, required=True)
    train(parser.parse_args())


if __name__ == "__main__":
    main()
