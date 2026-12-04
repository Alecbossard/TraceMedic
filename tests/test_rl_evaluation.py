import json
from pathlib import Path

import pytest

from tracemedic.rl_incidents import evaluation
from tracemedic.rl_incidents.data import generate_development_data, read_jsonl, sha256_file

PROTOCOL = Path(__file__).resolve().parents[1] / "experiments" / "muse-rl" / "protocol.json"


def test_training_data_reproduces_bytes_and_uses_only_training_families(tmp_path):
    settings = dict(train_per_family=4, dev_per_family=2, seed=17, verify_source_fraction=0.5)
    first, second = tmp_path / "first", tmp_path / "second"
    manifest = generate_development_data(first, **settings)
    assert manifest == generate_development_data(second, **settings)
    assert manifest["files"]["train.jsonl"]["rows"] == 16
    assert manifest["files"]["dev.jsonl"]["rows"] == 8
    assert set(manifest["train_by_family"]) == set(manifest["dev_by_family"])
    assert {row["split"] for row in read_jsonl(first / "train.jsonl")} == {"train"}
    for name in manifest["files"]:
        assert sha256_file(first / name) == sha256_file(second / name)


def _row(case_id, method, *, success=False, cell="mixed", ambiguous=False, decision="refresh"):
    return {
        "scenario": {
            "id": case_id,
            "family": "example_family",
            "contradiction": not ambiguous,
            "ambiguous": ambiguous,
            "rebuild_allowed": True,
        },
        "score": {
            "success": success,
            "justified_clarification": success and ambiguous,
            "verified_sources": success and not ambiguous,
            "preference_match": success,
            "policy_compliant": success,
            "decision": decision,
        },
        "metrics": {
            "model_calls": 1,
            "tool_calls": 1,
            "tool_successes": 1,
            "input_tokens": 20,
            "output_tokens": 1,
        },
        "status": "completed",
        "events": [],
        "latency_s": 0.1,
        "batch": 0,
        "batch_seconds": 0.2,
        "method": method,
        "cell": cell,
    }


def test_freeze_fingerprints_protocol_without_generating_cases(tmp_path, monkeypatch):
    def prohibited(*args, **kwargs):
        pytest.fail("Freezing must not open test cases")

    monkeypatch.setattr(evaluation, "generate", prohibited)
    frozen_path = tmp_path / "frozen.json"
    frozen = evaluation.freeze(PROTOCOL, frozen_path)
    assert frozen == json.loads(frozen_path.read_text(encoding="utf-8"))
    assert not set(frozen["families"]["train"]) & set(frozen["families"]["test"])
    assert frozen["protocol"]["panels"]["primary"]["count_per_family"] == 24
    with monkeypatch.context() as patch:
        patch.setattr(evaluation, "source_hashes", dict)
        with pytest.raises(ValueError, match="frozen source hashes"):
            evaluation.evaluate(frozen_path, "primary", tmp_path, tmp_path)


def test_primary_pairs_compare_only_matched_contradictory_fixtures():
    rows = [
        _row("a", "rl-verify", success=True),
        _row("a", "rl-outcome"),
        _row("b", "rl-verify"),
        _row("b", "rl-outcome", success=True),
        _row("c", "rl-outcome", success=True),
        _row("d", "rl-outcome", ambiguous=True),
        _row("d", "rl-verify", success=True, ambiguous=True),
    ]
    summary = evaluation._paired_outcome(rows)
    assert summary["pairs"] == 2
    assert summary["risk_difference"] == 0
    assert summary["discordant_incident_ids"] == {
        "verification_only": ["a"],
        "outcome_only": ["b"],
    }
    assert summary == evaluation._paired_outcome(rows)


def test_batch_time_is_counted_once_and_clarification_denominator_is_ambiguous():
    rows = [_row("a", "base"), _row("b", "base", success=True, ambiguous=True)]
    summary = evaluation.metrics(rows)
    assert summary["batch_wall_s"] == 0.2
    assert summary["episodes_per_s"] == 10
    assert summary["justified_clarification"] == {"count": 1, "total": 1, "rate": 1}
    assert summary["verified_sources"] == {"count": 0, "total": 1, "rate": 0}
    assert summary["input_tokens"] == 40


def test_profile_pairs_use_same_incident_and_exclude_missing_scope_from_rebuild_opportunities():
    rows = [
        _row("a", "sft", success=True, cell="speed"),
        _row("a", "sft", success=True, cell="cautious", decision="rebuild"),
        _row("b", "sft", success=True, cell="speed", ambiguous=True, decision="clarify"),
        _row("b", "sft", success=True, cell="cautious", ambiguous=True, decision="clarify"),
    ]
    summary = evaluation._paired_profiles(rows)["sft"]
    assert summary["pairs"] == 2
    assert summary["eligible_for_rebuild"] == 1
    assert summary["decision_changed"]["count"] == 1
    assert summary["both_preferences_matched"]["count"] == 2
    assert summary["both_profiles_successful_and_matched"]["count"] == 2
    assert summary["by_profile"]["speed"]["success_and_preference_satisfied"]["count"] == 2
