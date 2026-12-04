from dataclasses import asdict, replace
from pathlib import Path

import pytest

from tracemedic.rl_incidents.data import sha256_file, write_json
from tracemedic.structured_incidents import evaluation
from tracemedic.structured_incidents.data import generate_data, load_data
from tracemedic.structured_incidents.environment import StructuredEnv
from tracemedic.structured_incidents.scenarios import SPLIT_FAMILIES, Scenario, generate


def test_development_generation_is_deterministic_and_oracles_replay(tmp_path):
    options = dict(train_per_family=6, dev_per_family=3, seed=811, verify_source_fraction=0.5)
    a, b = tmp_path / "a", tmp_path / "b"
    manifest = generate_data(a, **options)
    assert generate_data(b, **options) == manifest
    for name in manifest["files"]:
        assert (a / name).read_bytes() == (b / name).read_bytes()
    rows = {r["id"]: Scenario(**r) for r in load_data(a, "train.jsonl")}
    assert {row.depth for row in rows.values()} == {2, 3}
    assert {row.profile for row in rows.values()} == {"fast", "audit"}
    assert {row.family for row in rows.values()}.isdisjoint(SPLIT_FAMILIES["test"])
    for demo in load_data(a, "demonstrations.jsonl"):
        env = StructuredEnv(rows[demo["incident_id"]])
        for call in demo["actions"]:
            env.step(call["name"], call["arguments"])
        assert env.score()["success"], demo["incident_id"]
    (a / "train.jsonl").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="differs from its manifest"):
        load_data(a, "train.jsonl")


def test_freeze_binds_configurations_without_drawing_cases(tmp_path, monkeypatch):
    def opening_reserved_cases(*args, **kwargs):
        pytest.fail("Freeze opened cases")

    monkeypatch.setattr(evaluation, "generate", opening_reserved_cases)
    monkeypatch.setattr(evaluation, "source_hashes", lambda: {"policy.py": "zero"})
    protocol = evaluation._read(Path("experiments/muse-rl-structured/protocol.json"))
    path = tmp_path / "protocol.json"
    write_json(path, protocol)
    for name in protocol["training_configs"].values():
        write_json(tmp_path / name, {"seed": 123})
    output = tmp_path / "frozen.json"
    manifest = evaluation.freeze(path, output)
    assert manifest["training_config_sha256"]["rl"] == sha256_file(tmp_path / "rl.json")
    assert set(manifest["families"]["test"]).isdisjoint(manifest["families"]["train"])
    write_json(tmp_path / "rl.json", {"seed": 789})
    with pytest.raises(FileExistsError, match="different frozen protocol"):
        evaluation.freeze(path, output)


def test_systematic_reference_uses_turn_budget_and_records_failures_and_retries():
    case = generate("dev", 1, 202, stress="transient", depth=3)[0]
    completed = evaluation._rule_record(case, 12)
    limited = evaluation._rule_record(case, 3)
    assert completed["score"]["success"]
    assert completed["score"]["verification_windows"] == 3
    assert completed["metrics"]["tool_successes"] == completed["metrics"]["tool_calls"] - 1
    assert completed["metrics"]["model_calls"] == 0
    assert limited["status"] == "turn_limit"
    assert not limited["score"]["success"]


def test_metrics_deduplicate_batch_wall_time_and_measure_consumed_information():
    cases = generate("dev", 1, 205, stress="clean", width=4)[:2]
    rows = []
    for case in cases:
        row = evaluation._rule_record(case, 12)
        rows.append(
            {
                **row,
                "scenario": asdict(case),
                "cell": "clean",
                "batch": 0,
                "batch_seconds": 2.0,
                "gpu_memory": {"peak_allocated_bytes": 1000, "peak_reserved_bytes": 1200},
            }
        )
    summary = evaluation.metrics(rows)
    assert summary["success"]["count"] == 2
    assert summary["episodes_per_s"] == 1
    assert summary["batch_wall_s"] == 2.0
    assert summary["information_rows_returned"] >= 8
    assert summary["gpu_peak_allocated_bytes"] == 1000


def test_profile_pairs_control_changes_only_profile():
    fast = generate("dev", 1, 9, profile="fast", approval="allowed", stress="incomplete")[0]
    audit = replace(fast, profile="audit")
    left = evaluation._rule_record(fast, 12)
    right = evaluation._rule_record(audit, 12)
    rows = [
        {"cell": "fast", "scenario": asdict(fast), **left},
        {"cell": "audit", "scenario": asdict(audit), **right},
    ]
    summary = evaluation._profile_pairs(rows, ("fast", "audit"))
    assert summary["pairs"] == 1
    assert summary["expected_to_change"]["count"] == 1
    assert summary["both_follow_common_rules"]["count"] == 1
    rows[1]["scenario"]["filter"] = "D"
    with pytest.raises(ValueError, match="differs in more than its profile"):
        evaluation._profile_pairs(rows, ("fast", "audit"))


def test_paired_effect_tracks_discordant_success_and_stratification():
    cases = generate("dev", 1, 302, stress="contradictory")[:2]
    rows = [
        {
            "cell": "mixed",
            "scenario": asdict(case),
            "method": method,
            "score": {"success": method == "bonus" or index == 0},
        }
        for index, case in enumerate(cases)
        for method in ("outcome", "bonus")
    ]
    summary = evaluation._pair_effect(rows, ["outcome", "bonus"], evaluation._challenging)
    assert summary["pairs"] == 2
    assert summary["risk_difference"] == 0.5
    assert summary["bonus_only"] == 1
    assert set(summary["by_family"]) == {case.family for case in cases}
