"""TraceMedic CLI entry points for the local synthetic experiment."""

import hashlib
import json
import pickle
from argparse import ArgumentParser, Namespace
from collections import Counter
from importlib.metadata import version
from pathlib import Path
from platform import python_version

DEFAULT_RUN_DIR = Path(".runtime/access-anomaly")


def add_arguments(parser: ArgumentParser) -> None:
    parser.add_argument("--run-dir", type=Path, default=DEFAULT_RUN_DIR)
    commands = parser.add_subparsers(dest="access_command", required=True)
    generate = commands.add_parser("generate", help="Write fictional events and evaluation truth")
    generate.add_argument("--seed", type=int, default=2026)
    commands.add_parser("train", help="Fit on train organizations, freeze policy on validation")
    commands.add_parser("benchmark", help="Score held-out organizations, audit and export evidence")
    commands.add_parser("demo", help="Show three checked decisions from the completed benchmark")


def write_json(path: Path, value) -> None:
    path.write_text(
        json.dumps(value, indent=2, allow_nan=False) + "\n", encoding="utf-8", newline="\n"
    )


def _read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _file_hash(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _train(dataset, run_dir: Path, data_hash: str) -> dict:
    from .benchmark import TRAIN_SEED, assemble_cases, freeze_protocol
    from .models import fit_models

    train = assemble_cases(dataset, "train")
    eligible = [case for case in train if case.rule.status != "abstain"]
    model = fit_models(
        eligible, [dataset.labels[case.event_id] for case in eligible], seed=TRAIN_SEED
    )
    validation = assemble_cases(dataset, "validation")
    protocol = freeze_protocol(validation, dataset.labels, model.score(validation))
    train_identities = {case.identity_id for case in train}
    profiles = {
        profile for identity, profile in dataset.profiles.items() if identity in train_identities
    }
    with (run_dir / "model.pkl").open("wb") as file:
        pickle.dump(model, file)
    protocol.update(
        {
            "data_sha256": data_hash,
            "model_sha256": _file_hash(run_dir / "model.pkl"),
            "cluster_count": len(profiles),
            "cluster_count_source": "number of distinct simulator profiles in training organizations",
            "train_cases": len(train),
            "train_fitted_cases": len(eligible),
            "validation_cases": len(validation),
            "runtime": {
                name: version(name)
                for name in ("numpy", "scikit-learn", "scipy", "joblib", "threadpoolctl")
            }
            | {"python": python_version()},
        }
    )
    write_json(run_dir / "protocol.json", protocol)
    return protocol


def _panel(dataset) -> dict:
    panel = {}
    for split in ("train", "validation", "test"):
        orgs = [org for org in dataset.organizations if dataset.splits[org.id] == split]
        labels = Counter(
            dataset.labels[event.id]
            for org in orgs
            for event in org.events
            if event.id in dataset.labels
        )
        panel[split] = {
            "organization_count": len(orgs),
            "events_including_history": sum(len(org.events) for org in orgs),
            "scored_labels": dict(sorted(labels.items())),
            "organizations": {org.id: dataset.manifest[org.id] for org in orgs},
        }
    return panel


def _benchmark(dataset, run_dir: Path, data_hash: str) -> dict:
    from .benchmark import evaluate
    from .review import build_review

    protocol_path = run_dir / "protocol.json"
    model_path = run_dir / "model.pkl"
    protocol = _read_json(protocol_path)
    if protocol["data_sha256"] != data_hash or protocol["model_sha256"] != _file_hash(model_path):
        raise ValueError("The benchmark data or model differs from the frozen run. Train again.")
    # This file is written by _train in the same local experiment directory.
    with model_path.open("rb") as file:
        model = pickle.load(file)
    results, cases, scores, queues = evaluate(dataset, model, protocol)
    evidence, audit, demo = build_review(dataset, model, cases, scores, queues)
    write_json(run_dir / "alerts.json", evidence)
    write_json(run_dir / "review-samples.json", audit)
    write_json(
        run_dir / "demo.json",
        {"data_sha256": data_hash, "protocol_sha256": _file_hash(protocol_path), "decisions": demo},
    )
    results["protocol_sha256"] = _file_hash(protocol_path)
    results["data_sha256"] = data_hash
    results["panel"] = _panel(dataset)
    results["evidence_audit"] = {"verified_alerts": len(evidence), "sampled_alerts": len(audit)}
    write_json(run_dir / "results.json", results)
    return {
        "results": str(run_dir / "results.json"),
        "detection": {
            family: {
                method: {key: value for key, value in metrics.items() if key != "by_organization"}
                for method, metrics in methods.items()
            }
            for family, methods in results["detection"].items()
        },
        "shared_abstention": results["shared_abstention"],
        "evidence_audit": results["evidence_audit"],
    }


def execute_access(args: Namespace) -> int:
    command = args.access_command
    run_dir = args.run_dir.resolve()
    data_path = run_dir / "dataset.json"
    try:
        if command == "demo":
            demo_path = run_dir / "demo.json"
            demo = _read_json(demo_path)
            if demo["data_sha256"] != _file_hash(data_path) or demo[
                "protocol_sha256"
            ] != _file_hash(run_dir / "protocol.json"):
                raise ValueError("The demo belongs to a different run. Re-run the benchmark.")
            output = demo
        else:
            from .data import generate, load_dataset, save_dataset

            if command == "generate":
                run_dir.mkdir(parents=True, exist_ok=True)
                dataset = generate(args.seed)
                save_dataset(dataset, data_path)
                output = {
                    "dataset": str(data_path),
                    "seed": dataset.seed,
                    "organizations": dict(Counter(dataset.splits.values())),
                    "scored_events": len(dataset.labels),
                    "sha256": _file_hash(data_path),
                }
            else:
                data_hash = _file_hash(data_path)
                dataset = load_dataset(data_path)
                if command == "train":
                    protocol = _train(dataset, run_dir, data_hash)
                    output = {
                        "protocol": str(run_dir / "protocol.json"),
                        "model": str(run_dir / "model.pkl"),
                        "cases_fitted": protocol["train_fitted_cases"],
                        "validation_cases": protocol["validation_cases"],
                        "frozen_review_rate": protocol["review_rate"],
                    }
                else:
                    output = _benchmark(dataset, run_dir, data_hash)
    except (OSError, ValueError, ImportError) as exc:
        from sys import stderr

        print(f"Access anomaly experiment: {exc}", file=stderr)
        return 2
    print(json.dumps(output, indent=2, allow_nan=False))
    return 0
