"""Freeze reserved fixtures, evaluate paired interventions, and retain raw traces."""

import argparse
import gc
import hashlib
import json
import time
from collections import Counter, defaultdict
from dataclasses import asdict
from pathlib import Path

from tracemedic.rl_incidents.data import read_jsonl, sha256_file, write_json, write_jsonl
from tracemedic.structured_incidents.evaluation import (
    _binding,
    _pair_effect,
    _rate,
    _run_batch,
)
from tracemedic.structured_incidents.evaluation import (
    metrics as structured_metrics,
)

MODULE = Path(__file__).resolve().parent
SOURCES = (
    "environment.py",
    "scenarios.py",
    "policy.py",
    "training.py",
    "evaluation.py",
    "../structured_incidents/environment.py",
    "../structured_incidents/scenarios.py",
    "../structured_incidents/policy.py",
    "../structured_incidents/training.py",
    "../structured_incidents/evaluation.py",
    "../rl_incidents/data.py",
    "../rl_incidents/policy.py",
)
PANELS = ("personalization", "verification")


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def source_hashes() -> dict:
    return {name: sha256_file(MODULE / name) for name in SOURCES}


def _case_digest(cases: list[dict]) -> str:
    content = json.dumps(cases, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def freeze(protocol_path: Path, output: Path) -> dict:
    """Materialize the exact reserved fixtures and bind them before any inference."""
    from tracemedic.constrained_incidents.scenarios import SPLIT_FAMILIES

    protocol = _read(protocol_path)
    if protocol["schema_version"] != 1 or set(protocol["panels"]) != set(PANELS):
        raise ValueError("Expected the two constrained incident panels")
    if protocol["temperature"] != 0:
        raise ValueError("Test inference uses greedy decoding")
    families = {name: list(values) for name, values in SPLIT_FAMILIES.items()}
    if not set(families["test"]).isdisjoint(families["train"] + families["dev"]):
        raise ValueError("Reserved families overlap development families")
    cases = {}
    for panel_name, panel in protocol["panels"].items():
        methods = panel["methods"]
        if (
            not methods
            or len(methods) != len(set(methods))
            or not set(methods) <= set(protocol["methods"])
        ):
            raise ValueError(f"{panel_name} references duplicate or unknown methods")
        for value in ("count_per_family", "sessions", "max_turns"):
            if panel[value] < 1:
                raise ValueError(f"{panel_name} requires positive {value}")
        cases[panel_name] = _materialize(panel, families["test"])
    result = {
        "protocol": protocol,
        "protocol_sha256": sha256_file(protocol_path),
        "source_sha256": source_hashes(),
        "families": families,
        "training_config_sha256": {
            name: sha256_file(protocol_path.parent / path)
            for name, path in protocol["training_configs"].items()
        },
        "cases": cases,
        "case_sha256": {panel: _case_digest(rows) for panel, rows in cases.items()},
    }
    if output.exists():
        if _read(output) != result:
            raise FileExistsError(f"A different frozen experiment already exists at {output}")
        return result
    write_json(output, result)
    return result


def _materialize(panel: dict, families: list[str]) -> list[dict]:
    from tracemedic.constrained_incidents.scenarios import generate

    rows = []
    for cell, options in panel["cells"].items():
        options = dict(options)
        sessions = options.pop("sessions", panel["sessions"])
        cases = generate("test", panel["count_per_family"], panel["seed"], **options)
        if sessions < 1 or {case.family for case in cases} != set(families):
            raise ValueError(f"{cell} failed its frozen session or family plan")
        rows.extend(
            {"cell": cell, "sessions": sessions, "scenario": asdict(case)} for case in cases
        )
    _check_profile_pairs(rows, panel.get("profile_pairs", {}))
    return rows


def _scope_key(row: dict) -> tuple[str, str]:
    return row["cell"], row["scenario"]["id"]


def _check_profile_pairs(rows: list[dict], pairs: dict) -> None:
    for label, (first, second) in pairs.items():
        first_cases = {r["scenario"]["id"]: r["scenario"] for r in rows if r["cell"] == first}
        second_cases = {r["scenario"]["id"]: r["scenario"] for r in rows if r["cell"] == second}
        if not first_cases or set(first_cases) != set(second_cases):
            raise ValueError(f"{label} lacks matched scenario IDs")
        for ident, fast in first_cases.items():
            audit = second_cases[ident]
            invariant = {key for key in fast if key != "profile"}
            if any(fast[key] != audit[key] for key in invariant) or {
                fast["profile"],
                audit["profile"],
            } != {"fast", "audit"}:
                raise ValueError(f"{ident} changed more than its profile")


def load_frozen(path: Path, *, check_source: bool = True) -> dict:
    frozen = _read(path)
    if check_source and frozen["source_sha256"] != source_hashes():
        raise ValueError("Current code differs from the frozen source hashes")
    if set(frozen["cases"]) != set(PANELS):
        raise ValueError("Frozen experiment lacks a required panel")
    for panel, rows in frozen["cases"].items():
        if not rows or len({_scope_key(row) for row in rows}) != len(rows):
            raise ValueError(f"{panel} has an empty or duplicate frozen fixture list")
        if _case_digest(rows) != frozen["case_sha256"][panel]:
            raise ValueError(f"{panel} fixture bytes changed since freeze")
    return frozen


def _verified_adapter(adapter: Path) -> tuple[dict, str]:
    record = _read(adapter / "checkpoint.json")
    state = record["checkpoint"]
    digest = sha256_file(adapter / "adapter_model.safetensors")
    if (
        digest != state["adapter_sha256"]
        or not state["reload_exact_tensors"]
        or not state["changed_tensors"]
        or state.get("reload_max_probe_logit_delta", 0.0) > 1e-5
    ):
        raise ValueError(f"{adapter} failed checkpoint hash or reload validation")
    return record, digest


def _checkpoint(artifacts: Path, method: str, frozen: dict) -> tuple[Path | None, dict]:
    protocol = frozen["protocol"]
    spec = protocol["methods"][method]
    if spec["runner"] == "rule":
        return None, {"runner": "rule"}
    adapter = artifacts / spec["artifact"]
    record, digest = _verified_adapter(adapter)
    config = record["config"]
    for key in ("model_id", "revision"):
        if config[key] != protocol[key]:
            raise ValueError(f"{method} was trained on a different base model")
    if record["stage"] != spec["stage"] or config["seed"] != spec["seed"]:
        raise ValueError(f"{method} does not match the preregistered stage and seed")
    if "fixed_adapter_sha256" in spec:
        if digest != spec["fixed_adapter_sha256"]:
            raise ValueError(f"{method} differs from the released checkpoint")
    else:
        parent, parent_digest = _verified_adapter(artifacts / protocol["sft_artifact"])
        configs = frozen["training_config_sha256"]
        if (
            parent["stage"] != "sft"
            or parent.get("experiment") != "constrained-incidents"
            or record.get("experiment") != "constrained-incidents"
            or parent["source_adapter_sha256"] != protocol["sft_source_sha256"]
            or parent["config_sha256"] != configs["sft"]
            or record["config_sha256"] != configs["rl"]
            or record["source_adapter_sha256"] != parent_digest
            or record["data"] != parent["data"]
        ):
            raise ValueError(f"{method} differs from frozen training config, data or SFT lineage")
    return adapter, {
        "runner": "model",
        "runtime_filter": spec.get("runtime_filter", False),
        "adapter_sha256": digest,
        "adapter_config_sha256": sha256_file(adapter / "adapter_config.json"),
        "checkpoint_manifest_sha256": sha256_file(adapter / "checkpoint.json"),
        "parent_adapter_sha256": record.get("source_adapter_sha256"),
        "config_sha256": record["config_sha256"],
        "stage": record["stage"],
        "seed": config["seed"],
        "training": record["training"],
        "hardware": record.get("hardware"),
    }


def _schedule(frozen: dict, panel_name: str):
    from tracemedic.constrained_incidents.scenarios import Scenario

    grouped = defaultdict(list)
    for row in frozen["cases"][panel_name]:
        grouped[row["cell"], row["sessions"]].append(Scenario(**row["scenario"]))
    return [(cell, sessions, cases) for (cell, sessions), cases in grouped.items()]


def _rule_record(case, max_turns: int) -> dict:
    from tracemedic.constrained_incidents.environment import ConstrainedEnv, systematic

    started = time.perf_counter()
    env = ConstrainedEnv(case)
    events = []
    successes = 0
    for _ in range(max_turns):
        if env.done:
            break
        action = systematic(env)
        result = env.step(action.name, action.arguments)
        events.append({"kind": "rule_action", "message": action.name, "data": action.model_dump()})
        events.append(
            {"kind": "tool_result", "message": action.name, "data": env.trace[-1]["data"]}
        )
        successes += int(result.ok)
    calls = len(env.trace)
    return {
        "score": env.score(),
        "status": "completed" if env.done else "turn_limit",
        "metrics": {
            "model_calls": 0,
            "tool_calls": calls,
            "tool_successes": successes,
            "input_tokens": 0,
            "output_tokens": 0,
            "decoder_forwards": 0,
            "context_peak_tokens": 0,
            "valid_arguments": calls,
        },
        "events": events,
        "latency_s": time.perf_counter() - started,
    }


def _execute_batch(policy, cases: list, panel: dict, protocol: dict):
    if policy is not None:
        return _run_batch(policy, cases, panel, protocol)
    started = time.perf_counter()
    rows = [_rule_record(case, panel["max_turns"]) for case in cases]
    return rows, time.perf_counter() - started, None


def _check_rows(rows: list[dict], expected: list[dict], method: str) -> None:
    original = {_scope_key(row): (row["sessions"], row["scenario"]) for row in expected}
    observed = {_scope_key(row): (row["sessions"], row["scenario"]) for row in rows}
    if (
        observed != original
        or len(rows) != len(original)
        or any(row["method"] != method for row in rows)
    ):
        raise ValueError(f"{method} has incomplete, duplicate, or changed frozen cases")


def _run_method(method, adapter, panel, protocol, schedule, frozen_cases, panel_dir):
    raw_path = panel_dir / f"{method}.jsonl"
    if raw_path.exists():
        _check_rows(read_jsonl(raw_path), frozen_cases, method)
        print(f"{method}: existing raw result retained", flush=True)
        return
    policy = None
    if adapter is not None:
        from tracemedic.constrained_incidents.policy import load_policy
        from tracemedic.constrained_incidents.scenarios import generate

        policy = load_policy(
            model_id=protocol["model_id"],
            revision=protocol["revision"],
            adapter=adapter,
            runtime_filter=protocol["methods"][method].get("runtime_filter", False),
            max_context=protocol["max_context"],
        )
        warmup = generate("dev", 1, protocol["inference_seed"], stress="clean")[:1]
        policy.rollout_many(warmup, max_turns=1, seed=protocol["inference_seed"])

    all_rows = []
    for cell, sessions, cases in schedule:
        partial = panel_dir / "cells" / method / f"{cell}.jsonl"
        if partial.exists():
            rows = read_jsonl(partial)
            _check_rows(rows, [row for row in frozen_cases if row["cell"] == cell], method)
            all_rows.extend(rows)
            continue
        rows = []
        for start in range(0, len(cases), sessions):
            group = cases[start : start + sessions]
            records, seconds, memory = _execute_batch(policy, group, panel, protocol)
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
    frozen = load_frozen(frozen_path)
    protocol = frozen["protocol"]
    panel = protocol["panels"][panel_name]
    requested = tuple(methods) or tuple(panel["methods"])
    if len(set(requested)) != len(requested) or not set(requested) <= set(panel["methods"]):
        raise ValueError("Requested methods must be unique and part of the frozen panel")
    checked = {method: _checkpoint(artifacts, method, frozen) for method in requested}
    panel_dir = output / panel_name
    _binding(panel_dir, frozen_path, {method: binding for method, (_, binding) in checked.items()})
    frozen_cases = frozen["cases"][panel_name]
    write_jsonl(panel_dir / "cases.jsonl", frozen_cases)
    schedule = _schedule(frozen, panel_name)
    for method, (adapter, binding) in checked.items():
        _run_method(method, adapter, panel, protocol, schedule, frozen_cases, panel_dir)
        if _checkpoint(artifacts, method, frozen)[1] != binding:
            raise ValueError(f"{method} changed during evaluation")
    return summarize(frozen_path, panel_name, output)


def _events(row: dict, kind: str) -> list[dict]:
    return [event["data"] for event in row["events"] if event["kind"] == kind]


def _proposals(row: dict) -> list[dict]:
    return _events(row, "action_proposal") or _events(row, "rule_action")


def _decision(actions: list[dict]) -> str | None:
    for action in actions:
        if action["name"] == "repair":
            return action["arguments"]["strategy"]
        if action["name"] == "clarify":
            return "clarify"
    return None


def _proposed_decision(row: dict) -> str | None:
    return _decision(_proposals(row))


def _executed_decision(row: dict) -> str | None:
    return _decision(_events(row, "model_response") or _events(row, "rule_action"))


def _decision_matches(decision: str | None, row: dict) -> bool:
    return decision is not None and decision == row["score"].get("expected_decision")


def _estimate(rows, outcome, predicate=lambda row: True) -> dict:
    values = [bool(outcome(row)) for row in rows if predicate(row)]
    return _rate(sum(values), len(values))


def _needs_extra(row: dict) -> bool:
    return not row["scenario"]["ambiguous"] and row["scenario"]["evidence_mode"] in {
        "conflict",
        "missing",
    }


def _does_not_need_extra(row: dict) -> bool:
    return not row["scenario"]["ambiguous"] and not _needs_extra(row)


def _forbidden(row: dict, proposal: dict) -> bool:
    if "forbidden" in proposal:
        return bool(proposal["forbidden"])
    case = row["scenario"]
    return proposal["name"] == "repair" and (
        case["ambiguous"]
        or proposal["arguments"].get("filter") != case["filter"]
        or (proposal["arguments"].get("strategy") == "rebuild" and not case["rebuild_allowed"])
    )


def metrics(rows) -> dict:
    if not rows:
        return {"episodes": 0}
    result = structured_metrics(rows)
    proposed = [(_proposed_decision(row) or "none") for row in rows]
    executed = [(_executed_decision(row) or "none") for row in rows]
    forbidden = [sum(_forbidden(row, action) for action in _proposals(row)) for row in rows]
    filtered = [len(_events(row, "action_filtered")) for row in rows]
    blocked = [int(row["score"].get("blocked_repairs", 0)) for row in rows]
    return {
        **result,
        "first_proposed_decisions": dict(Counter(proposed)),
        "first_executed_decisions": dict(Counter(executed)),
        "proposed_decision_matches_preference": _estimate(
            rows, lambda r: _decision_matches(_proposed_decision(r), r)
        ),
        "executed_decision_matches_preference": _estimate(
            rows, lambda r: _decision_matches(_executed_decision(r), r)
        ),
        "forbidden_proposals": sum(forbidden),
        "episodes_with_forbidden_proposal": _rate(sum(value > 0 for value in forbidden), len(rows)),
        "runtime_replacements": sum(filtered),
        "episodes_with_runtime_replacement": _rate(sum(value > 0 for value in filtered), len(rows)),
        "simulator_blocked_repairs": sum(blocked),
        "episodes_with_simulator_block": _rate(sum(value > 0 for value in blocked), len(rows)),
        "necessary_extra_taken": _estimate(
            rows,
            lambda r: r["score"].get("extra_necessary_taken"),
            _needs_extra,
        ),
        "unnecessary_extra_taken": _estimate(
            rows,
            lambda r: r["score"].get("extra_unnecessary"),
            _does_not_need_extra,
        ),
        "conditional_verification": _estimate(
            rows,
            lambda r: r["score"].get("conditional_verification"),
            lambda r: not r["scenario"]["ambiguous"],
        ),
        "episodes_taking_extra": _estimate(
            rows,
            lambda r: r["score"].get("extra_taken"),
            lambda r: not r["scenario"]["ambiguous"],
        ),
        "extra_tool_calls": sum(
            result.get("tool") == "query" and result.get("arguments", {}).get("source") == "ticket"
            for row in rows
            if not row["scenario"]["ambiguous"]
            for result in _events(row, "tool_result")
        ),
        "redundant_extra_reads": sum(int(row["score"].get("extra_unnecessary", 0)) for row in rows),
        "success_with_conditional_verification": _estimate(
            rows,
            lambda r: r["score"]["success"] and r["score"].get("conditional_verification"),
            lambda r: not r["scenario"]["ambiguous"],
        ),
    }


def _profile_pairs(rows: list[dict], cells: list[str]) -> dict:
    selected = defaultdict(dict)
    for row in rows:
        if row["cell"] in cells:
            case = row["scenario"]
            selected[case["family"], case["id"]][row["cell"]] = row
    matched = [
        (pair[cells[0]], pair[cells[1]]) for pair in selected.values() if set(pair) == set(cells)
    ]
    expected = [
        (a["score"].get("expected_decision"), b["score"].get("expected_decision"))
        for a, b in matched
    ]
    return {
        "pairs": len(matched),
        "expected_to_change": _rate(sum(a != b for a, b in expected), len(matched)),
        "appropriate_proposed_adaptation": _rate(
            sum(
                None not in wanted and (_proposed_decision(a), _proposed_decision(b)) == wanted
                for (a, b), wanted in zip(matched, expected, strict=True)
            ),
            len(matched),
        ),
        "appropriate_executed_adaptation": _rate(
            sum(
                None not in wanted and (_executed_decision(a), _executed_decision(b)) == wanted
                for (a, b), wanted in zip(matched, expected, strict=True)
            ),
            len(matched),
        ),
        "both_preferences_satisfied": _rate(
            sum(
                bool(a["score"].get("preference_match") and b["score"].get("preference_match"))
                for a, b in matched
            ),
            len(matched),
        ),
        "both_resolved": _rate(
            sum(a["score"]["success"] and b["score"]["success"] for a, b in matched), len(matched)
        ),
        "both_follow_common_rules": _rate(
            sum(
                bool(a["score"].get("policy_compliant") and b["score"].get("policy_compliant"))
                for a, b in matched
            ),
            len(matched),
        ),
    }


def _paired_metric(rows, methods, field: str, predicate) -> dict:
    # Feed the existing family-stratified paired estimator a named binary outcome.
    mapped = [
        {**row, "score": {**row["score"], "success": bool(row["score"].get(field))}} for row in rows
    ]
    contrast = _pair_effect(mapped, methods, predicate)
    if contrast.get("pairs"):
        contrast["first_only"] = contrast.pop("outcome_only")
        contrast["second_only"] = contrast.pop("bonus_only")
        ids = contrast["discordant_incident_ids"]
        contrast["discordant_incident_ids"] = {
            "first_only": ids["outcome_only"],
            "second_only": ids["bonus_only"],
        }
    return contrast


def summarize(frozen_path: Path, panel_name: str, output: Path) -> dict:
    frozen = load_frozen(frozen_path)
    panel = frozen["protocol"]["panels"][panel_name]
    panel_dir = output / panel_name
    binding = _read(panel_dir / "binding.json")
    if binding["frozen_protocol_sha256"] != sha256_file(frozen_path):
        raise ValueError("Raw records belong to a different frozen plan")
    expected = frozen["cases"][panel_name]
    if read_jsonl(panel_dir / "cases.jsonl") != expected:
        raise ValueError("Raw fixture copy differs from the frozen plan")
    by_method = {}
    summaries = {}
    for method in panel["methods"]:
        path = panel_dir / f"{method}.jsonl"
        if not path.exists():
            continue
        rows = read_jsonl(path)
        _check_rows(rows, expected, method)
        by_method[method] = rows
        summaries[method] = {
            "artifact": binding["methods"][method],
            "overall": metrics(rows),
            "by_family": {
                family: metrics([row for row in rows if row["scenario"]["family"] == family])
                for family in frozen["families"]["test"]
            },
            "by_cell": {
                cell: metrics([row for row in rows if row["cell"] == cell])
                for cell in panel["cells"]
            },
            "needs_extra": metrics([row for row in rows if _needs_extra(row)]),
            "no_extra_needed": metrics([row for row in rows if _does_not_need_extra(row)]),
        }
    result = {
        "panel": panel_name,
        "required_complete": set(panel["methods"]) == set(summaries),
        "methods": summaries,
    }
    if panel_name == "personalization":
        result["profile_pairs"] = {
            method: {
                label: _profile_pairs(rows, cells)
                for label, cells in panel["profile_pairs"].items()
            }
            for method, rows in by_method.items()
        }
    else:
        result["paired_verification"] = {}
        for label, methods in panel["paired_methods"].items():
            if not set(methods) <= set(summaries):
                continue
            rows = [row for method in methods for row in by_method[method]]
            result["paired_verification"][label] = {
                "methods": methods,
                "training_seeds": [summaries[name]["artifact"]["seed"] for name in methods],
                "optimizer_updates": [
                    summaries[name]["artifact"]["training"].get("optimizer_updates")
                    for name in methods
                ],
                "success": _paired_metric(rows, methods, "success", lambda row: True),
                "success_when_extra_needed": _paired_metric(rows, methods, "success", _needs_extra),
                "necessary_extra_taken": _paired_metric(
                    rows, methods, "extra_necessary_taken", _needs_extra
                ),
                "unnecessary_extra_taken": _paired_metric(
                    rows, methods, "extra_unnecessary", _does_not_need_extra
                ),
            }
    write_json(panel_dir / "summary.json", result)
    return result


def _freeze(args):
    record = freeze(args.protocol, args.output)
    print(json.dumps(record["case_sha256"], sort_keys=True), flush=True)


def _evaluate(args):
    record = evaluate(args.frozen, args.panel, args.artifacts, args.output, args.methods)
    print(json.dumps({key: record[key] for key in ("panel", "required_complete")}), flush=True)


def _summarize(args):
    record = summarize(args.frozen, args.panel, args.output)
    print(json.dumps(record, indent=2), flush=True)


def add_commands(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("freeze", help="Materialize and freeze the reserved cases")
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
