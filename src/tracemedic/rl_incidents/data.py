"""Generate and fingerprint synthetic development data and SFT demonstrations."""

import argparse
import hashlib
import json
import random
from collections import Counter
from collections.abc import Iterable
from dataclasses import asdict
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from tracemedic.rl_incidents.environment import oracle_actions
from tracemedic.rl_incidents.scenarios import generate


def sha256_file(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def write_lines(path: Path, lines: Iterable[str]) -> None:
    """Use UTF-8 bytes and atomic replacement for deterministic manifests and reports."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(
        dir=path.parent, encoding="utf-8", newline="\n", mode="w", delete=False
    ) as temporary:
        temporary_path = Path(temporary.name)
        try:
            for line in lines:
                temporary.write(line + "\n")
            temporary.close()
            temporary_path.replace(path)
        finally:
            temporary.close()
            temporary_path.unlink(missing_ok=True)


def write_json(path: Path, data: Any) -> None:
    write_lines(path, [json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True)])


def write_jsonl(path: Path, rows: Iterable[dict]) -> None:
    write_lines(path, (json.dumps(row, ensure_ascii=False, sort_keys=True) for row in rows))


def read_jsonl(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as source:
        return [json.loads(line) for line in source if line.strip()]


def generate_development_data(
    output: Path,
    *,
    train_per_family: int,
    dev_per_family: int,
    seed: int,
    verify_source_fraction: float,
) -> dict:
    if min(train_per_family, dev_per_family) < 1:
        raise ValueError("Training and development need at least one incident per family")
    if not 0 <= verify_source_fraction <= 1:
        raise ValueError("The source verification fraction must be in [0, 1]")

    train = generate("train", train_per_family, seed)
    dev = generate("dev", dev_per_family, seed + 1)
    if {case.id for case in train} & {case.id for case in dev}:
        raise ValueError("Training and development incident IDs overlap")
    random_verification = random.Random(seed)
    demos = []
    for case in train:
        verify_sources = (
            case.contradiction and random_verification.random() < verify_source_fraction
        )
        demos.append(
            {
                "incident_id": case.id,
                "family": case.family,
                "verify_sources": verify_sources,
                "actions": [
                    action.model_dump(exclude_none=True)
                    for action in oracle_actions(case, verify_sources=verify_sources)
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
        "verify_source_fraction": verify_source_fraction,
        "contradictory_train_incidents": sum(case.contradiction for case in train),
        "demonstrations_with_requested_source_verification": sum(
            demo["verify_sources"] for demo in demos
        ),
        "train_by_family": dict(Counter(case.family for case in train)),
        "dev_by_family": dict(Counter(case.family for case in dev)),
        "demonstrated_actions": sum(len(demo["actions"]) for demo in demos),
        "files": {
            name: {"rows": len(rows), "sha256": sha256_file(output / name)}
            for name, rows in files.items()
        },
    }
    write_json(output / "manifest.json", manifest)
    return manifest


def _generate(args: argparse.Namespace) -> None:
    manifest = generate_development_data(
        args.output,
        train_per_family=args.train_per_family,
        dev_per_family=args.dev_per_family,
        seed=args.seed,
        verify_source_fraction=args.verify_source_fraction,
    )
    print(json.dumps(manifest, ensure_ascii=False, sort_keys=True), flush=True)


def add_commands(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("generate", help="Generate development/SFT data")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--train-per-family", type=int, default=64)
    parser.add_argument("--dev-per-family", type=int, default=8)
    parser.add_argument("--seed", type=int, default=17)
    parser.add_argument("--verify-source-fraction", type=float, default=0.5)
    parser.set_defaults(func=_generate)
