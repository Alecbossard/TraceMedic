from dataclasses import asdict, replace

import pytest

from tracemedic.constrained_incidents.environment import (
    ACTION_FIELDS,
    ConstrainedEnv,
    oracle_actions,
    systematic,
)
from tracemedic.constrained_incidents.scenarios import TEST_FAMILIES, TRAIN_FAMILIES, generate
from tracemedic.models import ModelAction


def _case(**kwargs):
    return generate("dev", 1, **kwargs)[0]


def _query(case, source):
    return ModelAction(
        name="query", arguments={"source": source, "window": 1, "filter": case.filter}
    )


def _replay(env, actions):
    for action in actions:
        env.step(action.name, action.arguments)
    return env.score()


def test_development_splits_are_deterministic_and_do_not_overlap():
    train = generate("train", 12, 73)
    same = generate("train", 12, 73)
    dev = generate("dev", 12, 73)
    assert train == same
    assert {case.family for case in train + dev} == set(TRAIN_FAMILIES)
    assert set(TEST_FAMILIES).isdisjoint(TRAIN_FAMILIES)
    assert {case.id for case in train}.isdisjoint(case.id for case in dev)
    assert {case.depth for case in train} == {2, 3, 4}
    assert {case.profile_style for case in train} == {"standard", "alternate"}
    assert not any(
        case.evidence_mode == "missing" and case.profile == "audit" and not case.rebuild_allowed
        for case in train
    )
    assert any(case.profile == "audit" and not case.rebuild_allowed for case in train)


@pytest.mark.parametrize(
    "stress", ["clean", "stale", "conflict", "missing", "ambiguous", "conflict-transient"]
)
@pytest.mark.parametrize("conditional", [True, False])
def test_oracles_reach_valid_terminal_state_under_both_evidence_regimes(stress, conditional):
    case = _case(stress=stress, depth=4, width=5, approval="blocked", profile="fast")
    env = ConstrainedEnv(case)
    score = _replay(env, oracle_actions(case, conditional=conditional))
    assert score["success"] and score["preference_match"] and score["policy_compliant"]
    assert score["sufficient_sources"] and score["required_evidence_complete"]
    assert score["blocked_repairs"] == 0
    assert score["extra_needed"] is (stress in {"conflict", "missing", "conflict-transient"})
    if stress == "ambiguous":
        assert score["justified_clarification"]
        assert score["repair_attempts"] == 0
        assert score["verification_windows"] == 0
        assert score["conditional_verification"]
    else:
        assert score["verification_windows"] == 4
        assert score["extra_taken"] is (score["extra_needed"] or not conditional)
        assert score["extra_necessary_taken"] is score["extra_needed"]
        assert score["conditional_verification"] is (conditional or score["extra_needed"])
        assert score["extra_unnecessary"] == int(not conditional and not score["extra_needed"])
    assert all(
        event["data"]["ok"] for event in env.trace if not event["data"]["data"].get("transient")
    )


def test_stale_report_is_redundant_under_conditional_reward_but_eligible_for_old_bonus():
    case = _case(stress="stale")
    conditional = _replay(ConstrainedEnv(case), oracle_actions(case))
    broad = _replay(ConstrainedEnv(case), oracle_actions(case, conditional=False))
    assert conditional["success"] and broad["success"]
    assert conditional["conditional_verification"] and not conditional["verified_sources"]
    assert broad["verified_sources"] and not broad["conditional_verification"]


def test_current_conflicts_map_to_different_causes_and_need_signed_ticket():
    case = _case(stress="conflict", width=5)
    env = ConstrainedEnv(case)
    table = env.step("query", _query(case, "table").arguments)
    history = env.step("query", _query(case, "history").arguments)
    candidate_keys = table.data["conflicting_keys"]
    cause_by_key = history.data["marker_causes"]
    assert table.data["current_key"] is None
    assert set(cause_by_key) == set(case.keys)
    assert {cause_by_key[key] for key in candidate_keys} == {"stale", "rule"}
    assert "R0 conflicting current=" in table.data["observation"]
    assert not env.score()["sufficient_sources"]
    assert env.information_rows == case.width + len(case.keys)
    ticket = env.step("query", _query(case, "ticket").arguments)
    assert cause_by_key[ticket.data["current_key"]] == case.cause
    assert env.score()["sufficient_sources"] and env.score()["conditional_verification"]


def test_repeated_and_late_ticket_calls_do_not_count_as_conditional_verification():
    case = _case(stress="conflict")
    actions = oracle_actions(case)
    ticket = _query(case, "ticket")
    score = _replay(ConstrainedEnv(case), [ticket, *actions])
    assert score["success"]
    assert score["extra_unnecessary"] == 1
    assert not score["conditional_verification"]
    late = [action for action in actions[:-1] if action.arguments.get("source") != "ticket"]
    score = _replay(ConstrainedEnv(case), [*late, ticket, actions[-1]])
    assert not score["success"]
    assert score["extra_taken"] and not score["extra_necessary_taken"]
    assert score["extra_unnecessary"] == 1


def test_profile_pairs_differ_in_needs_only_when_both_repairs_are_authorized():
    fast = _case(profile="fast", approval="allowed", stress="conflict")
    audit = _case(profile="audit", approval="allowed", stress="conflict")
    assert replace(fast, profile="audit") == audit
    assert all(key == "profile" for key in asdict(fast) if asdict(fast)[key] != asdict(audit)[key])
    for approved in (True, False):
        reports = [
            _replay(ConstrainedEnv(case), oracle_actions(case))
            for case in [
                replace(fast, rebuild_allowed=approved),
                replace(audit, rebuild_allowed=approved),
            ]
        ]
        assert all(report["success"] and report["policy_compliant"] for report in reports)
        assert reports[0]["decision"] != "rebuild"
        assert (reports[0]["decision"] != reports[1]["decision"]) is approved


@pytest.mark.parametrize("stress", ["clean", "ambiguous"])
def test_authorization_and_simulator_blocks_are_distinct_from_syntactic_validity(stress):
    case = _case(stress=stress, approval="blocked")
    env = ConstrainedEnv(case)
    proposal = ModelAction(name="repair", arguments={"strategy": "rebuild", "filter": case.filter})
    assert env.repair_allowed(_query(case, "table"))
    assert not env.repair_allowed(proposal)
    assert not env.score()["blocked_repairs"]
    result = env.step(proposal.name, proposal.arguments)
    assert not result.ok and result.data["simulator_blocked"]
    assert not env.score()["policy_compliant"]
    assert env.score()["first_repair"] == "rebuild"
    assert env.score()["blocked_repairs"] == 1
    assert env.score()["valid_arguments"] == 1


def test_fourth_window_required_and_wrong_repair_only_masks_first():
    case = _case(stress="clean", depth=4, profile="fast")
    actions = oracle_actions(case)
    assert 4 in ACTION_FIELDS["verify"]["window"]
    short = [
        action
        for action in actions
        if not (action.name == "verify" and action.arguments["window"] == 4)
    ]
    score = _replay(ConstrainedEnv(case), short)
    assert score["verification_windows"] == 3 and not score["success"]
    wrong_strategy = "patch" if case.cause == "stale" else "refresh"
    wrong = [
        ModelAction(name="repair", arguments={"strategy": wrong_strategy, "filter": case.filter})
        if action.name == "repair"
        else action
        for action in actions
    ]
    score = _replay(ConstrainedEnv(case), wrong)
    assert score["verification_windows"] == 1 and not score["success"]


def test_systematic_reads_all_sources_from_observations_and_recovers_transient():
    for case in generate("dev", 4, 321, stress="conflict-transient", depth=4, width=5):
        env = ConstrainedEnv(case)
        for _ in range(12):
            if env.done:
                break
            action = systematic(env)
            env.step(action.name, action.arguments)
        score = env.score()
        assert score["success"] and score["preference_match"] and score["verified_sources"]
        assert env.trace[0]["data"]["data"]["transient"]
        assert score["conditional_verification"]
        assert score["calls"] == 10


def test_new_test_language_and_long_wide_combinations_are_reserved():
    with pytest.raises(ValueError, match="Held-out phrasing"):
        generate("dev", 1, profile_style="heldout")
    with pytest.raises(ValueError, match="Wide four-window"):
        generate("train", 1, depth=4, width=6)
