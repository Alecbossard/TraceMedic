"""Fingerprint reproducible development data and demonstration traces."""

import argparse
import json
import random
from collections import Counter
from dataclasses import asdict
from pathlib import Path

from tracemedic.rl_incidents.data import read_jsonl, sha256_file, write_json, write_jsonl
from tracemedic.structured_incidents.environment import oracle_actions
from tracemedic.structured_incidents.scenarios import SPLIT_FAMILIES, generate


def _draw(split: str, count: int, seed: int):
    fixtures = generate(split, count, seed, depth=2, profile_style="mixed")
    extended = generate(split, count, seed, depth=3, profile_style="mixed")
    # Both depths occur within each family, with different stress/profile assignments.
    return [
        extended[index] if (index % count + (index % count) // 6 + index // count) % 2 else case
        for index, case in enumerate(fixtures)
    ]


def generate_data(
    output: Path,
    *,
    train_per_family: int,
    dev_per_family: int,
    seed: int,
    verify_source_fraction: float,
) -> dict:
    if min(train_per_family, dev_per_family) < 1:
        raise ValueError("Both development splits need at least one incident per family")
    if not 0 <= verify_source_fraction <= 1:
        raise ValueError("Verification fraction must be in [0, 1]")
    train = _draw("train", train_per_family, seed)
    dev = _draw("dev", dev_per_family, seed + 1)
    if {case.id for case in train} & {case.id for case in dev}:
        raise ValueError("Training and development incident IDs overlap")
    test_families = set(SPLIT_FAMILIES["test"])
    if any(case.family in test_families for case in [*train, *dev]):
        raise ValueError("Reserved families must stay outside development data")
    rng = random.Random(seed)
    demos = []
    for case in train:
        verify = (case.contradiction or case.incomplete) and rng.random() < verify_source_fraction
        demos.append(
            {
                "incident_id": case.id,
                "family": case.family,
                "verify_sources": verify,
                "actions": [
                    action.model_dump(exclude_none=True)
                    for action in oracle_actions(case, verify_sources=verify)
                ],
            }
        )
    files = {
        "train.jsonl": [asdict(case) for case in train],
        "dev.jsonl": [asdict(case) for case in dev],
        "demonstrations.jsonl": demos,
    }
    for name, rows in files.items():
        write_jsonl(output / name, rows)
    manifest = {
        "seed": seed,
        "dev_seed": seed + 1,
        "train_per_family": train_per_family,
        "dev_per_family": dev_per_family,
        "train_by_family": dict(Counter(case.family for case in train)),
        "train_by_depth": dict(Counter(str(case.depth) for case in train)),
        "train_by_profile": dict(Counter(case.profile for case in train)),
        "dev_by_family": dict(Counter(case.family for case in dev)),
        "dev_by_depth": dict(Counter(str(case.depth) for case in dev)),
        "verify_source_fraction": verify_source_fraction,
        "demonstrations_requesting_verification": sum(demo["verify_sources"] for demo in demos),
        "demonstrated_actions": sum(len(demo["actions"]) for demo in demos),
        "files": {
            name: {"rows": len(rows), "sha256": sha256_file(output / name)}
            for name, rows in files.items()
        },
    }
    write_json(output / "manifest.json", manifest)
    return manifest


def load_data(directory: Path, name: str) -> list[dict]:
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    path = directory / name
    expected = manifest["files"][name]
    if sha256_file(path) != expected["sha256"]:
        raise ValueError(f"{name} differs from its manifest")
    rows = read_jsonl(path)
    if len(rows) != expected["rows"]:
        raise ValueError(f"Unexpected row count in {name}")
    return rows


def _generate(args: argparse.Namespace) -> None:
    result = generate_data(
        args.output,
        train_per_family=args.train_per_family,
        dev_per_family=args.dev_per_family,
        seed=args.seed,
        verify_source_fraction=args.verify_source_fraction,
    )
    print(json.dumps(result, sort_keys=True), flush=True)


def add_commands(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("generate", help="Generate training cases and demonstrations")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=811)
    parser.add_argument("--train-per-family", type=int, default=24)
    parser.add_argument("--dev-per-family", type=int, default=6)
    parser.add_argument("--verify-source-fraction", type=float, default=0.5)
    parser.set_defaults(func=_generate)
