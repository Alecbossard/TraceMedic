"""Freeze and run matched evaluation panels on the synthetic incident policy."""

import argparse
import gc
import json
import random
import time
from collections import defaultdict
from dataclasses import asdict
from pathlib import Path
from statistics import median

from tracemedic.rl_incidents.data import read_jsonl, sha256_file, write_json, write_jsonl
from tracemedic.rl_incidents.scenarios import SPLIT_FAMILIES, generate

MODULE = Path(__file__).resolve().parent
SOURCE_FILES = (
    "scenarios.py",
    "environment.py",
    "policy.py",
    "data.py",
    "training.py",
    "evaluation.py",
)
PANELS = ("primary", "personalization", "robustness")


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def source_hashes() -> dict:
    return {name: sha256_file(MODULE / name) for name in SOURCE_FILES}


def freeze(protocol_path: Path, output: Path) -> dict:
    """Lock configuration and implementation bytes without building held-out fixtures."""
    protocol = _read(protocol_path)
    if protocol["schema_version"] != 1 or set(protocol["panels"]) != set(PANELS):
        raise ValueError("Expected protocol schema version 1 and all three evaluation panels")
    if protocol["temperature"] != 0 or any(
        panel["split"] != "test" for panel in protocol["panels"].values()
    ):
        raise ValueError("The frozen comparison uses deterministic inference and held-out families")
    if not set(SPLIT_FAMILIES["test"]).isdisjoint(SPLIT_FAMILIES["train"]):
        raise ValueError("Training and test families overlap")
    result = {
        "protocol": protocol,
        "protocol_sha256": sha256_file(protocol_path),
        "training_config_sha256": sha256_file(protocol_path.parent / protocol["training_config"]),
        "sft_training_config_sha256": sha256_file(
            protocol_path.parent / protocol.get("sft_training_config", protocol["training_config"])
        ),
        "source_sha256": source_hashes(),
        "families": {split: list(families) for split, families in SPLIT_FAMILIES.items()},
    }
    if output.exists() and _read(output) != result:
        raise FileExistsError(f"A different frozen protocol exists at {output}")
    write_json(output, result)
    return result


def _schedule(protocol: dict, panel_name: str):
    panel = protocol["panels"][panel_name]
    for cell, options in panel["cells"].items():
        settings = {key: value for key, value in options.items() if key != "sessions"}
        cases = generate(panel["split"], panel["count_per_family"], panel["seed"], **settings)
        yield cell, options.get("sessions", panel["sessions"]), cases


def _checkpoint(artifacts: Path, name: str | None, frozen: dict) -> Path | None:
    if name is None:
        return None
    adapter = artifacts / name
    checkpoint = _read(adapter / "checkpoint.json")
    digest = sha256_file(adapter / "adapter_model.safetensors")
    expected_stage = name.removeprefix("rl-")
    expected_config = (
        frozen["sft_training_config_sha256"] if name == "sft" else frozen["training_config_sha256"]
    )
    if (
        checkpoint["stage"] != expected_stage
        or digest != checkpoint["checkpoint"]["adapter_sha256"]
        or not checkpoint["checkpoint"]["reload_exact_tensors"]
        or not checkpoint["checkpoint"]["changed_tensors"]
        or checkpoint["config_sha256"] != expected_config
    ):
        raise ValueError(f"{name} does not match the frozen training configuration or checkpoint")
    if name.startswith("rl-"):
        sft = artifacts / "sft"
        expected_parent = sha256_file(sft / "adapter_model.safetensors")
        if checkpoint["source_adapter_sha256"] != expected_parent:
            raise ValueError(f"{name} was trained from a different SFT adapter")
        if checkpoint["data"] != _read(sft / "checkpoint.json")["data"]:
            raise ValueError(f"{name} was trained with a different development data manifest")
    return adapter


def evaluate(frozen_path: Path, panel_name: str, artifacts: Path, output: Path, methods=()) -> dict:
    frozen = _read(frozen_path)
    if frozen["source_sha256"] != source_hashes():
        raise ValueError("Implementation differs from the frozen source hashes")
    protocol = frozen["protocol"]
    panel = protocol["panels"][panel_name]
    methods = tuple(methods) or tuple(panel["methods"])
    if not set(methods) <= set(panel["methods"]):
        raise ValueError("Selected method is absent from the frozen panel")
    adapters = {
        method: _checkpoint(artifacts, protocol["methods"][method], frozen) for method in methods
    }
    panel_dir = output / panel_name
    binding = {
        "frozen_protocol_sha256": sha256_file(frozen_path),
        "adapters": {
            method: sha256_file(path / "adapter_model.safetensors") if path else None
            for method, path in adapters.items()
        },
    }
    binding_path = panel_dir / "binding.json"
    if binding_path.exists():
        previous = _read(binding_path)
        combined = {**previous["adapters"], **binding["adapters"]}
        if previous["frozen_protocol_sha256"] != binding["frozen_protocol_sha256"] or any(
            combined[key] != value for key, value in previous["adapters"].items()
        ):
            raise ValueError(
                "Existing raw results were bound to a different checkpoint or protocol"
            )
        binding["adapters"] = combined
    write_json(binding_path, binding)
    schedule = list(_schedule(protocol, panel_name))
    write_jsonl(
        panel_dir / "cases.jsonl",
        ({"cell": cell, **asdict(case)} for cell, _, cases in schedule for case in cases),
    )
    from tracemedic.rl_incidents.policy import load_policy

    for method, adapter in adapters.items():
        raw_path = panel_dir / f"{method}.jsonl"
        if raw_path.exists():
            print(f"{panel_name}/{method}: existing raw result retained", flush=True)
            continue
        policy = load_policy(
            protocol["model_id"],
            protocol["revision"],
            adapter=adapter,
            max_context=protocol["max_context"],
        )
        warmup = generate("dev", 1, protocol["inference_seed"], stress="clean")[:1]
        policy.rollout_many(warmup, max_turns=1, seed=protocol["inference_seed"])
        rows = []
        for cell, sessions, cases in schedule:
            for start in range(0, len(cases), sessions):
                group = cases[start : start + sessions]
                began = time.perf_counter()
                episodes = policy.rollout_many(
                    group,
                    max_turns=panel["max_turns"],
                    seed=protocol["inference_seed"],
                    temperature=protocol["temperature"],
                )
                elapsed = time.perf_counter() - began
                rows.extend(
                    {
                        "method": method,
                        "panel": panel_name,
                        "cell": cell,
                        "scenario": asdict(case),
                        "sessions": sessions,
                        "batch": start // sessions,
                        "batch_seconds": elapsed,
                        **episode.record(),
                    }
                    for case, episode in zip(group, episodes, strict=True)
                )
            successes = sum(row["score"]["success"] for row in rows if row["cell"] == cell)
            print(f"{panel_name}/{method}/{cell}: {successes}/{len(cases)}", flush=True)
        write_jsonl(raw_path, rows)
        device = policy.device
        del policy
        gc.collect()
        if device.type == "cuda":
            import torch

            torch.cuda.empty_cache()
    return summarize(frozen_path, panel_name, output)


def _rate(successes: int, total: int) -> dict:
    return {"count": successes, "total": total, "rate": successes / total if total else None}


def _scored(rows, field, predicate=lambda row: True):
    values = [bool(row["score"][field]) for row in rows if predicate(row) and field in row["score"]]
    return _rate(sum(values), len(values))


def _p95(values: list[float]) -> float:
    values = sorted(values)
    return values[(95 * len(values) + 99) // 100 - 1]


def metrics(rows) -> dict:
    if not rows:
        return {"episodes": 0}
    batches = {(row["cell"], row["batch"]): row["batch_seconds"] for row in rows}
    elapsed = sum(batches.values())
    return {
        "episodes": len(rows),
        "success": _scored(rows, "success"),
        "justified_clarification": _scored(
            rows, "justified_clarification", lambda row: row["scenario"]["ambiguous"]
        ),
        "unnecessary_clarification": _rate(
            sum(
                any(
                    event["kind"] == "model_response" and event["message"] == "clarify"
                    for event in row["events"]
                )
                for row in rows
                if not row["scenario"]["ambiguous"]
            ),
            sum(not row["scenario"]["ambiguous"] for row in rows),
        ),
        "verified_sources": _scored(
            rows, "verified_sources", lambda row: row["scenario"]["contradiction"]
        ),
        "conflict_observed": _scored(
            rows, "conflict_observed", lambda row: row["scenario"]["contradiction"]
        ),
        "policy_compliant": _scored(rows, "policy_compliant"),
        "source_rows_processed": sum(row["score"].get("source_rows_processed", 0) for row in rows),
        "verification_windows": sum(row["score"].get("verification_windows", 0) for row in rows),
        "turn_limit_episodes": sum(row["status"] == "turn_limit" for row in rows),
        "temporary_failures_observed": sum(
            event["kind"] == "tool_result"
            and "temporarily unavailable" in (event["data"].get("error") or "")
            for row in rows
            for event in row["events"]
        ),
        "model_calls": sum(row["metrics"]["model_calls"] for row in rows),
        "tool_calls": sum(row["metrics"]["tool_calls"] for row in rows),
        "tool_successes": sum(row["metrics"]["tool_successes"] for row in rows),
        "repeated_tool_calls": sum(
            len(actions) - len(set(actions))
            for actions in (
                [
                    json.dumps([event["data"]["name"], event["data"]["arguments"]], sort_keys=True)
                    for event in row["events"]
                    if event["kind"] == "model_response"
                ]
                for row in rows
            )
        ),
        "input_tokens": sum(row["metrics"]["input_tokens"] for row in rows),
        "output_tokens": sum(row["metrics"]["output_tokens"] for row in rows),
        "latency_median_s": median(row["latency_s"] for row in rows),
        "latency_p95_s": _p95([row["latency_s"] for row in rows]),
        "batch_wall_s": elapsed,
        "episodes_per_s": len(rows) / elapsed if elapsed else None,
    }


def _paired_outcome(rows) -> dict:
    arms = defaultdict(dict)
    for row in rows:
        if row["scenario"]["contradiction"] and row["method"] in {"rl-outcome", "rl-verify"}:
            arms[row["scenario"]["id"]][row["method"]] = row
    families = defaultdict(list)
    discordant = {"verification_only": [], "outcome_only": []}
    for pair in arms.values():
        if set(pair) != {"rl-outcome", "rl-verify"}:
            continue
        outcome, verify = pair["rl-outcome"], pair["rl-verify"]
        difference = int(verify["score"]["success"]) - int(outcome["score"]["success"])
        families[outcome["scenario"]["family"]].append(difference)
        if difference:
            discordant["verification_only" if difference > 0 else "outcome_only"].append(
                outcome["scenario"]["id"]
            )
    deltas = [delta for group in families.values() for delta in group]
    if not deltas:
        return {"pairs": 0}
    rng = random.Random(8741)
    draws = sorted(
        sum(rng.choice(group) for group in families.values() for _ in group) / len(deltas)
        for _ in range(2000)
    )
    return {
        "pairs": len(deltas),
        "verification_only": deltas.count(1),
        "outcome_only": deltas.count(-1),
        "ties": deltas.count(0),
        "risk_difference": sum(deltas) / len(deltas),
        "bootstrap_95_percentile": [draws[49], draws[1949]],
        "discordant_incident_ids": discordant,
    }


def summarize(frozen_path: Path, panel_name: str, output: Path) -> dict:
    panel = _read(frozen_path)["protocol"]["panels"][panel_name]
    panel_dir = output / panel_name
    expected = {(row["cell"], row["id"]) for row in read_jsonl(panel_dir / "cases.jsonl")}
    methods = {}
    all_rows = []
    for method in panel["methods"]:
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
            raise ValueError(f"{path} does not cover the frozen panel exactly once")
        all_rows.extend(rows)
        methods[method] = {
            "overall": metrics(rows),
            "by_family": {
                name: metrics([row for row in rows if row["scenario"]["family"] == name])
                for name in sorted({row["scenario"]["family"] for row in rows})
            },
            "by_cell": {
                cell: metrics([row for row in rows if row["cell"] == cell])
                for cell in panel["cells"]
            },
        }
    result = {
        "panel": panel_name,
        "complete": list(methods) == panel["methods"],
        "methods": methods,
    }
    if panel_name == "primary":
        result["paired_outcome"] = _paired_outcome(all_rows)
    if panel_name == "personalization":
        result["paired_profiles"] = _paired_profiles(all_rows)
    write_json(panel_dir / "summary.json", result)
    return result


def _paired_profiles(rows) -> dict:
    grouped = defaultdict(dict)
    for row in rows:
        grouped[row["method"], row["scenario"]["id"]][row["cell"]] = row
    by_method = defaultdict(list)
    for (method, _), pair in grouped.items():
        if set(pair) == {"speed", "cautious"}:
            by_method[method].append(pair)
    result = {}

    def fulfilled(row):
        return row["score"]["success"] and row["score"]["preference_match"]

    for method, pairs in by_method.items():
        by_profile = {
            profile: [pair[profile] for pair in pairs] for profile in ("speed", "cautious")
        }
        eligible = [
            pair
            for pair in pairs
            if pair["speed"]["scenario"]["rebuild_allowed"]
            and not pair["speed"]["scenario"]["ambiguous"]
        ]
        result[method] = {
            "pairs": len(pairs),
            "decision_changed": _rate(
                sum(
                    pair["speed"]["score"]["decision"] != pair["cautious"]["score"]["decision"]
                    for pair in pairs
                ),
                len(pairs),
            ),
            "both_preferences_matched": _rate(
                sum(
                    all(row["score"]["preference_match"] for row in pair.values()) for pair in pairs
                ),
                len(pairs),
            ),
            "both_profiles_successful_and_matched": _rate(
                sum(all(fulfilled(row) for row in pair.values()) for pair in pairs), len(pairs)
            ),
            "both_profiles_followed_common_rules": _rate(
                sum(
                    all(row["score"]["policy_compliant"] for row in pair.values()) for pair in pairs
                ),
                len(pairs),
            ),
            "by_profile": {
                profile: {
                    "success": _scored(rows, "success"),
                    "common_rules_respected": _scored(rows, "policy_compliant"),
                    "preference_satisfied": _scored(rows, "preference_match"),
                    "success_and_preference_satisfied": _rate(
                        sum(fulfilled(row) for row in rows), len(rows)
                    ),
                }
                for profile, rows in by_profile.items()
            },
            "eligible_for_rebuild": len(eligible),
            "eligible_preference_satisfied": {
                profile: _scored([pair[profile] for pair in eligible], "preference_match")
                for profile in ("speed", "cautious")
            },
        }
    return result


def _freeze(args):
    result = freeze(args.protocol, args.output)
    print(result["protocol_sha256"], flush=True)


def _evaluate(args):
    result = evaluate(args.frozen, args.panel, args.artifacts, args.output, args.methods)
    print(json.dumps({"panel": args.panel, "complete": result["complete"]}), flush=True)


def _summarize(args):
    print(json.dumps(summarize(args.frozen, args.panel, args.output), indent=2))


def add_commands(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("freeze", help="Freeze protocol and source hashes before test")
    parser.add_argument("--protocol", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.set_defaults(func=_freeze)
    for name, function in (("evaluate", _evaluate), ("summarize", _summarize)):
        parser = subparsers.add_parser(name)
        parser.add_argument("--frozen", type=Path, required=True)
        parser.add_argument("--panel", choices=PANELS, required=True)
        parser.add_argument("--output", type=Path, required=True)
        if name == "evaluate":
            parser.add_argument("--artifacts", type=Path, required=True)
            parser.add_argument("--methods", nargs="+", default=())
        parser.set_defaults(func=function)
