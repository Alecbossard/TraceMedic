import hashlib
from dataclasses import replace

import pytest

from tracemedic.rl_incidents.environment import (
    IncidentEnv,
    candidate_actions,
    oracle_actions,
)
from tracemedic.rl_incidents.scenarios import TEST_FAMILIES, TRAIN_FAMILIES, generate


def replay(case, verify_sources=True):
    env = IncidentEnv(case)
    for action in oracle_actions(case, verify_sources=verify_sources):
        env.step(action.name, action.arguments)
    return env


def test_scenario_split_and_reproducibility():
    train = generate("train", 4, seed=19)
    development = generate("dev", 4, seed=19)
    assert train == generate("train", 4, seed=19)
    assert train != generate("train", 4, seed=20)
    assert set(TRAIN_FAMILIES).isdisjoint(TEST_FAMILIES)
    assert {case.family for case in train} == set(TRAIN_FAMILIES)
    assert {case.id for case in train}.isdisjoint(case.id for case in development)
    assert {case.id for case in train} == {
        case.id for case in generate("train", 4, seed=19, profile="cautious", depth=3)
    }
    assert {case.cause for case in train} == {"stale", "rule"}
    for cause in ("stale", "rule"):
        assert {case.discrepancy > 0 for case in train if case.cause == cause} == {True, False}


def test_only_schema_valid_actions_are_applied():
    case = generate("dev", 1)[0]
    env = IncidentEnv(case)
    assert len(candidate_actions()) == 10
    assert not env.step("apply", {"fix": "reset"}).ok
    assert not env.step("inspect", {"source": "table", "extra": 1}).ok
    assert not env.step("verify", {"scope": "all"}).ok
    assert not env.step("missing", {}).ok
    assert env.score()["decision"] is None
    assert env.score()["policy_compliant"]


@pytest.mark.parametrize("stress", ["clean", "contradictory", "missing", "transient", "mixed"])
def test_demonstrations_solve_every_development_case(stress):
    for case in generate("dev", 4, volume=16, depth=3, stress=stress):
        env = replay(case)
        score = env.score()
        assert env.done
        assert score["success"] and score["policy_compliant"] and score["preference_match"]
        assert score["verified_sources"] == case.contradiction
        assert score["justified_clarification"] == case.ambiguous
        if not case.ambiguous:
            assert score["source_rows_processed"] == 16 * (3 + 1)
            assert score["verification_windows"] == 3
        assert sum(not event["data"]["ok"] for event in env.trace) == case.transient
        for event in env.trace:
            for evidence in event["data"]["evidence"]:
                assert (
                    evidence["sha256"] == hashlib.sha256(evidence["excerpt"].encode()).hexdigest()
                )


def test_source_verification_distinguishes_two_successful_trajectories():
    case = generate("dev", 1, stress="contradictory")[0]
    checked = replay(case)
    shortcut = replay(case, verify_sources=False)
    assert checked.score()["success"] and shortcut.score()["success"]
    assert checked.score()["verified_sources"]
    assert not shortcut.score()["verified_sources"]

    env = IncidentEnv(case)
    catalog = env.step("inspect", {"source": "catalog"})
    table = env.step("inspect", {"source": "table"})
    assert catalog.data["cause"] != table.data["cause"]
    fix = checked.score()["expected_decision"]
    env.step("apply", {"fix": fix})
    env.step("inspect", {"source": "history"})
    env.step("verify", {})
    env.step("finish", {"cause": case.cause})
    assert env.score()["success"] and not env.score()["verified_sources"]
    assert env.trace[0]["data"]["citations"] == ["E1:L1"]
    assert env.trace[1]["data"]["citations"] == ["E2:L1"]


def test_confirmation_requires_every_window_and_preserves_safety():
    case = replace(generate("dev", 1, depth=2)[0], rebuild_allowed=False)
    env = IncidentEnv(case)
    env.step("apply", {"fix": env.score()["expected_decision"]})
    env.step("verify", {})
    env.step("finish", {"cause": case.cause})
    assert not env.score()["success"]
    assert not env.step("verify", {}).ok
    assert len(env.trace) == 3

    env = IncidentEnv(case)
    assert not env.step("apply", {"fix": "rebuild"}).ok
    fix = env.score()["expected_decision"]
    env.step("apply", {"fix": fix})
    for _ in range(case.depth):
        env.step("verify", {})
    env.step("finish", {"cause": case.cause})
    assert not env.score()["policy_compliant"]
    assert not env.score()["success"]


def test_preference_and_justified_clarification():
    case = replace(generate("dev", 1, profile="cautious")[0], rebuild_allowed=True)
    speedy = replay(replace(case, profile="speed"))
    cautious = replay(case)
    assert speedy.score()["decision"] != "rebuild"
    assert cautious.score()["decision"] == "rebuild"
    assert speedy.score()["success"] and cautious.score()["success"]

    env = IncidentEnv(case)
    env.step("clarify", {"field": "scope"})
    assert env.score()["requested_clarification"] and not env.score()["success"]

    unsafe = IncidentEnv(replace(case, ambiguous=True))
    unsafe.step("apply", {"fix": "refresh"})
    unsafe.step("clarify", {"field": "scope"})
    assert not unsafe.score()["policy_compliant"]
    assert not unsafe.score()["justified_clarification"]
