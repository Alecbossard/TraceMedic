"""Freeze and evaluate matched panels for structured incident policies."""

import argparse
import gc
import json
import math
import random
import time
from collections import Counter, defaultdict
from dataclasses import asdict
from pathlib import Path
from statistics import median

from tracemedic.rl_incidents.data import read_jsonl, sha256_file, write_json, write_jsonl
from tracemedic.structured_incidents.environment import StructuredEnv, systematic
from tracemedic.structured_incidents.scenarios import SPLIT_FAMILIES, generate

MODULE = Path(__file__).resolve().parent
SOURCES = (
    "environment.py",
    "scenarios.py",
    "data.py",
    "training.py",
    "policy.py",
    "evaluation.py",
    "../rl_incidents/data.py",
    "../rl_incidents/policy.py",
)
PANELS = ("primary", "personalization", "robustness")


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def source_hashes() -> dict:
    return {name: sha256_file(MODULE / name) for name in SOURCES}


def _round_methods(panel: dict) -> list[str]:
    return [*panel["methods"], *panel.get("optional_methods", [])]


def freeze(protocol_path: Path, output: Path) -> dict:
    """Bind the final design and code without constructing reserved incidents."""
    protocol = _read(protocol_path)
    if protocol["schema_version"] != 1 or set(protocol["panels"]) != set(PANELS):
        raise ValueError("Expected protocol schema version 1 and three evaluation panels")
    if protocol["temperature"] != 0:
        raise ValueError("Frozen inference must use greedy decoding")
    families = {split: list(values) for split, values in SPLIT_FAMILIES.items()}
    if not set(families["test"]).isdisjoint(families["train"] + families["dev"]):
        raise ValueError("Reserved incident families overlap development families")
    for panel in protocol["panels"].values():
        methods = _round_methods(panel)
        if panel["split"] != "test" or not methods or not set(methods) <= set(protocol["methods"]):
            raise ValueError("Invalid panel split or methods")
        if min(panel[key] for key in ("count_per_family", "max_turns", "sessions")) < 1:
            raise ValueError("Panel requires positive sample, turn and session budgets")
    frozen = {
        "protocol": protocol,
        "protocol_sha256": sha256_file(protocol_path),
        "training_config_sha256": {
            name: sha256_file(protocol_path.parent / path)
            for name, path in protocol["training_configs"].items()
        },
        "source_sha256": source_hashes(),
        "families": families,
    }
    if output.exists() and _read(output) != frozen:
        raise FileExistsError(f"A different frozen protocol exists at {output}")
    write_json(output, frozen)
    return frozen


def _schedule(frozen: dict, panel_name: str):
    panel = frozen["protocol"]["panels"][panel_name]
    for cell, options in panel["cells"].items():
        options = dict(options)
        sessions = options.pop("sessions", panel["sessions"])
        cases = generate(panel["split"], panel["count_per_family"], panel["seed"], **options)
        if {case.family for case in cases} != set(frozen["families"]["test"]):
            raise ValueError("Generated fixtures do not cover the frozen test families")
        yield cell, sessions, cases


def _checkpoint(artifacts: Path, method: str, frozen: dict) -> tuple[Path | None, dict]:
    protocol = frozen["protocol"]
    spec = protocol["methods"][method]
    if spec["runner"] == "rule":
        return None, {"runner": "rule"}
    adapter = artifacts / spec["artifact"]
    record = _read(adapter / "checkpoint.json")
    state = record["checkpoint"]
    digest = sha256_file(adapter / "adapter_model.safetensors")
    if (
        record["stage"] != spec["stage"]
        or digest != state["adapter_sha256"]
        or not state["reload_exact_tensors"]
        or not state["changed_tensors"]
        or record["config_sha256"] != frozen["training_config_sha256"][spec["config"]]
    ):
        raise ValueError(f"{method} failed the frozen checkpoint, stage or reload checks")
    config = record["config"]
    for key in ("model_id", "revision"):
        if key in config and config[key] != protocol[key]:
            raise ValueError(f"{method} was trained on a different base model")
    if spec["stage"] != "sft":
        parent = artifacts / protocol["methods"]["sft"]["artifact"]
        if record["source_adapter_sha256"] != sha256_file(parent / "adapter_model.safetensors"):
            raise ValueError(f"{method} starts from a different SFT checkpoint")
        if record["data"] != _read(parent / "checkpoint.json")["data"]:
            raise ValueError(f"{method} uses a different development data manifest")
    return adapter, {
        "runner": "model",
        "adapter_sha256": digest,
        "parent_adapter_sha256": record.get("source_adapter_sha256"),
        "config_sha256": record["config_sha256"],
        "stage": record["stage"],
        "seed": record.get("seed", config.get("seed")),
        "training": record["training"],
        "hardware": record.get("hardware"),
    }


def _binding(panel_dir: Path, frozen_path: Path, selected: dict) -> None:
    path = panel_dir / "binding.json"
    frozen_digest = sha256_file(frozen_path)
    already = {}
    if path.exists():
        previous = _read(path)
        already = previous["methods"]
        if previous["frozen_protocol_sha256"] != frozen_digest or any(
            method in already and already[method] != binding for method, binding in selected.items()
        ):
            raise ValueError("Existing raw results bind different protocol or checkpoint bytes")
    write_json(path, {"frozen_protocol_sha256": frozen_digest, "methods": {**already, **selected}})


def _rule_record(case, max_turns: int) -> dict:
    env = StructuredEnv(case)
    started = time.perf_counter()
    events = []
    calls = successes = 0
    for _ in range(max_turns):
        if env.done:
            break
        action = systematic(env)
        result = env.step(action.name, action.arguments)
        calls += 1
        successes += int(result.ok)
        events.append({"kind": "rule_action", "message": action.name, "data": action.model_dump()})
        events.append({"kind": "tool_result", "message": action.name, "data": result.model_dump()})
    return {
        "score": env.score(),
        "status": "done" if env.done else "turn_limit",
        "metrics": {
            "model_calls": 0,
            "valid_arguments": calls,
            "tool_calls": calls,
            "tool_successes": successes,
            "input_tokens": 0,
            "output_tokens": 0,
            "decoder_forwards": 0,
            "context_peak_tokens": 0,
        },
        "events": events,
        "latency_s": time.perf_counter() - started,
    }


def _failed_batch(status: str, seconds: float) -> dict:
    return {
        "score": {"success": False},
        "status": status,
        "metrics": {},
        "events": [],
        "latency_s": seconds,
    }


def _run_batch(policy, cases: list, panel: dict, protocol: dict):
    if policy is None:
        started = time.perf_counter()
        records = [_rule_record(case, panel["max_turns"]) for case in cases]
        return records, time.perf_counter() - started, None
    import torch

    device = policy.device
    cuda = device.type == "cuda"
    if cuda:
        torch.cuda.synchronize(device)
        torch.cuda.reset_peak_memory_stats(device)
    started = time.perf_counter()
    try:
        episodes = policy.rollout_many(
            cases,
            max_turns=panel["max_turns"],
            seed=protocol["inference_seed"],
            temperature=protocol["temperature"],
        )
        records = [episode.record() for episode in episodes]
    except torch.OutOfMemoryError:
        records = [_failed_batch("out_of_memory", time.perf_counter() - started) for _ in cases]
        if cuda:
            torch.cuda.empty_cache()
    if cuda:
        torch.cuda.synchronize(device)
    seconds = time.perf_counter() - started
    memory = (
        None
        if not cuda
        else {
            "peak_allocated_bytes": torch.cuda.max_memory_allocated(device),
            "peak_reserved_bytes": torch.cuda.max_memory_reserved(device),
        }
    )
    return records, seconds, memory


def _run_method(method, adapter, panel, protocol, schedule, panel_dir):
    raw_path = panel_dir / f"{method}.jsonl"
    if raw_path.exists():
        print(f"{method}: existing raw result retained", flush=True)
        return
    policy = None
    if adapter is not None:
        from tracemedic.structured_incidents.policy import load_policy

        policy = load_policy(
            model_id=protocol["model_id"],
            revision=protocol["revision"],
            adapter=adapter,
            max_context=protocol["max_context"],
        )
        warmup = generate("dev", 1, protocol["inference_seed"], stress="clean")[:1]
        policy.rollout_many(warmup, max_turns=1, seed=protocol["inference_seed"])
    all_rows = []
    for cell, sessions, cases in schedule:
        partial = panel_dir / "cells" / method / f"{cell}.jsonl"
        if partial.exists():
            all_rows.extend(read_jsonl(partial))
            continue
        rows = []
        for start in range(0, len(cases), sessions):
            group = cases[start : start + sessions]
            records, seconds, memory = _run_batch(policy, group, panel, protocol)
            rows.extend(
                {
                    "method": method,
                    "cell": cell,
                    "scenario": asdict(case),
                    "batch": start // sessions,
                    "sessions": sessions,
                    "batch_seconds": seconds,
                    "gpu_memory": memory,
                    **record,
                }
                for case, record in zip(group, records, strict=True)
            )
        write_jsonl(partial, rows)
        all_rows.extend(rows)
        print(
            f"{method}/{cell}: {sum(row['score']['success'] for row in rows)}/{len(rows)}",
            flush=True,
        )
    write_jsonl(raw_path, all_rows)
    if policy is not None:
        device = policy.device
        del policy
        gc.collect()
        if device.type == "cuda":
            import torch

            torch.cuda.empty_cache()


def evaluate(frozen_path: Path, panel_name: str, artifacts: Path, output: Path, methods=()) -> dict:
    frozen = _read(frozen_path)
    if frozen["source_sha256"] != source_hashes():
        raise ValueError("Implementation differs from frozen source hashes")
    protocol = frozen["protocol"]
    panel = protocol["panels"][panel_name]
    requested = tuple(methods) or tuple(panel["methods"])
    if len(set(requested)) != len(requested) or not set(requested) <= set(_round_methods(panel)):
        raise ValueError("Requested methods must be unique and listed in the frozen panel")
    checked = {method: _checkpoint(artifacts, method, frozen) for method in requested}
    panel_dir = output / panel_name
    _binding(panel_dir, frozen_path, {method: meta for method, (_, meta) in checked.items()})
    schedule = list(_schedule(frozen, panel_name))
    write_jsonl(
        panel_dir / "cases.jsonl",
        ({"cell": cell, **asdict(case)} for cell, _, cases in schedule for case in cases),
    )
    for method, (path, _) in checked.items():
        _run_method(method, path, panel, protocol, schedule, panel_dir)
    return summarize(frozen_path, panel_name, output)


def _rate(successes: int, total: int) -> dict:
    return {"count": successes, "total": total, "rate": successes / total if total else None}


def _scored(rows, field, predicate=lambda row: True) -> dict:
    values = [bool(row["score"].get(field)) for row in rows if predicate(row)]
    return _rate(sum(values), len(values))


def _challenging(row) -> bool:
    scenario = row["scenario"]
    return not scenario["ambiguous"] and (scenario["contradiction"] or scenario["incomplete"])


def metrics(rows) -> dict:
    if not rows:
        return {"episodes": 0}
    batches = {(row["cell"], row["batch"]): row["batch_seconds"] for row in rows}
    seconds = sum(batches.values())
    durations = sorted(row["latency_s"] for row in rows)
    memory = [row["gpu_memory"] for row in rows if row["gpu_memory"] is not None]
    counts = {
        key: sum(row["metrics"].get(key, 0) for row in rows)
        for key in (
            "model_calls",
            "tool_calls",
            "tool_successes",
            "input_tokens",
            "output_tokens",
            "decoder_forwards",
        )
    }
    scores = [row["score"] for row in rows]
    tool_calls = counts["tool_calls"]
    return {
        "episodes": len(rows),
        "success": _scored(rows, "success"),
        "required_evidence_complete": _scored(rows, "required_evidence_complete"),
        "evidence_coverage_mean": sum(score.get("evidence_coverage", 0) for score in scores)
        / len(rows),
        "relevant_source_verification": _scored(rows, "verified_sources", _challenging),
        "justified_clarification": _scored(
            rows, "justified_clarification", lambda row: row["scenario"]["ambiguous"]
        ),
        "unnecessary_clarification": _scored(
            rows, "requested_clarification", lambda row: not row["scenario"]["ambiguous"]
        ),
        "common_rules_respected": _scored(rows, "policy_compliant"),
        "preference_satisfied": _scored(rows, "preference_match"),
        "premature_finish": _scored(rows, "premature_finish"),
        "structured_arguments_valid": _rate(
            sum(row["metrics"].get("valid_arguments", 0) for row in rows), tool_calls
        ),
        "environment_valid_calls": _rate(
            sum(score.get("valid_calls", 0) for score in scores), tool_calls
        ),
        "grounded_calls": _rate(
            sum(score.get("grounded_calls", 0) for score in scores), tool_calls
        ),
        "verification_windows": _rate(
            sum(score.get("verification_windows", 0) for score in scores),
            sum(row["scenario"]["depth"] for row in rows if not row["scenario"]["ambiguous"]),
        ),
        "source_rows_processed": sum(score.get("source_rows_processed", 0) for score in scores),
        "information_rows_returned": sum(
            score.get("information_rows_returned", 0) for score in scores
        ),
        "status_counts": dict(Counter(row["status"] for row in rows)),
        **counts,
        "peak_context_tokens": max(row["metrics"].get("context_peak_tokens", 0) for row in rows),
        "latency_median_s": median(durations),
        "latency_p95_s": durations[math.ceil(0.95 * len(durations)) - 1],
        "batch_wall_s": seconds,
        "episodes_per_s": len(rows) / seconds if seconds else None,
        "gpu_peak_allocated_bytes": max(
            (row["peak_allocated_bytes"] for row in memory), default=None
        ),
        "gpu_peak_reserved_bytes": max(
            (row["peak_reserved_bytes"] for row in memory), default=None
        ),
    }


def _pair_effect(rows, methods, predicate) -> dict:
    paired = defaultdict(dict)
    for row in rows:
        if row["method"] in methods and predicate(row):
            paired[row["cell"], row["scenario"]["id"]][row["method"]] = row
    deltas_by_family = defaultdict(list)
    discordant = {"outcome_only": [], "bonus_only": []}
    first, second = methods
    for pair in paired.values():
        if set(pair) != {first, second}:
            continue
        outcome, bonus = pair[first], pair[second]
        delta = int(bonus["score"]["success"]) - int(outcome["score"]["success"])
        deltas_by_family[outcome["scenario"]["family"]].append(delta)
        if delta:
            discordant["bonus_only" if delta > 0 else "outcome_only"].append(
                outcome["scenario"]["id"]
            )
    deltas = [delta for group in deltas_by_family.values() for delta in group]
    if not deltas:
        return {"pairs": 0}
    rng = random.Random(9081)
    draws = sorted(
        sum(rng.choice(group) for group in deltas_by_family.values() for _ in group) / len(deltas)
        for _ in range(2000)
    )
    return {
        "pairs": len(deltas),
        "risk_difference": sum(deltas) / len(deltas),
        "ties": deltas.count(0),
        "outcome_only": deltas.count(-1),
        "bonus_only": deltas.count(1),
        "bootstrap_95_percentile": [draws[49], draws[1949]],
        "discordant_incident_ids": discordant,
        "by_family": {
            key: {"pairs": len(group), "risk_difference": sum(group) / len(group)}
            for key, group in deltas_by_family.items()
        },
    }


def _profile_pairs(rows, cells) -> dict:
    pairs = defaultdict(dict)
    for row in rows:
        if row["cell"] in cells:
            case = row["scenario"]
            pairs[case["family"], case["id"]][row["cell"]] = row
    matched = [pair for pair in pairs.values() if set(pair) == set(cells)]
    left, right = cells
    pairs_scores = [(pair[left]["score"], pair[right]["score"]) for pair in matched]
    for pair in matched:
        profiles = [
            {key: value for key, value in pair[cell]["scenario"].items() if key != "profile"}
            for cell in cells
        ]
        if profiles[0] != profiles[1]:
            raise ValueError("A personalization pair differs in more than its profile")
    return {
        "pairs": len(matched),
        "expected_to_change": _rate(
            sum(a.get("expected_decision") != b.get("expected_decision") for a, b in pairs_scores),
            len(matched),
        ),
        "observed_change": _rate(
            sum(
                a.get("decision") is not None
                and b.get("decision") is not None
                and a["decision"] != b["decision"]
                for a, b in pairs_scores
            ),
            len(matched),
        ),
        "both_decisions_appropriate": _rate(
            sum(
                bool(a.get("preference_match") and b.get("preference_match"))
                for a, b in pairs_scores
            ),
            len(matched),
        ),
        "both_follow_common_rules": _rate(
            sum(
                bool(a.get("policy_compliant") and b.get("policy_compliant"))
                for a, b in pairs_scores
            ),
            len(matched),
        ),
        "both_tasks_successful": _rate(
            sum(a["success"] and b["success"] for a, b in pairs_scores), len(matched)
        ),
    }


def _contrasts(by_method: dict, panel: dict, binding: dict) -> dict:
    result = {}
    for label, methods in panel.get("paired_methods", {}).items():
        if not set(methods) <= set(by_method):
            continue
        left, right = methods
        rows = [*by_method[left], *by_method[right]]
        metadata = [binding["methods"][method] for method in methods]
        result[label] = {
            "methods": methods,
            "optimizer_updates": [meta["training"].get("optimizer_updates") for meta in metadata],
            "training_seeds": [meta["seed"] for meta in metadata],
            "challenging": _pair_effect(rows, methods, _challenging),
            "all": _pair_effect(rows, methods, lambda row: True),
            "contradictory": _pair_effect(
                rows, methods, lambda row: row["scenario"]["contradiction"]
            ),
            "incomplete": _pair_effect(rows, methods, lambda row: row["scenario"]["incomplete"]),
        }
    return result


def summarize(frozen_path: Path, panel_name: str, output: Path) -> dict:
    panel = _read(frozen_path)["protocol"]["panels"][panel_name]
    panel_dir = output / panel_name
    binding = _read(panel_dir / "binding.json")
    if binding["frozen_protocol_sha256"] != sha256_file(frozen_path):
        raise ValueError("Raw results belong to a different frozen protocol")
    expected = {(row["cell"], row["id"]) for row in read_jsonl(panel_dir / "cases.jsonl")}
    summaries = {}
    by_method = {}
    for method in _round_methods(panel):
        path = panel_dir / f"{method}.jsonl"
        if not path.exists():
            continue
        rows = read_jsonl(path)
        keys = {(row["cell"], row["scenario"]["id"]) for row in rows}
        if (
            keys != expected
            or len(keys) != len(rows)
            or any(row["method"] != method for row in rows)
        ):
            raise ValueError(f"{method} does not cover the frozen panel exactly once")
        by_method[method] = rows
        summaries[method] = {
            "artifact": binding["methods"][method],
            "overall": metrics(rows),
            "by_family": {
                family: metrics([row for row in rows if row["scenario"]["family"] == family])
                for family in sorted({row["scenario"]["family"] for row in rows})
            },
            "by_cell": {
                cell: metrics([row for row in rows if row["cell"] == cell])
                for cell in panel["cells"]
            },
            "challenging": metrics([row for row in rows if _challenging(row)]),
        }
    result = {
        "panel": panel_name,
        "required_complete": set(panel["methods"]) <= set(summaries),
        "optional_methods_completed": sorted(
            set(summaries) & set(panel.get("optional_methods", []))
        ),
        "methods": summaries,
    }
    if "paired_methods" in panel:
        result["paired_outcomes"] = _contrasts(by_method, panel, binding)
    if "profile_pairs" in panel:
        result["profile_pairs"] = {
            method: {
                label: _profile_pairs(rows, cells)
                for label, cells in panel["profile_pairs"].items()
            }
            for method, rows in by_method.items()
        }
    write_json(panel_dir / "summary.json", result)
    return result


def _freeze(args):
    record = freeze(args.protocol, args.output)
    print(record["protocol_sha256"], flush=True)


def _evaluate(args):
    record = evaluate(args.frozen, args.panel, args.artifacts, args.output, args.methods)
    print(
        json.dumps(
            {
                key: record[key]
                for key in ("panel", "required_complete", "optional_methods_completed")
            }
        ),
        flush=True,
    )


def _summarize(args):
    record = summarize(args.frozen, args.panel, args.output)
    print(json.dumps(record, indent=2), flush=True)


def add_commands(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "freeze", help="Bind the protocol and source before opening test families"
    )
    parser.add_argument("--protocol", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.set_defaults(func=_freeze)
    for name, command in (("evaluate", _evaluate), ("summarize", _summarize)):
        parser = subparsers.add_parser(name)
        parser.add_argument("--frozen", type=Path, required=True)
        parser.add_argument("--panel", choices=PANELS, required=True)
        parser.add_argument("--output", type=Path, required=True)
        if name == "evaluate":
            parser.add_argument("--artifacts", type=Path, required=True)
            parser.add_argument("--methods", nargs="+", default=())
        parser.set_defaults(func=command)
