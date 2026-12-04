"""Supervised warm-up and on-policy group-relative REINFORCE with PEFT."""

import argparse
import gc
import json
import math
import platform
import random
import statistics
import time
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path

import torch
import torch.nn.functional as F
from peft import get_peft_model_state_dict

from tracemedic.models import ModelAction
from tracemedic.rl_incidents.data import read_jsonl, sha256_file, write_json
from tracemedic.rl_incidents.environment import IncidentEnv
from tracemedic.rl_incidents.policy import (
    Episode,
    Policy,
    action_key,
    load_policy,
    restore_adapter_weights,
)
from tracemedic.rl_incidents.scenarios import TRAIN_FAMILIES, Scenario


@dataclass(frozen=True)
class TrainingConfig:
    model_id: str
    revision: str
    seed: int
    max_context: int
    max_turns: int
    sft_epochs: int
    sft_steps: int
    sft_batch: int
    sft_lr: float
    rl_groups: int
    group_size: int
    rl_batch: int
    rl_lr: float
    temperature: float
    verification_bonus: float

    def validate(self) -> None:
        counts = (
            self.max_context,
            self.max_turns,
            self.sft_epochs,
            self.sft_steps,
            self.sft_batch,
            self.rl_groups,
            self.rl_batch,
        )
        if min(counts) < 1 or self.group_size < 2:
            raise ValueError(
                "Positive budgets and at least two trajectories per RL group are required"
            )
        if min(self.sft_lr, self.rl_lr, self.temperature, self.verification_bonus) <= 0:
            raise ValueError(
                "Learning rates, sampling temperature and verification bonus must be positive"
            )


def _adapter_tensors(policy: Policy, adapter_name: str = "default") -> dict:
    return {
        key: value.detach().cpu().clone()
        for key, value in get_peft_model_state_dict(policy.model, adapter_name=adapter_name).items()
    }


def _change_stats(before: dict, after: dict) -> dict:
    if before.keys() != after.keys():
        raise ValueError("Adapter tensor names changed")
    delta = [(before[key].float() - value.float()) for key, value in after.items()]
    if not all(torch.isfinite(value).all() for value in after.values()):
        raise ValueError("The adapter has non-finite parameters")
    return {
        "tensors": len(delta),
        "changed_tensors": sum(bool(torch.count_nonzero(diff)) for diff in delta),
        "parameters": sum(diff.numel() for diff in delta),
        "l2_parameter_change": math.sqrt(sum(diff.square().sum().item() for diff in delta)),
    }


def _load_training_rows(data: Path) -> tuple[list[Scenario], list[dict], dict]:
    manifest = json.loads((data / "manifest.json").read_text(encoding="utf-8"))
    for name in ("train.jsonl", "demonstrations.jsonl"):
        if sha256_file(data / name) != manifest["files"][name]["sha256"]:
            raise ValueError(f"{name} differs from its manifest")
    scenarios = [Scenario(**row) for row in read_jsonl(data / "train.jsonl")]
    demos = read_jsonl(data / "demonstrations.jsonl")
    if any(case.split != "train" or case.family not in TRAIN_FAMILIES for case in scenarios):
        raise ValueError("This trainer accepts only training scenarios and families")
    if {row["incident_id"] for row in demos} != {case.id for case in scenarios}:
        raise ValueError("Demonstrations must cover the training scenario IDs")
    if len(demos) != len(scenarios):
        raise ValueError("Expected one demonstration per training scenario")
    return scenarios, demos, manifest


def _train_sft(policy, scenarios, demos, config, optimizer, rng, log):
    examples = []
    by_id = {case.id: case for case in scenarios}
    for demo in demos:
        episode = Episode(IncidentEnv(by_id[demo["incident_id"]]))
        for row in demo["actions"]:
            if episode.env.done:
                raise ValueError("Demonstration continued after a terminal action")
            action = ModelAction.model_validate(row)
            choice = policy.action_index[action_key(action)]
            examples.append((policy.inputs(episode.env, episode.transcript), choice))
            policy.apply(episode, choice)
        if not episode.env.score()["success"]:
            raise ValueError(f"Unsuccessful demonstration {demo['incident_id']}")

    used = steps = trained_tokens = 0
    order = list(range(len(examples)))
    for epoch in range(config.sft_epochs):
        rng.shuffle(order)
        for start in range(0, len(order), config.sft_batch):
            batch = [examples[index] for index in order[start : start + config.sft_batch]]
            inputs, labels = zip(*batch, strict=True)
            optimizer.zero_grad(set_to_none=True)
            loss = F.cross_entropy(
                policy.logits(list(inputs)), torch.tensor(labels, device=policy.device)
            )
            loss.backward()
            norm = torch.nn.utils.clip_grad_norm_(
                policy.model.parameters(), 1.0, error_if_nonfinite=True
            )
            optimizer.step()
            steps += 1
            used += len(inputs)
            tokens = sum(map(len, inputs))
            trained_tokens += tokens
            print(
                json.dumps(
                    {
                        "step": steps,
                        "epoch": epoch + 1,
                        "loss": loss.item(),
                        "grad_norm": norm.item(),
                        "examples": len(inputs),
                        "input_tokens": tokens,
                    }
                ),
                file=log,
                flush=True,
            )
            if steps == config.sft_steps:
                return {
                    "steps": steps,
                    "examples_seen": used,
                    "input_tokens": trained_tokens,
                    "available_examples": len(examples),
                }
    return {
        "steps": steps,
        "examples_seen": used,
        "input_tokens": trained_tokens,
        "available_examples": len(examples),
    }


def _rewards(episodes: list[Episode], mode: str, bonus: float) -> list[float]:
    scores = [episode.env.score() for episode in episodes]
    return [
        float(score["success"]) + bonus * bool(score["verified_sources"] and mode == "verify")
        for score in scores
    ]


def _train_rl(policy, scenarios, mode, config, optimizer, rng, log, raw):
    updates = successes = verified = turns = tokens = 0
    order = []
    while len(order) < config.rl_groups:
        order.extend(rng.sample(scenarios, len(scenarios)))
    for index, scenario in enumerate(order[: config.rl_groups], 1):
        episodes = policy.rollout_many(
            [scenario] * config.group_size,
            max_turns=config.max_turns,
            seed=config.seed + index,
            temperature=config.temperature,
        )
        rewards = _rewards(episodes, mode, config.verification_bonus)
        mean = statistics.mean(rewards)
        deviation = statistics.pstdev(rewards)
        advantages = [(reward - mean) / deviation if deviation else 0.0 for reward in rewards]
        for candidate, (episode, reward, advantage) in enumerate(
            zip(episodes, rewards, advantages, strict=True),
        ):
            record = episode.record()
            successes += record["score"]["success"]
            verified += record["score"]["verified_sources"]
            turns += record["metrics"]["model_calls"]
            tokens += record["metrics"]["input_tokens"]
            print(
                json.dumps(
                    {
                        "group": index,
                        "candidate": candidate,
                        "incident_id": scenario.id,
                        "family": scenario.family,
                        "reward": reward,
                        "advantage": advantage,
                        **record,
                    },
                    ensure_ascii=False,
                ),
                file=raw,
            )
        raw.flush()

        # A fresh on-policy group precedes each update. Each trajectory has equal mass
        # before its contribution is averaged over its decisions.
        loss_value = 0.0
        grad_norm = 0.0
        if deviation:
            optimizer.zero_grad(set_to_none=True)
            rows = [
                (decision, advantage / (len(episodes) * len(episode.decisions)))
                for episode, advantage in zip(episodes, advantages, strict=True)
                for decision in episode.decisions
                if advantage
            ]
            for start in range(0, len(rows), config.rl_batch):
                decisions, weights = zip(*rows[start : start + config.rl_batch], strict=True)
                logits = policy.logits([decision.inputs for decision in decisions])
                labels = torch.tensor(
                    [decision.choice for decision in decisions], device=policy.device
                )
                log_probs = F.log_softmax(logits / config.temperature, dim=-1)
                selected = log_probs.gather(1, labels[:, None]).squeeze(1)
                loss = -(selected * torch.tensor(weights, device=policy.device)).sum()
                loss.backward()
                loss_value += loss.item()
            norm = torch.nn.utils.clip_grad_norm_(
                policy.model.parameters(), 1.0, error_if_nonfinite=True
            )
            grad_norm = norm.item()
            optimizer.step()
            updates += 1
        print(
            json.dumps(
                {
                    "group": index,
                    "incident_id": scenario.id,
                    "rewards": rewards,
                    "reward_std": deviation,
                    "loss": loss_value,
                    "grad_norm": grad_norm,
                    "updates": updates,
                }
            ),
            file=log,
            flush=True,
        )
        if index % 10 == 0:
            print(f"{mode}: {index}/{config.rl_groups} groups, {updates} updates", flush=True)
    return {
        "groups": config.rl_groups,
        "trajectories": config.rl_groups * config.group_size,
        "optimizer_updates": updates,
        "successful_trajectories": successes,
        "verified_source_trajectories": verified,
        "turns": turns,
        "input_tokens": tokens,
    }


def _save_and_verify(policy, output, before, probe):
    after = _adapter_tensors(policy)
    changes = _change_stats(before, after)
    policy.model.save_pretrained(output, safe_serialization=True)
    with torch.no_grad():
        expected = policy.logits([probe]).cpu()
        policy.model.load_adapter(output, adapter_name="reload_check", low_cpu_mem_usage=True)
        restore_adapter_weights(policy.model, output, "reload_check")
        policy.model.set_adapter("reload_check")
        policy.model.eval()
        actual = policy.logits([probe]).cpu()
    reload_delta = _change_stats(after, _adapter_tensors(policy, "reload_check"))
    max_logit_delta = (expected - actual).abs().max().item()
    return {
        **changes,
        "reload_exact_tensors": reload_delta["changed_tensors"] == 0,
        "reload_max_probe_logit_delta": max_logit_delta,
        "adapter_sha256": sha256_file(output / "adapter_model.safetensors"),
    }


def train(args: argparse.Namespace) -> None:
    config = TrainingConfig(**json.loads(args.config.read_text(encoding="utf-8")))
    config.validate()
    sft = args.stage == "sft"
    if sft == (args.from_adapter is not None):
        raise ValueError(
            "SFT creates a fresh adapter. RL requires --from-adapter with the SFT checkpoint."
        )
    scenarios, demos, manifest = _load_training_rows(args.data)
    if not scenarios:
        raise ValueError("The training split is empty")
    source_sha = None
    if not sft:
        parent = json.loads((args.from_adapter / "checkpoint.json").read_text(encoding="utf-8"))
        source_sha = sha256_file(args.from_adapter / "adapter_model.safetensors")
        if (
            parent["stage"] != "sft"
            or parent["checkpoint"]["adapter_sha256"] != source_sha
            or not parent["checkpoint"]["reload_exact_tensors"]
            or parent["checkpoint"]["reload_max_probe_logit_delta"] > 1e-5
        ):
            raise ValueError("RL requires a verified SFT artifact")
        if any(parent["config"][key] != getattr(config, key) for key in ("model_id", "revision")):
            raise ValueError("The base model and revision must match the SFT checkpoint")
    args.output.mkdir(parents=True, exist_ok=False)
    started = time.perf_counter()
    torch.manual_seed(config.seed)
    randomizer = random.Random(config.seed)
    policy = load_policy(
        config.model_id,
        config.revision,
        args.from_adapter,
        new_lora=sft,
        trainable=True,
        max_context=config.max_context,
    )
    trainable = [param for param in policy.model.parameters() if param.requires_grad]
    before = _adapter_tensors(policy)
    optimizer = torch.optim.AdamW(
        trainable,
        lr=config.sft_lr if sft else config.rl_lr,
        weight_decay=0.0,
    )
    with (args.output / "updates.jsonl").open("w", encoding="utf-8", newline="\n") as log:
        if sft:
            result = _train_sft(policy, scenarios, demos, config, optimizer, randomizer, log)
        else:
            with (args.output / "rollouts.jsonl").open("w", encoding="utf-8", newline="\n") as raw:
                result = _train_rl(
                    policy, scenarios, args.stage, config, optimizer, randomizer, log, raw
                )
    del optimizer
    gc.collect()
    probe = policy.inputs(IncidentEnv(scenarios[0]), [])
    checkpoint = _save_and_verify(policy, args.output, before, probe)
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
    result = {
        "stage": args.stage,
        "config": vars(config),
        "config_sha256": sha256_file(args.config),
        "data": manifest,
        "source_adapter_sha256": source_sha,
        "training": result,
        "checkpoint": checkpoint,
        "seconds": time.perf_counter() - started,
        "hardware": hardware,
        "versions": {package: version(package) for package in ("torch", "transformers", "peft")},
    }
    write_json(args.output / "checkpoint.json", result)
    print(
        json.dumps({key: result[key] for key in ("stage", "training", "checkpoint", "seconds")}),
        flush=True,
    )
    if not checkpoint["changed_tensors"]:
        raise RuntimeError("Training completed without changing any adapter tensors")
    if not checkpoint["reload_exact_tensors"] or checkpoint["reload_max_probe_logit_delta"] > 1e-5:
        raise RuntimeError("Reloaded adapter differs from the trained adapter")


def add_commands(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("train", help="Train a supervised or RL adapter")
    parser.add_argument("--stage", choices=("sft", "outcome", "verify"), required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--from-adapter", type=Path)
    parser.set_defaults(func=train)
