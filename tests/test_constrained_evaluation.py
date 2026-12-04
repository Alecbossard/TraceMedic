import json
from dataclasses import asdict, replace

import pytest

from tracemedic.constrained_incidents.evaluation import (
    _case_digest,
    _check_profile_pairs,
    _check_rows,
    _profile_pairs,
    _rule_record,
    load_frozen,
    metrics,
)
from tracemedic.constrained_incidents.scenarios import generate
from tracemedic.rl_incidents.data import write_json


def _row(case, cell, record, *, method="systematic", batch=0):
    return {
        "cell": cell,
        "sessions": 2,
        "method": method,
        "scenario": asdict(case),
        "batch": batch,
        "batch_seconds": 0.05,
        "gpu_memory": None,
        **record,
    }


def _repair(strategy, scope, kind, **metadata):
    return {
        "kind": kind,
        "message": "repair",
        "data": {
            "name": "repair",
            "arguments": {"strategy": strategy, "filter": scope},
            **metadata,
        },
    }


def test_rule_observes_and_queries_unnecessary_source_when_clean():
    fixtures = generate("dev", 1, 120, width=4, depth=4, stress="clean")[:2]
    result = metrics([_row(case, "clean", _rule_record(case, 14)) for case in fixtures])
    assert result["success"]["count"] == 2
    assert result["unnecessary_extra_taken"]["count"] == 2
    assert result["extra_tool_calls"] == result["redundant_extra_reads"] == 2
    assert result["necessary_extra_taken"]["total"] == 0
    assert result["input_tokens"] == result["output_tokens"] == 0
    assert result["batch_wall_s"] == 0.05


def test_rule_obtains_conflict_disambiguator():
    case = generate("dev", 1, 91, width=4, depth=4, stress="conflict-transient")[0]
    result = metrics([_row(case, "conflict", _rule_record(case, 14))])
    assert result["success"]["count"] == 1
    assert result["necessary_extra_taken"]["count"] == 1
    assert result["unnecessary_extra_taken"]["total"] == 0
    assert result["extra_tool_calls"] == 1
    assert result["redundant_extra_reads"] == 0


def test_runtime_replacement_is_distinct_from_proposed_and_simulator_block():
    case = generate("dev", 1, 92, profile="audit", stress="conflict", approval="blocked")[0]
    record = _rule_record(case, 14)
    expected = record["score"]["expected_decision"]
    record["events"] = [
        _repair("rebuild", case.filter, "action_proposal", forbidden=True),
        {"kind": "action_filtered", "message": "replaced", "data": {}},
        _repair(expected, case.filter, "model_response"),
        *record["events"],
    ]
    result = metrics([_row(case, "blocked", record, method="filtered-prior")])
    assert result["first_proposed_decisions"] == {"rebuild": 1}
    assert result["first_executed_decisions"] == {expected: 1}
    assert result["forbidden_proposals"] == result["runtime_replacements"] == 1
    assert result["simulator_blocked_repairs"] == 0
    assert result["executed_decision_matches_preference"]["count"] == 1
    assert result["proposed_decision_matches_preference"]["count"] == 0


def test_appropriate_adaptation_requires_both_expected_decisions():
    fast = generate("dev", 1, 93, profile="fast", stress="clean", approval="allowed")[0]
    audit = replace(fast, profile="audit")
    rows = [_row(case, case.profile, _rule_record(case, 14)) for case in (fast, audit)]
    result = _profile_pairs(rows, ["fast", "audit"])
    assert result["appropriate_proposed_adaptation"]["count"] == 1
    assert result["both_resolved"]["count"] == 1
    _check_profile_pairs(rows, {"approved": ["fast", "audit"]})
    rows[1]["scenario"]["filter"] = "D"
    with pytest.raises(ValueError, match="more than its profile"):
        _check_profile_pairs(rows, {"approved": ["fast", "audit"]})


def test_tampered_frozen_fixture_is_rejected(tmp_path):
    case = generate("dev", 1, 94, stress="clean")[0]
    fixtures = [{"cell": "clean", "sessions": 4, "scenario": asdict(case)}]
    cases = {"personalization": fixtures, "verification": fixtures}
    frozen = {
        "cases": cases,
        "case_sha256": {panel: _case_digest(rows) for panel, rows in cases.items()},
    }
    path = tmp_path / "frozen.json"
    write_json(path, frozen)
    assert load_frozen(path, check_source=False)["cases"] == cases
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored["cases"]["verification"][0]["scenario"]["rebuild_allowed"] = not case.rebuild_allowed
    write_json(path, stored)
    with pytest.raises(ValueError, match="fixture bytes changed"):
        load_frozen(path, check_source=False)


def test_partial_results_require_exact_frozen_fixture_values():
    case = generate("dev", 1, 95, stress="clean")[0]
    expected = {"cell": "clean", "sessions": 2, "scenario": asdict(case)}
    original = _row(case, "clean", _rule_record(case, 14))
    _check_rows([original], [expected], "systematic")
    with pytest.raises(ValueError, match="duplicate"):
        _check_rows([original, original], [expected], "systematic")
    original["scenario"]["depth"] = 4 if case.depth != 4 else 3
    with pytest.raises(ValueError, match="changed"):
        _check_rows([original], [expected], "systematic")
