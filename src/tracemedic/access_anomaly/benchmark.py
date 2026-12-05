"""Lock review policy on validation and compare methods on held-out organizations."""

import hashlib
import math
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from itertools import combinations

import numpy as np
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.metrics import average_precision_score
from threadpoolctl import threadpool_limits

from .data import DAY, Dataset
from .features import Case, build_cases
from .models import METHODS, cluster_profiles

FAMILIES = ("rule", "behavior")
TRAIN_SEED = 3407
CLUSTER_SEEDS = (13, 37, 83, 101, 193)
BOOTSTRAP_SEED = 7341
BOOTSTRAP_REPLICATES = 2000
REVIEW_RATES = (0.02, 0.04, 0.06, 0.08)
VALIDATION_RECALL_FRACTION = 0.80


def assemble_cases(dataset: Dataset, split: str) -> list[Case]:
    if split not in ("train", "validation", "test"):
        raise ValueError(f"Unknown split {split!r}")
    return [
        case
        for org in dataset.organizations
        if dataset.splits[org.id] == split
        for case in build_cases(
            org, {event.id for event in org.events if event.timestamp >= org.score_from}
        )
    ]


def _tie_break(event_id: str) -> bytes:
    return hashlib.sha256(f"tracemedic-review-v1:{event_id}".encode("ascii")).digest()


def rank_cases(
    cases: Sequence[Case], scores: Mapping[str, np.ndarray], protocol: dict
) -> dict[str, dict[str, list[Case]]]:
    """Rank evidence-eligible events at the close of each organization's review window."""
    queues = {}
    for column, family in enumerate(FAMILIES):
        groups = defaultdict(list)
        for index, case in enumerate(cases):
            eligible = case.rule.status != "abstain"
            if family == "behavior":
                eligible = case.rule.status == "allowed"
            if eligible:
                groups[case.org_id].append((index, _tie_break(case.event_id)))
        rate = protocol["review_rate"][family]
        queues[family] = {}
        for method in METHODS:
            selected = []
            for org_id in sorted(groups):
                group = groups[org_id]
                budget = max(1, math.floor(len(group) * rate))
                order = sorted(
                    group, key=lambda row: (-float(scores[method][row[0], column]), row[1])
                )
                selected.extend(cases[index] for index, _ in order[:budget])
            queues[family][method] = selected
    return queues


def _metrics(true_positives: int, alerts: int, positives: int) -> dict:
    return {
        "true_positives": true_positives,
        "alerts": alerts,
        "positives": positives,
        "precision": true_positives / alerts if alerts else None,
        "recall": true_positives / positives if positives else None,
    }


def freeze_protocol(
    validation_cases: Sequence[Case], labels: Mapping[str, str], scores: Mapping[str, np.ndarray]
) -> dict:
    """Use validation only to choose the smallest rate retaining 80% of best mean recall."""
    selected_rates = {}
    sweep = {family: [] for family in FAMILIES}
    for rate in REVIEW_RATES:
        queues = rank_cases(
            validation_cases, scores, {"review_rate": dict.fromkeys(FAMILIES, rate)}
        )
        for family in FAMILIES:
            positives = sum(labels[case.event_id] == family for case in validation_cases)
            if not positives:
                raise ValueError(f"Validation needs examples of {family}")
            metrics = {
                method: _metrics(
                    sum(labels[case.event_id] == family for case in queue), len(queue), positives
                )
                for method, queue in queues[family].items()
            }
            mean_recall = sum(value["recall"] for value in metrics.values()) / len(metrics)
            sweep[family].append({"rate": rate, "mean_recall": mean_recall, "methods": metrics})
    for family, rows in sweep.items():
        target = VALIDATION_RECALL_FRACTION * max(row["mean_recall"] for row in rows)
        selected_rates[family] = next(row["rate"] for row in rows if row["mean_recall"] >= target)
    return {
        "schema_version": 1,
        "review_rate": selected_rates,
        "budget_rounding": "floor(rate * eligible events), minimum 1 per nonempty organization queue",
        "ranking_scope": "offline top-k per organization and family, from event-time scores",
        "temporal_scope": "train before validation before test; earlier events only in history",
        "tie_break": "SHA-256 of fixed namespace and opaque event ID",
        "validation_selection": "smallest rate retaining 80% of best mean recall across four methods",
        "validation_organizations": sorted({case.org_id for case in validation_cases}),
        "validation_sweep": sweep,
        "model_seed": TRAIN_SEED,
        "cluster_seeds": list(CLUSTER_SEEDS),
        "bootstrap_seed": BOOTSTRAP_SEED,
        "bootstrap_replicates": BOOTSTRAP_REPLICATES,
    }


def _detection_metrics(cases: Sequence[Case], labels: Mapping[str, str], queues: dict) -> dict:
    org_ids = sorted({case.org_id for case in cases})
    positives = Counter((case.org_id, labels[case.event_id]) for case in cases)
    results = {}
    for family, methods in queues.items():
        results[family] = {}
        for method, selected in methods.items():
            alerts = Counter(case.org_id for case in selected)
            hits = Counter(case.org_id for case in selected if labels[case.event_id] == family)
            results[family][method] = {
                **_metrics(
                    sum(hits.values()), len(selected), sum(positives[o, family] for o in org_ids)
                ),
                "ranking_sha256": hashlib.sha256(
                    "\n".join(case.event_id for case in selected).encode("ascii")
                ).hexdigest(),
                "by_organization": {
                    org: _metrics(hits[org], alerts[org], positives[org, family]) for org in org_ids
                },
            }
    return results


def _intervals(detection: dict, protocol: dict) -> dict:
    """Paired nonparametric bootstrap with the organization as the sampling unit."""
    by_org = detection["rule"]["graph"]["by_organization"]
    orgs = sorted(by_org)
    if len(orgs) < 5:
        return {"organizations": len(orgs), "reason": "Fewer than five held-out organizations"}
    rng = np.random.default_rng(protocol["bootstrap_seed"])
    samples = rng.integers(0, len(orgs), (protocol["bootstrap_replicates"], len(orgs)))
    results = {}
    for family, methods in detection.items():
        results[family] = {}
        pair_order = ("graph", "tabular", "rules", "ablation")
        for first, reference in combinations(pair_order, 2):
            comparison_rows = results[family][f"{first}_minus_{reference}"] = {}
            for metric, denominator in (("precision", "alerts"), ("recall", "positives")):
                differences = np.zeros(len(samples))
                for method, sign in ((first, 1), (reference, -1)):
                    rows = methods[method]["by_organization"]
                    hits = np.array([rows[org]["true_positives"] for org in orgs])[samples].sum(
                        axis=1
                    )
                    totals = np.array([rows[org][denominator] for org in orgs])[samples].sum(axis=1)
                    differences += sign * np.divide(
                        hits, totals, out=np.full(len(samples), np.nan), where=totals > 0
                    )
                finite = differences[np.isfinite(differences)]
                estimate = methods[first][metric]
                comparison = methods[reference][metric]
                comparison_rows[metric] = {
                    "difference": estimate - comparison
                    if None not in (estimate, comparison)
                    else None,
                    "ci95": np.quantile(finite, [0.025, 0.975]).tolist() if len(finite) else None,
                    "valid_replicates": len(finite),
                }
    return {"organizations": len(orgs), "paired_intervals": results}


def _abstention(cases: Sequence[Case], labels: Mapping[str, str]) -> dict:
    counts = Counter(
        (labels[case.event_id] == "ambiguous", case.rule.status == "abstain") for case in cases
    )
    ambiguous = counts[True, True] + counts[True, False]
    conclusive = counts[False, True] + counts[False, False]
    return {
        "ambiguous": ambiguous,
        "ambiguous_abstained": counts[True, True],
        "ambiguous_abstention_rate": counts[True, True] / ambiguous if ambiguous else None,
        "conclusive": conclusive,
        "conclusive_abstained": counts[False, True],
        "conclusive_abstention_rate": counts[False, True] / conclusive if conclusive else None,
    }


def _leakage_controls(dataset: Dataset, train: Sequence[Case], test: Sequence[Case]) -> dict:
    """Train probes on identifiers or nuisance fields with no policy/behavior facts."""

    def digits(cases):
        return np.array(
            [
                [int(char, 16) for char in case.event_id + case.identity_id + case.org_id]
                for case in cases
            ]
        )

    score_start = {org.id: org.score_from for org in dataset.organizations}

    def nuisance(cases):
        ordinals = Counter()
        rows = []
        for case in sorted(cases, key=lambda row: (row.timestamp, row.event_id)):
            day = (case.timestamp - score_start[case.org_id]) // DAY
            rows.append((case, (day, case.timestamp % 3600, ordinals[case.org_id])))
            ordinals[case.org_id] += 1
        by_event = {case.event_id: values for case, values in rows}
        return np.array([by_event[case.event_id] for case in cases])

    controls = {}
    labels = dataset.labels
    for name, encode in (("identifier_only", digits), ("calendar_and_ordinal_only", nuisance)):
        model = HistGradientBoostingClassifier(
            max_iter=40, max_leaf_nodes=15, random_state=TRAIN_SEED
        )
        with threadpool_limits(limits=1):
            model.fit(encode(train), [labels[case.event_id] for case in train])
            predictions = model.predict_proba(encode(test))
        controls[name] = {}
        for column, family in enumerate(model.classes_):
            truth = np.array([labels[case.event_id] == family for case in test])
            controls[name][str(family)] = {
                "average_precision": float(average_precision_score(truth, predictions[:, column])),
                "prevalence": float(truth.mean()),
            }
    return controls


def evaluate(dataset: Dataset, model, protocol: dict) -> tuple[dict, list[Case], dict, dict]:
    cases = assemble_cases(dataset, "test")
    scores = model.score(cases)
    queues = rank_cases(cases, scores, protocol)
    metrics = _detection_metrics(cases, dataset.labels, queues)
    result = {
        "detection": metrics,
        "uncertainty": _intervals(metrics, protocol),
        "shared_abstention": _abstention(cases, dataset.labels),
        "clustering": cluster_profiles(
            model,
            [case for case in cases if case.rule.status != "abstain"],
            dataset.profiles,
            n_clusters=protocol["cluster_count"],
            seeds=protocol["cluster_seeds"],
        ),
        "leakage_controls": _leakage_controls(dataset, assemble_cases(dataset, "train"), cases),
    }
    return result, cases, scores, queues
