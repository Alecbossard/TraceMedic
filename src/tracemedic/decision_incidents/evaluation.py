"""Freeze and replay held-out operator and explicit evidence decisions."""

import argparse
import gc
import json
import subprocess
import sys
import time
from collections import Counter
from dataclasses import asdict
from pathlib import Path

from tracemedic.constrained_incidents.evaluation import (
    _case_digest,
    _check_profile_pairs,
    _check_rows,
    _does_not_need_extra,
    _needs_extra,
    _paired_metric,
    _profile_pairs,
    _read,
    _rule_record,
    _schedule,
    _verified_adapter,
    metrics,
)
from tracemedic.constrained_incidents.scenarios import SPLIT_FAMILIES, generate
from tracemedic.decision_incidents.preferences import generate_pairs
from tracemedic.rl_incidents.data import read_jsonl, sha256_file, write_json, write_jsonl
from tracemedic.structured_incidents.evaluation import _binding, _failed_batch, _run_batch

MODULE = Path(__file__).resolve().parent
SOURCES = (
    "evaluation.py",
    "evidence.py",
    "policy.py",
    "preferences.py",
    "preference_training.py",
    "../constrained_incidents/environment.py",
    "../constrained_incidents/evaluation.py",
    "../constrained_incidents/policy.py",
    "../constrained_incidents/scenarios.py",
    "../structured_incidents/environment.py",
    "../structured_incidents/evaluation.py",
    "../structured_incidents/policy.py",
    "../structured_incidents/scenarios.py",
    "../rl_incidents/data.py",
    "../rl_incidents/policy.py",
)
PANELS = ("personalization", "verification")


def source_hashes() -> dict:
    return {name: sha256_file(MODULE / name) for name in SOURCES}


def _materialize(panel_name, panel):
    rows = []
    for cell, options in panel["cells"].items():
        if panel_name == "personalization":
            pairs = generate_pairs(
                "test",
                approval=options["approval"],
                count_per_family=panel["count_per_family"],
                seed=panel["seed"],
            )
            cases = [getattr(pair, options["profile"]) for pair in pairs]
        else:
            cases = generate("test", panel["count_per_family"], panel["seed"], **options)
        if {case.family for case in cases} != set(SPLIT_FAMILIES["test"]):
            raise ValueError(f"{cell} is missing a held-out family")
        rows.extend(
            {"cell": cell, "scenario": asdict(case), "sessions": panel["sessions"]}
            for case in cases
        )
    _check_profile_pairs(rows, panel.get("profile_pairs", {}))
    if panel_name == "verification" and not (
        any(_needs_extra(row) for row in rows) and any(_does_not_need_extra(row) for row in rows)
    ):
        raise ValueError("Verification panel requires both evidence strata")
    return rows


def freeze(path: Path, output: Path) -> dict:
    protocol = _read(path)
    if protocol["schema_version"] != 1 or set(protocol["panels"]) != set(PANELS):
        raise ValueError("Expected the two held-out decision panels")
    if protocol["temperature"] != 0:
        raise ValueError("Frozen evaluation uses greedy decoding")
    families = {name: list(values) for name, values in SPLIT_FAMILIES.items()}
    if not set(families["test"]).isdisjoint(families["train"] + families["dev"]):
        raise ValueError("Reserved families overlap fitting families")
    prior = protocol["previous_frozen"]
    prior_path = path.parent / prior["path"]
    if sha256_file(prior_path) != prior["sha256"]:
        raise ValueError("The original e6a4450 protocol changed")
    old_ids = {
        row["scenario"]["id"] for rows in _read(prior_path)["cases"].values() for row in rows
    }
    source = source_hashes()
    config = {
        label: sha256_file(path.parent / filename)
        for label, filename in protocol["training_configs"].items()
    }
    cases = {}
    for panel_name, panel in protocol["panels"].items():
        methods = panel["methods"]
        if (
            not methods
            or len(methods) != len(set(methods))
            or not set(methods) <= set(protocol["methods"])
        ):
            raise ValueError(f"{panel_name} references duplicate or unknown methods")
        if min(panel["sessions"], panel["count_per_family"], panel["max_turns"]) < 1:
            raise ValueError(f"{panel_name} has a nonpositive case or inference budget")
        cases[panel_name] = _materialize(panel_name, panel)
    new_ids = [{row["scenario"]["id"] for row in rows} for rows in cases.values()]
    if not new_ids[0].isdisjoint(new_ids[1]) or any(not ids.isdisjoint(old_ids) for ids in new_ids):
        raise ValueError("The new test IDs must be disjoint across panels and prior evaluation")
    result = {
        "protocol": protocol,
        "protocol_sha256": sha256_file(path),
        "source_sha256": source,
        "families": families,
        "training_config_sha256": config,
        "cases": cases,
        "case_sha256": {panel: _case_digest(rows) for panel, rows in cases.items()},
    }
    if output.exists():
        if _read(output) != result:
            raise FileExistsError(f"A different frozen experiment already exists at {output}")
        return result
    write_json(output, result)
    return result


def load_frozen(path: Path) -> dict:
    frozen = _read(path)
    if frozen["source_sha256"] != source_hashes():
        raise ValueError("Current code differs from the frozen source hashes")
    if set(frozen["cases"]) != set(PANELS):
        raise ValueError("Missing frozen test panel")
    for panel, rows in frozen["cases"].items():
        unique = {(row["cell"], row["scenario"]["id"]) for row in rows}
        if (
            not rows
            or len(unique) != len(rows)
            or _case_digest(rows) != frozen["case_sha256"][panel]
        ):
            raise ValueError(f"{panel} has changed, duplicate, or empty fixtures")
    return frozen


def checkpoint(artifacts: Path, method: str, frozen: dict) -> tuple[Path | None, dict]:
    protocol = frozen["protocol"]
    spec = protocol["methods"][method]
    runner = spec["runner"]
    if "artifact" not in spec:
        return None, {"runner": runner}
    adapter = artifacts / spec["artifact"]
    record, digest = _verified_adapter(adapter)
    config = record["config"]
    for key in ("model_id", "revision"):
        if config[key] != protocol[key]:
            raise ValueError(f"{method} was fitted with a different {key}")
    if record["stage"] != spec["stage"] or config["seed"] != spec["seed"]:
        raise ValueError(f"{method} has a different stage or training seed")
    if "fixed_sha256" in spec:
        if digest != spec["fixed_sha256"]:
            raise ValueError(f"{method} is not the released e6a4450 checkpoint")
    else:
        if record["source_adapter_sha256"] != protocol["methods"]["sft"]["fixed_sha256"]:
            raise ValueError(f"{method} was not fitted from the released e6a4450 SFT")
        if (
            "config" in spec
            and record["config_sha256"] != frozen["training_config_sha256"][spec["config"]]
        ):
            raise ValueError(f"{method} differs from the frozen training configuration")
        if record["experiment"] != "decision-incidents":
            raise ValueError(f"{method} does not belong to the decision experiment")
        if runner == "gate" and (
            any(config[key] != value for key, value in spec["training_budget"].items())
            or sha256_file(adapter / "config.json") != record["config_sha256"]
            or _read(adapter / "config.json") != config
        ):
            raise ValueError(f"{method} differs from the frozen gate training budget")
    return adapter, {
        "runner": runner,
        "adapter_sha256": digest,
        "adapter_config_sha256": sha256_file(adapter / "adapter_config.json"),
        "checkpoint_manifest_sha256": sha256_file(adapter / "checkpoint.json"),
        "parent_adapter_sha256": record.get("source_adapter_sha256"),
        "config_sha256": record.get("config_sha256"),
        "stage": record["stage"],
        "seed": config["seed"],
        "training": record["training"],
        "hardware": record.get("hardware"),
    }


def _load_runner(runner, adapter, protocol):
    if runner == "rule" or runner == "forced-ticket":
        return None
    if runner == "gate":
        from tracemedic.decision_incidents.evidence import load_gate

        return load_gate(adapter=adapter, max_context=protocol["max_context"])
    if runner == "preference":
        from tracemedic.decision_incidents.policy import load_preference_policy as loader
    else:
        from tracemedic.constrained_incidents.policy import load_policy as loader
    return loader(
        model_id=protocol["model_id"],
        revision=protocol["revision"],
        adapter=adapter,
        max_context=protocol["max_context"],
    )


def _batch(runner, policy, cases, panel, protocol):
    if runner in {"preference", "model"}:
        return _run_batch(policy, cases, panel, protocol)
    started = time.perf_counter()
    if runner == "rule":
        rows = [_rule_record(case, panel["max_turns"]) for case in cases]
        return rows, time.perf_counter() - started, None

    from tracemedic.decision_incidents.evidence import run_gate_cases

    if runner == "forced-ticket":
        rows = run_gate_cases(None, cases, max_turns=panel["max_turns"], force_seek=True)
        return rows, time.perf_counter() - started, None

    import torch

    device = policy.device
    cuda = device.type == "cuda"
    if cuda:
        torch.cuda.synchronize(device)
        torch.cuda.reset_peak_memory_stats(device)
    started = time.perf_counter()
    try:
        rows = run_gate_cases(policy, cases, max_turns=panel["max_turns"])
    except torch.OutOfMemoryError:
        rows = [_failed_batch("out_of_memory", time.perf_counter() - started) for _ in cases]
        if cuda:
            torch.cuda.empty_cache()
    if cuda:
        torch.cuda.synchronize(device)
    memory = (
        {
            "peak_allocated_bytes": torch.cuda.max_memory_allocated(device),
            "peak_reserved_bytes": torch.cuda.max_memory_reserved(device),
        }
        if cuda
        else None
    )
    return rows, time.perf_counter() - started, memory


def _warmup(runner, policy, panel, protocol):
    if policy is None:
        return
    seed = protocol["inference_seed"]
    if runner == "preference":
        cases = [generate_pairs("dev", count_per_family=1, seed=seed)[0].fast]
    else:
        cases = generate("dev", 1, seed, stress="clean")[:1]
    turns = panel["max_turns"] if runner == "gate" else 1
    _batch(runner, policy, cases, {**panel, "max_turns": turns}, protocol)


def _records(method, policy, runner, cases, cell, sessions, batch, panel, protocol):
    traces, seconds, memory = _batch(runner, policy, cases, panel, protocol)
    return [
        {
            "method": method,
            "cell": cell,
            "scenario": asdict(case),
            "batch": batch,
            "sessions": sessions,
            "batch_seconds": seconds,
            "gpu_memory": memory,
            **trace,
        }
        for case, trace in zip(cases, traces, strict=True)
    ]


def _run_method(method, adapter, binding, panel_dir, frozen, panel_name):
    cases = frozen["cases"][panel_name]
    raw = panel_dir / f"{method}.jsonl"
    if raw.exists():
        _check_rows(read_jsonl(raw), cases, method)
        print(f"{method}: existing raw result retained", flush=True)
        return
    protocol = frozen["protocol"]
    panel = protocol["panels"][panel_name]
    runner = binding["runner"]
    policy = _load_runner(runner, adapter, protocol)
    _warmup(runner, policy, panel, protocol)
    all_rows = []
    for cell, sessions, scheduled in _schedule(frozen, panel_name):
        partial = panel_dir / "cells" / method / f"{cell}.jsonl"
        if partial.exists():
            rows = read_jsonl(partial)
            _check_rows(rows, [row for row in cases if row["cell"] == cell], method)
        else:
            rows = [
                record
                for start in range(0, len(scheduled), sessions)
                for record in _records(
                    method,
                    policy,
                    runner,
                    scheduled[start : start + sessions],
                    cell,
                    sessions,
                    start // sessions,
                    panel,
                    protocol,
                )
            ]
            write_jsonl(partial, rows)
        all_rows.extend(rows)
        print(
            f"{method}/{cell}: {sum(row['score']['success'] for row in rows)}/{len(rows)}",
            flush=True,
        )
    write_jsonl(raw, all_rows)
    if policy is not None:
        device = policy.device
        del policy
        gc.collect()
        if device.type == "cuda":
            import torch

            torch.cuda.empty_cache()


def evaluate(frozen_path, panel_name, artifacts, output, methods=()):
    frozen = load_frozen(frozen_path)
    panel = frozen["protocol"]["panels"][panel_name]
    requested = tuple(methods) or tuple(panel["methods"])
    if len(set(requested)) != len(requested) or not set(requested) <= set(panel["methods"]):
        raise ValueError("Requested methods must be unique and part of the frozen panel")
    checked = {method: checkpoint(artifacts, method, frozen) for method in requested}
    target = output / panel_name
    _binding(target, frozen_path, {name: binding for name, (_, binding) in checked.items()})
    write_jsonl(target / "cases.jsonl", frozen["cases"][panel_name])
    for method, (adapter, binding) in checked.items():
        _run_method(method, adapter, binding, target, frozen, panel_name)
        if checkpoint(artifacts, method, frozen)[1] != binding:
            raise ValueError(f"{method} changed during evaluation")
    return summarize(frozen_path, panel_name, output)


def _metrics(rows):
    result = metrics(rows)
    decisions = Counter(
        row["score"]["evidence_decision"] for row in rows if row["score"].get("evidence_decision")
    )
    if decisions:
        result["evidence_gate"] = {
            "decisions": dict(decisions),
            "correct": sum(bool(row["score"].get("evidence_decision_correct")) for row in rows),
            "episodes": len(rows),
        }
    return result


def _method_summary(binding, rows, panel, families):
    return {
        "artifact": binding,
        "overall": _metrics(rows),
        "by_family": {
            family: _metrics([r for r in rows if r["scenario"]["family"] == family])
            for family in families
        },
        "by_cell": {
            cell: _metrics([r for r in rows if r["cell"] == cell]) for cell in panel["cells"]
        },
        "needs_extra": _metrics([r for r in rows if _needs_extra(r)]),
        "no_extra_needed": _metrics([r for r in rows if _does_not_need_extra(r)]),
    }


def _verification_contrasts(panel, rows):
    contrasts = {}
    for name, methods in panel["paired_methods"].items():
        if not set(methods) <= set(rows):
            continue
        first, second = methods
        merged = [*rows[first], *rows[second]]
        contrasts[name] = {
            "methods": methods,
            "success": _paired_metric(merged, methods, "success", lambda row: True),
            "success_when_extra_needed": _paired_metric(merged, methods, "success", _needs_extra),
            "necessary_extra_taken": _paired_metric(
                merged, methods, "extra_necessary_taken", _needs_extra
            ),
            "unnecessary_extra_taken": _paired_metric(
                merged, methods, "extra_unnecessary", _does_not_need_extra
            ),
            "ticket_reads_avoided": _metrics(rows[first])["extra_tool_calls"]
            - _metrics(rows[second])["extra_tool_calls"],
        }
    return contrasts


def summarize(frozen_path: Path, panel_name: str, output: Path) -> dict:
    frozen = load_frozen(frozen_path)
    panel = frozen["protocol"]["panels"][panel_name]
    panel_dir = output / panel_name
    binding = _read(panel_dir / "binding.json")
    if binding["frozen_protocol_sha256"] != sha256_file(frozen_path):
        raise ValueError("Raw results belong to a different frozen plan")
    expected = frozen["cases"][panel_name]
    if read_jsonl(panel_dir / "cases.jsonl") != expected:
        raise ValueError("Raw fixture copy changed since freeze")
    methods = {}
    all_rows = {}
    for method in panel["methods"]:
        path = panel_dir / f"{method}.jsonl"
        if path.exists():
            rows = read_jsonl(path)
            _check_rows(rows, expected, method)
            all_rows[method] = rows
            methods[method] = _method_summary(
                binding["methods"][method], rows, panel, frozen["families"]["test"]
            )
    result = {
        "panel": panel_name,
        "required_complete": set(panel["methods"]) == set(methods),
        "methods": methods,
    }
    if panel_name == "personalization":
        result["profile_pairs"] = {
            name: {
                label: _profile_pairs(rows, cells)
                for label, cells in panel["profile_pairs"].items()
            }
            for name, rows in all_rows.items()
        }
    else:
        result["paired_verification"] = _verification_contrasts(panel, all_rows)
    write_json(panel_dir / "summary.json", result)
    return result


def replay(frozen_path, panel_name, artifacts, method, ident, cell=None) -> list:
    """Reproduce the original batch and return only the selected demonstration."""
    frozen = load_frozen(frozen_path)
    protocol = frozen["protocol"]
    panel = protocol["panels"][panel_name]
    if method not in panel["methods"]:
        raise ValueError(f"{method} is not part of {panel_name}")
    targets = [
        (
            label,
            sessions,
            scheduled,
            next(i for i, case in enumerate(scheduled) if case.id == ident),
        )
        for label, sessions, scheduled in _schedule(frozen, panel_name)
        if (cell is None or label == cell) and any(case.id == ident for case in scheduled)
    ]
    if not targets:
        raise ValueError(f"{ident} is absent from the requested panel and cell")
    adapter, binding = checkpoint(artifacts, method, frozen)
    runner = binding["runner"]
    policy = _load_runner(runner, adapter, protocol)
    _warmup(runner, policy, panel, protocol)
    records = []
    for label, sessions, scheduled, index in targets:
        start = index // sessions * sessions
        batch = scheduled[start : start + sessions]
        rows = _records(
            method, policy, runner, batch, label, sessions, start // sessions, panel, protocol
        )
        records.append(rows[index - start])
    return records


def _freeze(args):
    record = freeze(args.protocol, args.output)
    print(json.dumps(record["case_sha256"], sort_keys=True), flush=True)


def _evaluate(args):
    panel = load_frozen(args.frozen)["protocol"]["panels"][args.panel]
    methods = tuple(args.methods) or tuple(panel["methods"])
    if len(set(methods)) != len(methods) or not set(methods) <= set(panel["methods"]):
        raise ValueError("Requested methods must be unique and part of the frozen panel")
    if len(methods) == 1:
        record = evaluate(args.frozen, args.panel, args.artifacts, args.output, methods)
    else:
        # Windows releases the model mapping and pagefile reservation when the worker exits.
        for method in methods:
            command = [
                sys.executable,
                "-m",
                "tracemedic.decision_incidents.evaluation",
                "evaluate",
                "--frozen",
                str(args.frozen),
                "--panel",
                args.panel,
                "--artifacts",
                str(args.artifacts),
                "--output",
                str(args.output),
                "--methods",
                method,
            ]
            subprocess.run(command, check=True)
        record = summarize(args.frozen, args.panel, args.output)
    print(json.dumps({key: record[key] for key in ("panel", "required_complete")}), flush=True)


def _summarize(args):
    print(json.dumps(summarize(args.frozen, args.panel, args.output), indent=2), flush=True)


def _replay(args):
    records = replay(args.frozen, args.panel, args.artifacts, args.method, args.case_id, args.cell)
    if args.output:
        write_jsonl(args.output, records)
    for record in records:
        print(json.dumps(record, ensure_ascii=False), flush=True)


def add_commands(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("freeze", help="Materialize and freeze held-out cases")
    parser.add_argument("--protocol", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.set_defaults(func=_freeze)
    for name, command in (("evaluate", _evaluate), ("summarize", _summarize), ("replay", _replay)):
        parser = subparsers.add_parser(name)
        parser.add_argument("--frozen", type=Path, required=True)
        parser.add_argument("--panel", choices=PANELS, required=True)
        parser.add_argument("--output", type=Path, required=name != "replay")
        if name != "summarize":
            parser.add_argument("--artifacts", type=Path, required=True)
        if name == "evaluate":
            parser.add_argument("--methods", nargs="+", default=())
        if name == "replay":
            parser.add_argument("--method", required=True)
            parser.add_argument("--case-id", required=True)
            parser.add_argument("--cell")
        parser.set_defaults(func=command)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_commands(parser.add_subparsers(dest="command", required=True))
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
