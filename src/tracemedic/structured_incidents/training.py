"""Replay demonstrations and optimize a structured policy from simulator rewards."""

import gc
import json
import platform
import random
import statistics
import time
from dataclasses import replace
from importlib.metadata import version
from pathlib import Path

import torch
import torch.nn.functional as F

from tracemedic.models import ModelAction
from tracemedic.rl_incidents.data import read_jsonl, sha256_file, write_json
from tracemedic.rl_incidents.policy import restore_adapter_weights
from tracemedic.rl_incidents.training import TrainingConfig, _adapter_tensors, _change_stats
from tracemedic.structured_incidents.environment import StructuredEnv
from tracemedic.structured_incidents.policy import StructuredEpisode, load_policy
from tracemedic.structured_incidents.scenarios import TRAIN_FAMILIES, Scenario


def _load_data(directory):
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    for name in ("train.jsonl", "demonstrations.jsonl"):
        if sha256_file(directory / name) != manifest["files"][name]["sha256"]:
            raise ValueError(f"{name} differs from its manifest")
    scenarios = [Scenario(**row) for row in read_jsonl(directory / "train.jsonl")]
    demos = read_jsonl(directory / "demonstrations.jsonl")
    if not scenarios or any(
        case.split != "train" or case.family not in TRAIN_FAMILIES for case in scenarios
    ):
        raise ValueError("This trainer requires nonempty training families only")
    if len(demos) != len(scenarios) or {row["incident_id"] for row in demos} != {
        case.id for case in scenarios
    }:
        raise ValueError("Expected one demonstration per training scenario")
    return scenarios, demos, manifest


def _selected(policy, batch, temperature):
    probabilities = F.log_softmax(
        policy.logits([row.inputs for row in batch]) / temperature, dim=-1
    )
    coordinates = [
        (index, slot, value)
        for index, row in enumerate(batch)
        for slot, value in zip(row.slots, row.values, strict=True)
    ]
    rows, slots, values = torch.tensor(coordinates, device=policy.device).T
    return probabilities[rows, slots, values], rows


def _step(policy, optimizer) -> float:
    norm = torch.nn.utils.clip_grad_norm_(policy.model.parameters(), 1.0, error_if_nonfinite=True)
    optimizer.step()
    return norm.item()


def _sft(policy, scenarios, demos, cfg, optimizer, randomizer, log):
    by_id = {case.id: case for case in scenarios}
    decisions = []
    for demo in demos:
        episode = StructuredEpisode(StructuredEnv(by_id[demo["incident_id"]]))
        for row in demo["actions"]:
            if episode.env.done:
                raise ValueError("Demonstration continued past a terminal action")
            decisions.append(policy.demonstration(episode, ModelAction.model_validate(row)))
        if not episode.env.score()["success"]:
            raise ValueError(f"Unsuccessful demonstration {demo['incident_id']}")

    steps = count = input_tokens = field_tokens = 0
    order = list(range(len(decisions)))
    for epoch in range(cfg.sft_epochs):
        randomizer.shuffle(order)
        for offset in range(0, len(order), cfg.sft_batch):
            batch = [decisions[index] for index in order[offset : offset + cfg.sft_batch]]
            optimizer.zero_grad(set_to_none=True)
            selected, _ = _selected(policy, batch, 1.0)
            loss = -selected.mean()
            loss.backward()
            norm = _step(policy, optimizer)
            steps += 1
            count += len(batch)
            input_tokens += sum(len(row.inputs) for row in batch)
            field_tokens += selected.numel()
            print(
                json.dumps(
                    {"step": steps, "epoch": epoch + 1, "loss": loss.item(), "grad_norm": norm}
                ),
                file=log,
                flush=True,
            )
            if steps % 80 == 0:
                print(f"sft: {steps} updates, loss {loss.item():.4f}", flush=True)
            if steps >= cfg.sft_steps:
                break
        if steps >= cfg.sft_steps:
            break
    return {
        "steps": steps,
        "optimizer_updates": steps,
        "examples_seen": count,
        "available_examples": len(decisions),
        "input_tokens": input_tokens,
        "field_tokens": field_tokens,
    }


def _rl(policy, scenarios, stage, cfg, optimizer, randomizer, log, raw, max_updates):
    order = []
    while len(order) < cfg.rl_groups:
        order.extend(randomizer.sample(scenarios, len(scenarios)))
    updates = successes = verified = turns = input_tokens = field_tokens = 0
    for index, case in enumerate(order[: cfg.rl_groups], 1):
        episodes = policy.rollout_many(
            [case] * cfg.group_size,
            max_turns=cfg.max_turns,
            seed=cfg.seed + index,
            temperature=cfg.temperature,
        )
        records = [episode.record() for episode in episodes]
        scores = [record["score"] for record in records]
        rewards = [
            float(score["success"])
            + (cfg.verification_bonus if stage == "verify" and score["verified_sources"] else 0.0)
            for score in scores
        ]
        average = statistics.mean(rewards)
        deviation = statistics.pstdev(rewards)
        advantages = [(reward - average) / deviation if deviation else 0.0 for reward in rewards]
        for sample, (record, reward, advantage) in enumerate(
            zip(records, rewards, advantages, strict=True)
        ):
            successes += record["score"]["success"]
            verified += record["score"]["verified_sources"]
            turns += record["metrics"]["tool_calls"]
            input_tokens += record["metrics"]["input_tokens"]
            field_tokens += record["metrics"]["output_tokens"]
            print(
                json.dumps(
                    {
                        "group": index,
                        "sample": sample,
                        "incident_id": case.id,
                        "family": case.family,
                        "reward": reward,
                        "advantage": advantage,
                        **record,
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
                selected, metadata = _selected(policy, list(decisions), cfg.temperature)
                loss = -(selected * torch.tensor(weights, device=policy.device)[metadata]).sum()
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
                    "loss": loss_total,
                    "grad_norm": norm,
                    "updates": updates,
                }
            ),
            file=log,
            flush=True,
        )
        if index % 8 == 0:
            print(f"{stage}: {index}/{cfg.rl_groups} groups, {updates} updates", flush=True)
        if max_updates is not None and updates >= max_updates:
            break
    return {
        "groups": index,
        "trajectories": index * cfg.group_size,
        "optimizer_updates": updates,
        "successful_trajectories": successes,
        "verified_source_trajectories": verified,
        "turns": turns,
        "input_tokens": input_tokens,
        "field_tokens": field_tokens,
        "update_cap": max_updates,
    }


def _save(policy, output, before, probe):
    after = _adapter_tensors(policy)
    change = _change_stats(before, after)
    policy.model.save_pretrained(output, safe_serialization=True)
    with torch.no_grad():
        expected = policy.logits([probe])[:, policy.mask].cpu()
        policy.model.load_adapter(output, adapter_name="reload_check", low_cpu_mem_usage=True)
        restore_adapter_weights(policy.model, output, "reload_check")
        policy.model.set_adapter("reload_check")
        policy.model.eval()
        actual = policy.logits([probe])[:, policy.mask].cpu()
    roundtrip = _change_stats(after, _adapter_tensors(policy, "reload_check"))
    return {
        **change,
        "reload_exact_tensors": roundtrip["changed_tensors"] == 0,
        "reload_max_probe_logit_delta": (expected - actual).abs().max().item(),
        "adapter_sha256": sha256_file(output / "adapter_model.safetensors"),
    }


def train(args):
    cfg = TrainingConfig(**json.loads(args.config.read_text(encoding="utf-8")))
    if args.seed is not None:
        cfg = replace(cfg, seed=args.seed)
    cfg.validate()
    is_sft = args.stage == "sft"
    if not is_sft and args.from_adapter is None:
        raise ValueError("RL requires the structured SFT checkpoint")
    if args.max_updates is not None and (is_sft or not 1 <= args.max_updates <= cfg.rl_groups):
        raise ValueError("--max-updates is an RL-only cap within the group budget")
    scenarios, demos, manifest = _load_data(args.data)
    parent_sha = None
    if args.from_adapter:
        parent = json.loads((args.from_adapter / "checkpoint.json").read_text(encoding="utf-8"))
        parent_sha = sha256_file(args.from_adapter / "adapter_model.safetensors")
        info = parent["checkpoint"]
        if (
            parent["stage"] != "sft"
            or parent_sha != info["adapter_sha256"]
            or not info["changed_tensors"]
            or not info["reload_exact_tensors"]
            or info["reload_max_probe_logit_delta"] > 1e-5
        ):
            raise ValueError("An existing adapter must be a verified SFT artifact")
        if any(parent["config"][key] != getattr(cfg, key) for key in ("model_id", "revision")):
            raise ValueError("Existing adapter has a different base model")
        if not is_sft and (
            parent.get("experiment") != "structured-incidents" or parent["data"] != manifest
        ):
            raise ValueError("RL must start from the structured SFT checkpoint with the same data")

    args.output.mkdir(parents=True, exist_ok=False)
    started = time.perf_counter()
    torch.manual_seed(cfg.seed)
    randomizer = random.Random(cfg.seed)
    policy = load_policy(
        cfg.model_id,
        cfg.revision,
        args.from_adapter,
        trainable=True,
        new_lora=args.from_adapter is None,
        max_context=cfg.max_context,
    )
    before = _adapter_tensors(policy)
    optimizer = torch.optim.AdamW(
        [param for param in policy.model.parameters() if param.requires_grad],
        lr=cfg.sft_lr if is_sft else cfg.rl_lr,
        weight_decay=0.0,
    )
    with (args.output / "updates.jsonl").open("w", encoding="utf-8", newline="\n") as log:
        if is_sft:
            result = _sft(policy, scenarios, demos, cfg, optimizer, randomizer, log)
        else:
            with (args.output / "rollouts.jsonl").open("w", encoding="utf-8", newline="\n") as raw:
                result = _rl(
                    policy,
                    scenarios,
                    args.stage,
                    cfg,
                    optimizer,
                    randomizer,
                    log,
                    raw,
                    args.max_updates,
                )
    del optimizer
    gc.collect()
    checkpoint = _save(policy, args.output, before, policy.inputs(StructuredEnv(scenarios[0]), []))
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
    metadata = {
        "experiment": "structured-incidents",
        "stage": args.stage,
        "config": vars(cfg),
        "config_sha256": sha256_file(args.config),
        "data": manifest,
        "source_adapter_sha256": parent_sha,
        "training": result,
        "checkpoint": checkpoint,
        "seconds": time.perf_counter() - started,
        "hardware": hardware,
        "versions": {package: version(package) for package in ("torch", "transformers", "peft")},
    }
    write_json(args.output / "checkpoint.json", metadata)
    print(
        json.dumps({key: metadata[key] for key in ("stage", "training", "checkpoint", "seconds")}),
        flush=True,
    )
    if not checkpoint["changed_tensors"]:
        raise RuntimeError("Training produced no parameter change")
    if not checkpoint["reload_exact_tensors"] or checkpoint["reload_max_probe_logit_delta"] > 1e-5:
        raise RuntimeError("Reloaded adapter differs from the trained adapter")


def add_commands(subparsers):
    parser = subparsers.add_parser("train")
    parser.add_argument("--stage", choices=("sft", "outcome", "verify"), required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--from-adapter", type=Path)
    parser.add_argument("--seed", type=int)
    parser.add_argument("--max-updates", type=int)
    parser.set_defaults(func=train)
