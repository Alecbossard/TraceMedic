from collections import Counter
from dataclasses import replace
from math import floor

import pytest

from tracemedic.access_anomaly.data import generate, load_dataset, save_dataset
from tracemedic.access_anomaly.features import build_cases, validate_evidence


@pytest.fixture(scope="module")
def dataset():
    return generate(seed=2026)


@pytest.fixture(scope="module")
def benchmark_cases(dataset):
    pytest.importorskip("numpy")
    pytest.importorskip("sklearn")
    from tracemedic.access_anomaly.benchmark import assemble_cases

    return {split: assemble_cases(dataset, split) for split in ("train", "validation", "test")}


def _organizations(dataset, split):
    return tuple(org for org in dataset.organizations if dataset.splits[org.id] == split)


def _order(rankings):
    return {
        family: {method: [case.event_id for case in cases] for method, cases in methods.items()}
        for family, methods in rankings.items()
    }


def test_organization_splits_and_evaluation_data_round_trip(dataset, tmp_path):
    assert set(dataset.splits) == {org.id for org in dataset.organizations}
    assert set(dataset.splits.values()) == {"train", "validation", "test"}
    assert len(_organizations(dataset, "test")) >= 3

    seen_nodes = set()
    seen_events = set()
    expected_scored_events = set()
    test_structures = set()
    test_profile_counts = set()
    for organization in dataset.organizations:
        node_ids = {node.id for node in organization.nodes}
        event_ids = {event.id for event in organization.events}
        assert len(node_ids) == len(organization.nodes)
        assert len(event_ids) == len(organization.events)
        assert node_ids.isdisjoint(seen_nodes)
        assert event_ids.isdisjoint(seen_events)
        assert event_ids <= node_ids
        assert all(
            edge.source in node_ids and edge.target in node_ids for edge in organization.relations
        )
        seen_nodes.update(node_ids)
        seen_events.update(event_ids)
        expected_scored_events.update(
            event.id for event in organization.events if event.timestamp >= organization.score_from
        )
        if dataset.splits[organization.id] == "test":
            test_structures.add(
                tuple(sorted(Counter(node.kind for node in organization.nodes).items()))
            )
            profile_counts = Counter(
                dataset.profiles[node_id] for node_id in node_ids & dataset.profiles.keys()
            )
            test_profile_counts.add(tuple(sorted(profile_counts.items())))

    assert set(dataset.labels) == expected_scored_events
    assert set(dataset.profiles) <= seen_nodes
    assert len(test_structures) >= 2
    assert len(test_profile_counts) >= 2
    windows = {}
    for split in ("train", "validation", "test"):
        timestamps = [
            event.timestamp for org in _organizations(dataset, split) for event in org.events
        ]
        windows[split] = min(timestamps), max(timestamps)
        assert {
            dataset.labels[event.id]
            for organization in _organizations(dataset, split)
            for event in organization.events
            if event.id in dataset.labels
        } == {"normal", "rule", "behavior", "ambiguous"}
    assert windows["train"][1] < windows["validation"][0]
    assert windows["validation"][1] < windows["test"][0]

    path = tmp_path / "dataset.json"
    save_dataset(dataset, path)
    assert load_dataset(path) == dataset


def test_features_are_invariant_to_entity_ids(dataset):
    organization = _organizations(dataset, "test")[0]
    ids = {node.id: f"relabeled-{i}" for i, node in enumerate(reversed(organization.nodes))}
    renamed = replace(
        organization,
        id="relabeled-organization",
        nodes=tuple(replace(node, id=ids[node.id]) for node in organization.nodes),
        relations=tuple(
            replace(edge, source=ids[edge.source], target=ids[edge.target])
            for edge in organization.relations
        ),
        events=tuple(replace(event, id=ids[event.id]) for event in organization.events),
    )

    renamed_cases = {case.event_id: case for case in build_cases(renamed)}
    for case in build_cases(organization):
        renamed_case = renamed_cases[ids[case.event_id]]
        assert renamed_case.table == case.table
        assert sorted(renamed_case.neighbors) == sorted(case.neighbors)
        assert renamed_case.rule.status == case.rule.status
        assert renamed_case.behavior_score == case.behavior_score


def test_assembling_cases_does_not_require_evaluation_metadata(dataset, benchmark_cases):
    from tracemedic.access_anomaly.benchmark import assemble_cases

    changed_metadata = replace(
        dataset,
        labels={},
        profiles={},
        manifest={},
    )
    assert assemble_cases(changed_metadata, "test") == benchmark_cases["test"]


def test_decision_is_invariant_to_future_and_other_same_time_events(dataset):
    organization = _organizations(dataset, "test")[0]
    cases = build_cases(organization)
    actors = {
        edge.target: edge.source for edge in organization.relations if edge.kind == "ACTOR_OF"
    }
    last_event_by_actor = {}
    for event in sorted(organization.events, key=lambda event: event.timestamp):
        if event.id in actors:
            last_event_by_actor[actors[event.id]] = event
    current = next(
        case
        for case in cases[len(cases) // 2 :]
        if case.rule.status == "allowed"
        and last_event_by_actor[case.identity_id].timestamp > case.timestamp
    )
    later_event = last_event_by_actor[current.identity_id]
    future_or_concurrent_ids = {
        event.id
        for event in organization.events
        if event.timestamp >= current.timestamp and event.id != current.event_id
    }
    prefix = replace(
        organization,
        nodes=tuple(
            node
            for node in organization.nodes
            if node.timestamp <= current.timestamp and node.id not in future_or_concurrent_ids
        ),
        events=tuple(
            event for event in organization.events if event.id not in future_or_concurrent_ids
        ),
        relations=tuple(
            edge
            for edge in organization.relations
            if edge.timestamp <= current.timestamp
            and edge.source not in future_or_concurrent_ids
            and edge.target not in future_or_concurrent_ids
        ),
    )

    assert build_cases(prefix, event_ids={current.event_id}) == [current]
    concurrent = replace(
        organization,
        nodes=tuple(
            replace(node, timestamp=current.timestamp) if node.id == later_event.id else node
            for node in organization.nodes
        ),
        events=tuple(
            replace(event, timestamp=current.timestamp) if event.id == later_event.id else event
            for event in organization.events
        ),
        relations=tuple(
            replace(edge, timestamp=current.timestamp)
            if later_event.id in (edge.source, edge.target)
            else edge
            for edge in organization.relations
        ),
    )
    assert build_cases(concurrent, event_ids={current.event_id}) == [current]
    same_time_relation = next(
        edge
        for edge in concurrent.relations
        if edge.kind == "ACTOR_OF" and edge.target == later_event.id
    )
    assert not validate_evidence(concurrent, current.event_id, (same_time_relation,))


def test_rule_uses_only_permission_revisions_effective_at_event_time(dataset):
    organization = _organizations(dataset, "test")[0]
    current = next(
        case
        for case in build_cases(organization)
        if case.rule.status == "allowed"
        and any(
            edge.kind == "ALLOWS" and edge.timestamp < case.timestamp for edge in case.rule.evidence
        )
    )
    allow = next(edge for edge in current.rule.evidence if edge.kind == "ALLOWS")
    deny = replace(allow, kind="DENIES", timestamp=current.timestamp + 1)
    future_deny = replace(organization, relations=(*organization.relations, deny))
    assert build_cases(future_deny, event_ids={current.event_id}) == [current]

    effective_deny = replace(deny, timestamp=current.timestamp)
    policy_changed = replace(organization, relations=(*organization.relations, effective_deny))
    changed = build_cases(policy_changed, event_ids={current.event_id})[0]
    assert changed.rule.status == "violation"
    assert effective_deny in changed.rule.evidence

    conflicting_allow = replace(allow, timestamp=current.timestamp)
    conflict = replace(policy_changed, relations=(*policy_changed.relations, conflicting_allow))
    ambiguous = build_cases(conflict, event_ids={current.event_id})[0]
    assert ambiguous.rule.status == "abstain"
    assert {effective_deny, conflicting_allow} <= set(ambiguous.rule.evidence)


def test_explanations_resolve_to_visible_typed_relations(dataset):
    organization = _organizations(dataset, "test")[0]
    relations = set(organization.relations)
    node_kinds = {node.id: node.kind for node in organization.nodes}
    typed_endpoints = {
        "ACTOR_OF": ("identity", "event"),
        "TARGETS": ("event", "resource"),
        "USES_ROLE": ("event", "role"),
        "HAS_ROLE": ("identity", "role"),
        "ALLOWS": ("role", "resource"),
        "DENIES": ("role", "resource"),
    }
    cases = build_cases(organization)
    for case in cases:
        evidence = (*case.rule.evidence, *case.behavior_evidence, *case.neighbor_evidence)
        assert validate_evidence(organization, case.event_id, evidence)
        for edge in evidence:
            assert edge in relations
            assert (node_kinds[edge.source], node_kinds[edge.target]) == typed_endpoints[edge.kind]
            assert edge.timestamp <= case.timestamp
            if edge.timestamp == case.timestamp and "event" in (
                node_kinds[edge.source],
                node_kinds[edge.target],
            ):
                assert case.event_id in (edge.source, edge.target)

    rule_case = next(case for case in cases if dataset.labels.get(case.event_id) == "rule")
    behavior_case = next(case for case in cases if dataset.labels.get(case.event_id) == "behavior")
    assert rule_case.rule.status == "violation"
    assert {edge.kind for edge in rule_case.rule.evidence} >= {"ACTOR_OF", "TARGETS", "USES_ROLE"}
    assert behavior_case.rule.status == "allowed"
    assert any(
        edge.kind == "ACTOR_OF" and edge.timestamp < behavior_case.timestamp
        for edge in behavior_case.behavior_evidence
    )

    cited = rule_case.rule.evidence[0]
    assert not validate_evidence(
        organization,
        rule_case.event_id,
        (replace(cited, source=cited.target, target=cited.source),),
    )
    future = next(edge for edge in organization.relations if edge.timestamp > rule_case.timestamp)
    assert not validate_evidence(organization, rule_case.event_id, (future,))


def test_abstention_and_equal_budget_with_tied_scores(dataset, benchmark_cases):
    import numpy as np

    from tracemedic.access_anomaly.benchmark import METHODS, freeze_protocol, rank_cases

    validation = benchmark_cases["validation"]
    cases = benchmark_cases["test"]
    validation_scores = dict.fromkeys(METHODS, np.full((len(validation), 2), 0.5))
    protocol = freeze_protocol(validation, dataset.labels, validation_scores)
    assert set(protocol["validation_organizations"]) == {case.org_id for case in validation}
    assert set(protocol["validation_organizations"]).isdisjoint(case.org_id for case in cases)
    ambiguous_ids = {
        case.event_id for case in cases if dataset.labels[case.event_id] == "ambiguous"
    }
    assert ambiguous_ids
    assert {case.event_id for case in cases if case.rule.status == "abstain"} >= ambiguous_ids

    values = np.asarray(
        [[1.0, 1.0] if case.event_id in ambiguous_ids else [0.5, 0.5] for case in cases]
    )
    scores = dict.fromkeys(METHODS, values)
    ranked = rank_cases(cases, scores, protocol)
    assert ranked.keys() == {"rule", "behavior"}
    for family, methods in ranked.items():
        eligible = Counter(
            case.org_id
            for case in cases
            if case.rule.status != "abstain"
            and (family != "behavior" or case.rule.status == "allowed")
        )
        budget = {
            org: max(1, floor(protocol["review_rate"][family] * count))
            for org, count in eligible.items()
        }
        assert budget
        assert set(methods) == set(METHODS)
        for alerts in methods.values():
            assert Counter(case.org_id for case in alerts) == budget
            assert all(case.event_id not in ambiguous_ids for case in alerts)
            if family == "behavior":
                assert all(case.rule.status == "allowed" for case in alerts)

    reverse_scores = {key: value[::-1] for key, value in scores.items()}
    assert _order(rank_cases(cases[::-1], reverse_scores, protocol)) == _order(ranked)


def test_seeded_training_reproduces_held_out_rankings(dataset, benchmark_cases):
    import numpy as np

    from tracemedic.access_anomaly.benchmark import freeze_protocol, rank_cases
    from tracemedic.access_anomaly.models import fit_models

    train_orgs = {org.id for org in _organizations(dataset, "train")[:2]}
    train = [
        case
        for case in benchmark_cases["train"]
        if case.org_id in train_orgs and case.rule.status != "abstain"
    ]
    train_labels = [dataset.labels[case.event_id] for case in train]
    validation = benchmark_cases["validation"]
    test = benchmark_cases["test"]

    first = fit_models(train, train_labels, seed=381)
    second = fit_models(train, train_labels, seed=381)
    first_protocol = freeze_protocol(validation, dataset.labels, first.score(validation))
    second_protocol = freeze_protocol(validation, dataset.labels, second.score(validation))
    assert first_protocol == second_protocol
    first_scores = first.score(test)
    assert _order(rank_cases(test, first_scores, first_protocol)) == _order(
        rank_cases(test, second.score(test), second_protocol)
    )

    without_neighbors = first.score([replace(case, neighbors=()) for case in test])
    for method in ("rules", "tabular", "ablation"):
        np.testing.assert_array_equal(without_neighbors[method], first_scores[method])
    assert not np.allclose(without_neighbors["graph"], first_scores["graph"])
