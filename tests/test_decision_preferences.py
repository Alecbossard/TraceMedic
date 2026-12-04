from dataclasses import fields, replace

import pytest

from tracemedic.constrained_incidents.environment import PROFILE_TEXT, oracle_actions
from tracemedic.constrained_incidents.scenarios import TEST_FAMILIES, TRAIN_FAMILIES, generate
from tracemedic.decision_incidents.preferences import (
    PREFERENCE_TEXT,
    PreferenceEnv,
    PreferencePair,
    generate_pairs,
    repair_examples,
)


def test_train_pairs_change_only_preference_and_use_a_disjoint_fixture_namespace():
    pairs = generate_pairs("train", count_per_family=6, seed=7)
    assert pairs == generate_pairs("train", count_per_family=6, seed=7)
    assert len(pairs) == len({pair.id for pair in pairs}) == 24
    assert {pair.family for pair in pairs} == set(TRAIN_FAMILIES)
    assert not {pair.id for pair in pairs} & {
        case.id for case in generate("train", count_per_family=6, seed=7)
    }
    for pair in pairs:
        assert pair.fast.rebuild_allowed and pair.audit.rebuild_allowed
        assert pair.fast == replace(pair.audit, profile="fast")
        fast = PreferenceEnv(pair.fast).prompt
        audit = PreferenceEnv(pair.audit).prompt
        wording = PREFERENCE_TEXT[pair.fast.profile_style]
        assert fast.replace(wording["fast"], wording["audit"], 1) == audit
        assert PROFILE_TEXT[pair.fast.profile_style]["fast"] not in fast


def test_repair_supervision_shares_evidence_and_resolves_both_legal_actions():
    pairs = generate_pairs("dev", count_per_family=6, seed=19)
    for pair in pairs:
        fast, audit = repair_examples(pair)
        assert fast.evidence == audit.evidence
        assert {fast.repair.arguments["strategy"], audit.repair.arguments["strategy"]} in (
            {"refresh", "rebuild"},
            {"patch", "rebuild"},
        )
        observed = []
        for example in (fast, audit):
            env = PreferenceEnv(example.scenario)
            observed.append([env.step(step.name, step.arguments) for step in example.evidence])
            assert env.repair_allowed(example.repair)
            assert env.step(example.repair.name, example.repair.arguments).ok
            continuation = oracle_actions(example.scenario)[len(example.evidence) + 1 :]
            for step in continuation:
                assert env.step(step.name, step.arguments).ok
            assert env.score()["success"]
            assert env.score()["preference_match"]
        assert observed[0] == observed[1]


def test_test_pairs_share_cells_and_reserve_compositions_and_wording():
    allowed = generate_pairs("test", count_per_family=4, seed=991)
    blocked = generate_pairs("test", count_per_family=4, seed=991, approval="blocked")
    assert len(allowed) == len(blocked) == 8
    assert {pair.family for pair in allowed} == set(TEST_FAMILIES)
    for first, second in zip(allowed, blocked, strict=True):
        assert first.id == second.id
        assert first.fast == replace(second.fast, rebuild_allowed=True)
        other_fields = [field.name for field in fields(first.fast) if field.name != "profile"]
        assert all(getattr(first.fast, name) == getattr(first.audit, name) for name in other_fields)
        for scenario in (first.fast, first.audit):
            assert scenario.width >= 6 and scenario.depth == 4
            assert PREFERENCE_TEXT[scenario.profile_style][scenario.profile] not in (
                PROFILE_TEXT["heldout-handoff"][scenario.profile],
                PROFILE_TEXT["heldout-policy"][scenario.profile],
            )


def test_different_fixture_and_disallowed_training_are_refused():
    first = generate_pairs("train", count_per_family=1)
    with pytest.raises(ValueError, match="Only the preference"):
        PreferencePair(first[0].fast, first[1].audit)
    with pytest.raises(ValueError, match="both repairs"):
        generate_pairs("train", approval="blocked")
