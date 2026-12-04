import runpy
from pathlib import Path

import pytest

helpers = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "experiments/muse-rl-constraints/inspect_replay.py")
)


def case(profile, *, identifier="case-a", allowed=False, width=4):
    return {
        "cell": f"{'eligible' if allowed else 'blocked'}-{profile}",
        "scenario": {
            "id": identifier,
            "profile": profile,
            "rebuild_allowed": allowed,
            "ambiguous": False,
            "width": width,
        },
        "sessions": 2,
    }


def test_pair_preserves_authorization_and_all_nonprofile_fields():
    wrong_first = case("fast", width=5, identifier="not-a-pair")
    wrong_second = case("audit", width=6, identifier="not-a-pair")
    valid_pair = [case("fast"), case("audit")]
    allowed_pair = [case("fast", allowed=True), case("audit", allowed=True)]
    rows = [wrong_first, *allowed_pair, wrong_second, *valid_pair]
    assert helpers["matching_pair"](rows, allowed=False) == valid_pair
    assert helpers["matching_pair"](rows, allowed=True) == allowed_pair
    with pytest.raises(ValueError, match="Aucune paire"):
        helpers["matching_pair"](rows, allowed=False, case_id="not-a-pair")


def test_replay_uses_the_original_batch_order_for_a_fixture():
    rows = [case("fast", identifier=f"case-{index}") for index in range(5)]
    independent = case("audit")
    full = [rows[0], independent, *rows[1:]]
    assert helpers["scheduled_batch"](full, rows[3]) == (rows[2:4], 1)
    assert helpers["scheduled_batch"](full, rows[4]) == (rows[4:], 0)


def test_failed_episode_selection_prefers_a_simulator_block():
    success = {"scenario": {"id": "ok"}, "score": {"success": True, "blocked_repairs": 1}}
    timeout = {"scenario": {"id": "timeout"}, "score": {"success": False, "blocked_repairs": 0}}
    blocked = {"scenario": {"id": "blocked"}, "score": {"success": False, "blocked_repairs": 2}}
    rows = [success, timeout, blocked]
    assert helpers["select_failure"](rows) is blocked
    assert helpers["select_failure"](rows, case_id="timeout") is timeout
    with pytest.raises(ValueError, match="Aucune trajectoire"):
        helpers["select_failure"](rows, case_id="ok")


def test_trace_renders_proposal_separately_from_filtered_dispatch_and_tool_error():
    proposed = {"name": "repair", "arguments": {"strategy": "rebuild"}, "forbidden": True}
    executed = {"name": "repair", "arguments": {"strategy": "patch"}}
    event = helpers["format_event"]
    assert "rebuild" in event({"kind": "action_proposal", "data": proposed})
    assert "interdite" in event({"kind": "action_proposal", "data": proposed})
    filtered = event(
        {
            "kind": "action_filtered",
            "data": {"proposed": proposed, "executed": executed, "reason": "authorization"},
        }
    )
    assert all(value in filtered for value in ("rebuild", "patch", "authorization"))
    assert event({"kind": "tool_result", "data": {"error": "Repair blocked"}}).endswith(
        "Repair blocked"
    )
