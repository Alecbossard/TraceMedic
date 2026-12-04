"""Supervised warm-up and grouped on-policy training from verified local adapters."""

import gc
import json
import platform
import random
import statistics
import time
from dataclasses import asdict, replace
from importlib.metadata import version
from pathlib import Path

import torch

from tracemedic.constrained_incidents.environment import ConstrainedEnv, oracle_actions
from tracemedic.constrained_incidents.policy import load_policy
from tracemedic.constrained_incidents.scenarios import TRAIN_FAMILIES, Scenario, generate
from tracemedic.models import ModelAction
from tracemedic.rl_incidents.data import read_jsonl, sha256_file, write_json, write_jsonl
from tracemedic.rl_incidents.training import TrainingConfig, _adapter_tensors
from tracemedic.structured_incidents.policy import StructuredEpisode
from tracemedic.structured_incidents.training import _save, _selected, _step

EXPERIMENT = "constrained-incidents"
STAGES = ("sft", "constrained", "bonus", "conditional")
PRIOR_SFT_SHA256 = "caf3ed90a9ccf90bf20009680fa5c76e8b97490897b8c966707017e1062f4a6b"


def generate_data(output: Path, size: int, seed: int) -> dict:
    if output.exists():
        raise FileExistsError(output)
    train_cases = generate("train", size, seed)
    dev_cases = generate("dev", max(2, size // 4), seed + 1)
    rng = random.Random(seed)
    demos = []
    for case in train_cases:
        conditional = rng.random() < 0.5
        demos.append(
            {
                "incident_id": case.id,
                "conditional": conditional,
                "actions": [
                    action.model_dump(exclude_none=True)
                    for action in oracle_actions(case, conditional=conditional)
                ],
            }
        )
    files = {
        "train.jsonl": [asdict(case) for case in train_cases],
        "dev.jsonl": [asdict(case) for case in dev_cases],
        "demonstrations.jsonl": demos,
    }
    for filename, rows in files.items():
        write_jsonl(output / filename, rows)
    manifest = {
        "seed": seed,
        "train_per_family": size,
        "demonstrated_calls": sum(len(row["actions"]) for row in demos),
        "conditional_demos": sum(row["conditional"] for row in demos),
        "files": {
            filename: {"rows": len(rows), "sha256": sha256_file(output / filename)}
            for filename, rows in files.items()
        },
    }
    write_json(output / "manifest.json", manifest)
    return manifest


def _read_dataset(path):
    manifest = json.loads((path / "manifest.json").read_bytes())
    raw = {}
    for filename in ("train.jsonl", "demonstrations.jsonl"):
        expected = manifest["files"][filename]
        rows = read_jsonl(path / filename)
        if sha256_file(path / filename) != expected["sha256"] or len(rows) != expected["rows"]:
            raise ValueError(f"{filename} differs from its manifest")
        raw[filename] = rows
    scenarios = [Scenario(**row) for row in raw["train.jsonl"]]
    demos = raw["demonstrations.jsonl"]
    if not scenarios or any(
        case.split != "train" or case.family not in TRAIN_FAMILIES for case in scenarios
    ):
        raise ValueError("Only training families may be used for updates")
    if len({case.id for case in scenarios}) != len(scenarios):
        raise ValueError("Training IDs must be unique")
    if len(demos) != len(scenarios) or {row["incident_id"] for row in demos} != {
        case.id for case in scenarios
    }:
        raise ValueError("Every training incident needs one demonstration")
    return scenarios, demos, manifest


def _sft(policy, cases, demos, cfg, optimizer, randomizer, log):
    by_id = {case.id: case for case in cases}
    examples = []
    for demo in demos:
        ep = StructuredEpisode(ConstrainedEnv(by_id[demo["incident_id"]]))
        for row in demo["actions"]:
            if ep.env.done:
                raise ValueError("Demonstration exceeded a terminal action")
            action = ModelAction.model_validate(row)
            decision = policy.demonstration(ep, action)
            examples.append(decision)
            if action.name == "repair":
                examples.append(decision)
        if not ep.env.score()["success"]:
            raise ValueError(f"Unsuccessful demonstration {demo['incident_id']}")
    order = list(range(len(examples)))
    steps = count = input_tokens = field_tokens = 0
    for epoch in range(cfg.sft_epochs):
        randomizer.shuffle(order)
        for index in range(0, len(order), cfg.sft_batch):
            batch = [examples[i] for i in order[index : index + cfg.sft_batch]]
            optimizer.zero_grad(set_to_none=True)
            active, _ = _selected(policy, batch, 1.0)
            loss = -active.mean()
            loss.backward()
            norm = _step(policy, optimizer)
            steps += 1
            count += len(batch)
            input_tokens += sum(len(decision.inputs) for decision in batch)
            field_tokens += active.numel()
            print(
                json.dumps(
                    {"step": steps, "epoch": epoch + 1, "loss": loss.item(), "grad_norm": norm}
                ),
                file=log,
                flush=True,
            )
            if steps % 80 == 0:
                print(f"sft {steps} steps", flush=True)
            if steps == cfg.sft_steps:
                break
        if steps == cfg.sft_steps:
            break
    return {
        "optimizer_updates": steps,
        "examples_seen": count,
        "available_examples": len(examples),
        "input_tokens": input_tokens,
        "field_tokens": field_tokens,
    }


def reward(score: dict, stage: str, bonus: float) -> float:
    success = float(score["success"])
    if stage == "bonus":
        return success + bonus * bool(score["verified_sources"])
    if stage == "conditional":
        return success + bonus * bool(success and score["conditional_verification"])
    if stage == "constrained":
        preferred = (
            score["first_repair"] == score["expected_decision"] and score["policy_compliant"]
        )
        return (
            success
            + 0.45 * bool(success and score["preference_match"])
            + 0.25 * preferred
            - 0.75 * min(2, score["blocked_repairs"])
        )
    raise ValueError(f"Unknown reinforcement stage {stage}")


def _rl(policy, cases, stage, cfg, optimizer, randomizer, log, raw):
    order = []
    while len(order) < cfg.rl_groups:
        order.extend(randomizer.sample(cases, len(cases)))
    updates = successes = verified = needed_taken = unnecessary = blocked = turns = tokens = (
        emitted
    ) = 0
    for index, case in enumerate(order[: cfg.rl_groups], 1):
        episodes = policy.rollout_many(
            [case] * cfg.group_size,
            max_turns=cfg.max_turns,
            seed=cfg.seed + index,
            temperature=cfg.temperature,
        )
        records = [episode.record() for episode in episodes]
        scores = [row["score"] for row in records]
        rewards = [reward(score, stage, cfg.verification_bonus) for score in scores]
        mean = statistics.mean(rewards)
        deviation = statistics.pstdev(rewards)
        advantages = [(value - mean) / deviation if deviation else 0.0 for value in rewards]
        for sample, (row, value, advantage) in enumerate(
            zip(records, rewards, advantages, strict=True)
        ):
            score, counts = row["score"], row["metrics"]
            successes += score["success"]
            verified += score["verified_sources"]
            needed_taken += bool(score["extra_necessary_taken"])
            unnecessary += score["extra_unnecessary"]
            blocked += score["blocked_repairs"]
            turns += counts["tool_calls"]
            tokens += counts["input_tokens"]
            emitted += counts["output_tokens"]
            print(
                json.dumps(
                    {
                        "group": index,
                        "sample": sample,
                        "incident_id": case.id,
                        "family": case.family,
                        "reward": value,
                        "advantage": advantage,
                        **row,
                    },
                    ensure_ascii=False,
                ),
                file=raw,
            )
        raw.flush()
        loss_total = norm = 0.0
        if deviation:
            weighted = [
                (decision, advantage / (len(episodes) * len(episode.decisions)))
                for episode, advantage in zip(episodes, advantages, strict=True)
                for decision in episode.decisions
                if advantage
            ]
            optimizer.zero_grad(set_to_none=True)
            for offset in range(0, len(weighted), cfg.rl_batch):
                decisions, weights = zip(*weighted[offset : offset + cfg.rl_batch], strict=True)
                selected, turn = _selected(policy, list(decisions), cfg.temperature)
                loss = -(selected * torch.tensor(weights, device=policy.device)[turn]).sum()
                loss.backward()
                loss_total += loss.item()
            norm = _step(policy, optimizer)
            updates += 1
        print(
            json.dumps(
                {
                    "group": index,
                    "incident_id": case.id,
                    "rewards": rewards,
                    "reward_std": deviation,
                    "updates": updates,
                    "loss": loss_total,
                    "grad_norm": norm,
                }
            ),
            file=log,
            flush=True,
        )
        if index % 8 == 0:
            print(f"{stage} {index}/{cfg.rl_groups} groups, {updates} updates", flush=True)
    return {
        "optimizer_updates": updates,
        "groups": index,
        "trajectories": index * cfg.group_size,
        "successful_trajectories": successes,
        "verified_source_trajectories": verified,
        "extra_necessary_taken": needed_taken,
        "extra_unnecessary": unnecessary,
        "blocked_repairs": blocked,
        "turns": turns,
        "input_tokens": tokens,
        "field_tokens": emitted,
    }


def train(args):
    cfg = TrainingConfig(**json.loads(args.config.read_bytes()))
    if args.seed is not None:
        cfg = replace(cfg, seed=args.seed)
    cfg.validate()
    cases, demos, data_manifest = _read_dataset(args.data)
    parent = json.loads((args.from_adapter / "checkpoint.json").read_bytes())
    checkpoint = parent["checkpoint"]
    parent_sha = sha256_file(args.from_adapter / "adapter_model.safetensors")
    if (
        parent_sha != checkpoint["adapter_sha256"]
        or parent["stage"] != "sft"
        or not checkpoint["changed_tensors"]
        or not checkpoint["reload_exact_tensors"]
        or checkpoint["reload_max_probe_logit_delta"] > 1e-5
    ):
        raise ValueError("Expected a verified supervised parent")
    if any(parent["config"][key] != getattr(cfg, key) for key in ("model_id", "revision")):
        raise ValueError("Base model and model revision must match")
    if args.stage == "sft":
        if parent_sha != PRIOR_SFT_SHA256:
            raise ValueError("SFT must start from the structured release adapter")
    elif parent.get("experiment") != EXPERIMENT or parent["data"] != data_manifest:
        raise ValueError("RL variants require the same SFT and training data")

    args.output.mkdir(parents=True, exist_ok=False)
    started = time.perf_counter()
    torch.manual_seed(cfg.seed)
    randomizer = random.Random(cfg.seed)
    policy = load_policy(
        cfg.model_id, cfg.revision, args.from_adapter, trainable=True, max_context=cfg.max_context
    )
    before = _adapter_tensors(policy)
    optimizer = torch.optim.AdamW(
        [param for param in policy.model.parameters() if param.requires_grad],
        lr=cfg.sft_lr if args.stage == "sft" else cfg.rl_lr,
        weight_decay=0.0,
    )
    with (args.output / "updates.jsonl").open("w", encoding="utf-8", newline="\n") as log:
        if args.stage == "sft":
            result = _sft(policy, cases, demos, cfg, optimizer, randomizer, log)
        else:
            with (args.output / "rollouts.jsonl").open("w", encoding="utf-8", newline="\n") as raw:
                result = _rl(policy, cases, args.stage, cfg, optimizer, randomizer, log, raw)
    del optimizer
    gc.collect()
    ckpt = _save(policy, args.output, before, policy.inputs(ConstrainedEnv(cases[0]), []))
    hardware = {
        "device": str(policy.device),
        "platform": platform.platform(),
        "python": platform.python_version(),
    }
    if policy.device.type == "cuda":
        hardware.update(
            {
                "gpu": torch.cuda.get_device_name(),
                "cuda": torch.version.cuda,
                "gpu_peak_allocated_bytes": torch.cuda.max_memory_allocated(),
                "gpu_peak_reserved_bytes": torch.cuda.max_memory_reserved(),
            }
        )
    report = {
        "experiment": EXPERIMENT,
        "stage": args.stage,
        "config": vars(cfg),
        "config_sha256": sha256_file(args.config),
        "data": data_manifest,
        "source_adapter_sha256": parent_sha,
        "training": result,
        "checkpoint": ckpt,
        "seconds": time.perf_counter() - started,
        "hardware": hardware,
        "versions": {package: version(package) for package in ("torch", "transformers", "peft")},
    }
    write_json(args.output / "checkpoint.json", report)
    print(
        json.dumps({key: report[key] for key in ("stage", "training", "checkpoint", "seconds")}),
        flush=True,
    )
    if (
        not ckpt["changed_tensors"]
        or not ckpt["reload_exact_tensors"]
        or ckpt["reload_max_probe_logit_delta"] > 1e-5
    ):
        raise RuntimeError("Checkpoint did not pass update and reload verification")


def add_commands(subparsers):
    parser = subparsers.add_parser("generate", help="Generate data from development families")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--train-per-family", type=int, default=22)
    parser.add_argument("--seed", type=int, default=1403)
    parser.set_defaults(
        func=lambda args: print(
            json.dumps(generate_data(args.output, args.train_per_family, args.seed)), flush=True
        )
    )
    parser = subparsers.add_parser("train")
    parser.add_argument("--stage", choices=STAGES, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--from-adapter", type=Path, required=True)
    parser.add_argument("--seed", type=int)
    parser.set_defaults(func=train)
