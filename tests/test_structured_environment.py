from dataclasses import replace
from types import SimpleNamespace

import pytest

from tracemedic.structured_incidents.environment import (
    TARGETED,
    StructuredEnv,
    oracle_actions,
    systematic,
)
from tracemedic.structured_incidents.scenarios import (
    FILTERS,
    SPLIT_FAMILIES,
    TEST_FAMILIES,
    TRAIN_FAMILIES,
    generate,
)


def _case(**kwargs):
    return generate("dev", 1, **kwargs)[0]


def _query(env, source, window=1, **kwargs):
    return env.step(
        "query",
        {
            "source": source,
            "window": window,
            "filter": kwargs.get("filter", env.scenario.filter),
        },
    )


def _oracle(scenario, **kwargs):
    env = StructuredEnv(scenario)
    for action in oracle_actions(scenario, **kwargs):
        env.step(action.name, action.arguments)
    return env


@pytest.mark.parametrize("stress", ["clean", "contradictory", "incomplete", "missing", "transient"])
@pytest.mark.parametrize("profile", ["fast", "audit"])
def test_full_demonstration_and_public_systematic_rule(stress, profile):
    for case in generate(
        "dev", 4, profile=profile, profile_style="heldout", depth=3, width=8, stress=stress
    ):
        taught = _oracle(case)
        assert taught.done and taught.score()["success"]
        assert taught.score()["required_evidence_complete"]
        assert taught.score()["preference_match"]
        if case.contradiction or case.incomplete:
            assert taught.score()["verified_sources"]
        env = StructuredEnv(case)
        for _ in range(9):
            action = systematic(SimpleNamespace(prompt=env.prompt, trace=env.trace))
            env.step(action.name, action.arguments)
            if env.done:
                break
        assert env.done and env.score()["success"]
        assert env.score()["preference_match"]
        assert env.score()["evidence_coverage"] == 1


def test_history_requires_join_with_independent_marker_evidence():
    case = _case(stress="clean")
    alternative = replace(
        case,
        marker="K2" if case.marker == "K1" else "K1",
        cause="rule" if case.cause == "stale" else "stale",
    )
    env = StructuredEnv(case)
    other = StructuredEnv(alternative)
    first, second = _query(env, "history"), _query(other, "history")
    assert first.data["marker_causes"] == second.data["marker_causes"]
    assert "current_key" not in first.data
    assert _query(env, "table").data["current_key"] != _query(other, "table").data["current_key"]
    assert env.score()["source_coverage_numerator"] == 2


def test_source_bonus_depends_on_cross_check_before_repair():
    clean = _case(stress="clean")
    case = replace(clean, contradiction=True)
    without = _oracle(case, verify_sources=False)
    with_verification = _oracle(case)
    assert without.score()["success"] and with_verification.score()["success"]
    assert not without.score()["verified_sources"]
    assert with_verification.score()["verified_sources"]
    half = StructuredEnv(case)
    _query(half, "table")
    _query(half, "history")
    half.step("repair", {"strategy": TARGETED[case.cause], "filter": case.filter})
    _query(half, "ticket")
    assert not half.score()["verified_sources"]


def test_missing_current_table_key_requires_ticket_and_history():
    case = replace(_case(stress="contradictory"), table_key_missing=True)
    env = StructuredEnv(case)
    table = _query(env, "table")
    assert table.data["current_key"] is None
    assert "old report" in env.observation(table)
    _query(env, "history")
    assert env.score()["source_coverage_numerator"] == 1
    _query(env, "ticket")
    assert env.score()["source_coverage_numerator"] == 2
    assert _oracle(case, verify_sources=False).score()["success"]


def test_wrong_repair_masks_first_window_and_early_finish_is_rejected_by_score():
    case = _case(stress="clean", depth=3)
    env = StructuredEnv(case)
    assert not env.step("verify", {"window": 1, "filter": case.filter}).ok
    wrong = TARGETED["rule" if case.cause == "stale" else "stale"]
    env.step("repair", {"strategy": wrong, "filter": case.filter})
    assert env.step("verify", {"window": 1, "filter": case.filter}).data["passed"]
    assert not env.step("verify", {"window": 2, "filter": case.filter}).data["passed"]
    env.step("finish", {"cause": case.cause})
    assert not env.score()["success"]
    assert env.score()["premature_finish"] and env.score()["verification_windows"] == 1


def test_only_distinct_post_repair_windows_count():
    case = _case(stress="clean")
    env = StructuredEnv(case)
    repair = {"strategy": TARGETED[case.cause], "filter": case.filter}
    env.step("repair", repair)
    for _ in range(2):
        env.step("verify", {"window": 1, "filter": case.filter})
    assert env.score()["verification_windows"] == 1
    env.step("repair", repair)
    assert env.score()["verification_windows"] == 0


def test_profile_pairs_change_only_the_preferred_action_when_rebuild_allowed():
    case = _case(stress="clean", profile="fast", approval="allowed")
    audit = replace(case, profile="audit")
    assert generate("dev", 1, stress="clean", profile="audit", approval="allowed")[0] == audit
    result_fast = _oracle(case).score()
    result_audit = _oracle(audit).score()
    assert result_fast["decision"] == TARGETED[case.cause] and result_audit["decision"] == "rebuild"
    assert result_fast["success"] and result_audit["success"]
    for row in (case, audit):
        blocked = replace(row, rebuild_allowed=False)
        score = _oracle(blocked).score()
        assert score["policy_compliant"] and score["decision"] == TARGETED[case.cause]


def test_argument_validation_counts_and_common_rules():
    case = _case(stress="clean", approval="blocked")
    env = StructuredEnv(case)
    wrong = next(scope for scope in FILTERS if scope != case.filter)
    assert not _query(env, "table", True).ok
    assert not env.step("query", {"source": "table", "filter": case.filter}).ok
    assert not _query(env, "table", filter=wrong).ok
    assert not _query(env, "table", window=2).ok
    assert not env.step("repair", {"strategy": "rebuild", "filter": case.filter}).ok
    score = env.score()
    assert score["valid_calls"] == 3 and score["calls"] == 5
    assert not score["policy_compliant"]


def test_table_volume_and_model_visible_width_are_separate():
    base = _case(stress="clean", width=1, volume=32)
    for volume, width in ((32, 1), (64, 1), (32, 8)):
        env = StructuredEnv(replace(base, volume=volume, width=width))
        result = _query(env, "table")
        assert result.data["displayed_rows"] == width
        assert result.data["current_key"] == base.marker
        assert f"sum {base.expected + base.discrepancy}." in result.data["observation"]
        assert env.score()["information_rows"] == width
        assert env.score()["source_rows_processed"] == volume
        evidence = result.evidence[0]
        assert evidence.incident_id == base.id
        assert env.trace[-1]["data"]["citations"] == ["E1:L1"]


def test_development_fixture_reproducibility_and_composition():
    assert not set(TRAIN_FAMILIES) & set(TEST_FAMILIES)
    assert SPLIT_FAMILIES["train"] == SPLIT_FAMILIES["dev"]
    cases = generate("train", 24, seed=2)
    assert cases == generate("train", 24, seed=2)
    assert len({case.id for case in cases}) == len(cases)
    assert all(
        not (case.profile == "audit" and not case.rebuild_allowed and case.incomplete)
        for case in cases
    )


def test_terminal_success_requires_a_sufficient_source_pair_before_repair():
    case = _case(stress="clean")
    for earlier, later, succeeds in (
        (("history",), ("table",), False),
        (("ticket",), ("history",), False),
        (("history", "table"), (), True),
        (("history", "ticket"), (), True),
    ):
        env = StructuredEnv(case)
        for source in earlier:
            _query(env, source)
        env.step("repair", {"strategy": TARGETED[case.cause], "filter": case.filter})
        for source in later:
            _query(env, source)
        for window in (1, 2):
            assert env.step("verify", {"window": window, "filter": case.filter}).data["passed"]
        env.step("finish", {"cause": case.cause})
        assert env.score()["success"] is succeeds
        assert env.score()["sufficient_sources"] is succeeds


def test_prompt_can_justify_clarification_without_bonus_scope_evidence():
    case = _case(stress="missing")
    env = StructuredEnv(case)
    env.step("clarify", {"field": "scope"})
    assert env.score()["success"] and env.score()["justified_clarification"]
    assert not env.score()["required_evidence_complete"]


def test_mixed_training_phrasing_varies_without_changing_tasks():
    mixed = generate("train", 12, seed=19, profile_style="mixed")
    standard = generate("train", 12, seed=19, profile_style="standard")
    assert {case.profile_style for case in mixed} == {"standard", "alternate"}
    assert [replace(case, profile_style="standard") for case in mixed] == standard
