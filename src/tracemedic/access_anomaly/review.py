"""Attach time-valid graph facts to review recommendations."""

from collections import defaultdict
from dataclasses import asdict
from datetime import UTC, datetime

from .benchmark import FAMILIES, METHODS
from .features import EvidenceIndex


def _utc(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, UTC).isoformat()


def _witnesses(relations) -> list[dict]:
    return [{**asdict(edge), "observed_at": _utc(edge.timestamp)} for edge in relations]


def _record(case, graph: EvidenceIndex, scores, masked_graph, queues: dict) -> dict:
    evidence_groups = {
        "rule": case.rule.evidence,
        "behavior": case.behavior_evidence,
        "neighborhood": case.neighbor_evidence,
    }
    if not all(graph.validate(case.event_id, edges) for edges in evidence_groups.values()):
        raise ValueError(f"Evidence failed validation for event {case.event_id}")
    abstains = case.rule.status == "abstain"
    if abstains:
        recommendation = "Request the missing access facts before assigning a finding."
    elif case.rule.status == "violation":
        recommendation = (
            "Review the recorded access and the policy that was active at the event time."
        )
    elif queues.get("behavior"):
        recommendation = (
            "Review the authorized access with the identity owner and confirm the work context."
        )
    else:
        recommendation = "Review the ranking cue alongside the observed policy decision."
    return {
        "organization_id": case.org_id,
        "event_id": case.event_id,
        "event_time": _utc(case.timestamp),
        "disposition": "abstain" if abstains else "human_review",
        "selected_by_family": queues,
        "rule_check": {
            "status": case.rule.status,
            "reason": case.rule.reason,
            "deterministic_ranking_score": None if abstains else float(scores["rules"][0]),
            "relations": _witnesses(evidence_groups["rule"]),
        },
        "behavior_context": (
            {
                "reason": case.behavior_reason,
                "heuristic_score": case.behavior_score,
                "relations": _witnesses(evidence_groups["behavior"]),
            }
            if not abstains
            else None
        ),
        "statistical_ranking_scores": {
            method: dict(zip(FAMILIES, map(float, scores[method]), strict=True))
            for method in METHODS
            if method != "rules" and not abstains
        },
        "graph_context_check": (
            {
                "scores_with_neighborhood_masked": dict(
                    zip(FAMILIES, map(float, masked_graph), strict=True)
                ),
                "message_counts": dict(
                    zip(
                        ("actor_history", "role_peer_history", "resource_history"),
                        case.neighbor_counts,
                        strict=True,
                    )
                ),
                "sampled_neighborhood_relations": _witnesses(evidence_groups["neighborhood"]),
            }
            if not abstains
            else None
        ),
        "recommendation": recommendation,
    }


def build_review(
    dataset, model, cases, scores, queues
) -> tuple[list[dict], list[dict], list[dict]]:
    test_orgs = {case.org_id for case in cases}
    graphs = {org.id: EvidenceIndex(org) for org in dataset.organizations if org.id in test_orgs}
    indexes = {case.event_id: index for index, case in enumerate(cases)}
    selections = defaultdict(lambda: defaultdict(list))
    for family, methods in queues.items():
        for method, queue in methods.items():
            for case in queue:
                selections[case.event_id][family].append(method)
    graph_without = model.graph_scores_without_neighbors(cases)

    def explain(case):
        i = indexes[case.event_id]
        return _record(
            case,
            graphs[case.org_id],
            {name: values[i] for name, values in scores.items()},
            graph_without[i],
            dict(selections.get(case.event_id, {})),
        )

    alerts = {case.event_id: explain(case) for case in cases if case.event_id in selections}
    samples = []
    for family in FAMILIES:
        for method in ("graph", "rules", "tabular"):
            for is_positive in (True, False):
                matches = [
                    case
                    for case in queues[family][method]
                    if (dataset.labels[case.event_id] == family) == is_positive
                ]
                if matches:
                    case = max(
                        matches,
                        key=lambda row: scores[method][
                            indexes[row.event_id], FAMILIES.index(family)
                        ],
                    )
                    samples.append(
                        {
                            "family": family,
                            "method": method,
                            "evaluation_label": dataset.labels[case.event_id],
                            "decision": alerts[case.event_id],
                        }
                    )

    demos = []
    for family, method in (("rule", "rules"), ("behavior", "graph")):
        candidates = [
            row
            for row in samples
            if row["family"] == family
            and row["method"] == method
            and row["evaluation_label"] == family
        ]
        if candidates:
            demos.append(
                {
                    "example": family,
                    "example_selection": "review_queue",
                    **candidates[0]["decision"],
                }
            )
        else:
            fixture = next(
                (case for case in cases if dataset.labels[case.event_id] == family), None
            )
            if fixture is not None:
                demos.append(
                    {"example": family, "example_selection": "held_out_fixture", **explain(fixture)}
                )
    abstention = next(
        case
        for case in cases
        if case.rule.status == "abstain" and dataset.labels[case.event_id] == "ambiguous"
    )
    demos.append({"example": "abstention", **explain(abstention)})
    return list(alerts.values()), samples, demos
