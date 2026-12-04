"""Replay a released SFT and the RL descendant on the original frozen cases."""

import argparse
import json
import subprocess
import sys
from pathlib import Path

from tracemedic.constrained_incidents.evaluation import (
    _binding,
    _paired_metric,
    _profile_pairs,
    _run_method,
    _schedule,
    _verified_adapter,
    load_frozen,
    metrics,
)
from tracemedic.rl_incidents.data import read_jsonl, sha256_file, write_json, write_jsonl

SFT_SHA = "c233a390ec517c7b53a9af6c8599c819aa5ffabc11bfcd593ad0e9a257c0dcf9"
RL_SHA = "12ca45d1a922416f46de75816ecd9f3e62faaa4f842409ad31d18e8fb34d6aa0"


def replay(frozen_path, artifacts, output):
    frozen = load_frozen(frozen_path)
    protocol = frozen["protocol"]
    config = frozen["training_config_sha256"]
    sft, sft_sha = _verified_adapter(artifacts / "sft")
    rl, rl_sha = _verified_adapter(artifacts / "constrained")
    if (
        sft_sha != SFT_SHA
        or rl_sha != RL_SHA
        or sft["stage"] != "sft"
        or rl["stage"] != "constrained"
        or sft["config_sha256"] != config["sft"]
        or rl["config_sha256"] != config["rl"]
        or rl["source_adapter_sha256"] != sft_sha
        or rl["data"] != sft["data"]
    ):
        raise ValueError("Adapters differ from the frozen release or share no SFT lineage")
    for item in (sft, rl):
        if any(item["config"][key] != protocol[key] for key in ("model_id", "revision")):
            raise ValueError("Released checkpoint base-model mismatch")
    for panel_name, methods in (
        ("personalization", ("sft", "constrained")),
        ("verification", ("sft",)),
    ):
        panel = protocol["panels"][panel_name]
        directory = output / panel_name
        reserved = frozen["cases"][panel_name]
        bindings = {}
        for method in methods:
            adapter = artifacts / method
            item, digest = (sft, sft_sha) if method == "sft" else (rl, rl_sha)
            bindings[method] = {
                "adapter_sha256": digest,
                "adapter_config_sha256": sha256_file(adapter / "adapter_config.json"),
                "manifest_sha256": sha256_file(adapter / "checkpoint.json"),
                "optimizer_updates": item["training"]["optimizer_updates"],
            }
        _binding(directory, frozen_path, bindings)
        write_jsonl(directory / "cases.jsonl", reserved)
        for method in methods:
            # Windows may retain model mappings until the worker terminates.
            subprocess.run(
                [
                    sys.executable,
                    "-m",
                    __spec__.name,
                    "--frozen",
                    str(frozen_path),
                    "--artifacts",
                    str(artifacts),
                    "--output",
                    str(output),
                    "--worker",
                    panel_name,
                    method,
                ],
                check=True,
            )
            if _verified_adapter(artifacts / method)[1] != bindings[method]["adapter_sha256"]:
                raise ValueError(f"{method} changed during replay")
        by_method = {method: read_jsonl(directory / f"{method}.jsonl") for method in methods}
        report = {
            "frozen_sha256": sha256_file(frozen_path),
            "adapters": bindings,
            "methods": {
                name: {
                    "overall": metrics(rows),
                    **(
                        {
                            "profile_pairs": {
                                label: _profile_pairs(rows, cells)
                                for label, cells in panel["profile_pairs"].items()
                            }
                        }
                        if "profile_pairs" in panel
                        else {}
                    ),
                }
                for name, rows in by_method.items()
            },
        }
        if len(methods) == 2:
            report["paired_success"] = _paired_metric(
                [row for rows in by_method.values() for row in rows],
                methods,
                "success",
                lambda row: True,
            )
        write_json(directory / "summary.json", report)
        print(
            json.dumps(
                {method: report["methods"][method]["overall"]["success"] for method in methods}
            ),
            flush=True,
        )


def _worker(args):
    panel_name, method = args.worker
    frozen = load_frozen(args.frozen)
    protocol = frozen["protocol"]
    execution = {**protocol, "methods": {**protocol["methods"], "sft": {"runner": "model"}}}
    if (panel_name, method) not in {
        ("personalization", "sft"),
        ("personalization", "constrained"),
        ("verification", "sft"),
    }:
        raise ValueError("Unknown frozen replay worker")
    _run_method(
        method,
        args.artifacts / method,
        protocol["panels"][panel_name],
        execution,
        _schedule(frozen, panel_name),
        frozen["cases"][panel_name],
        args.output / panel_name,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--frozen", required=True, type=Path)
    parser.add_argument("--artifacts", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--worker", nargs=2, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        _worker(args)
    else:
        replay(args.frozen, args.artifacts, args.output)


if __name__ == "__main__":
    main()
