import argparse
import copy
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from tracemedic.decision_incidents import evaluation as ev
from tracemedic.rl_incidents.data import sha256_file, write_json


@dataclass(frozen=True)
class Case:
    id: str
    family: str
    profile: str
    rebuild_allowed: bool
    evidence_mode: str
    ambiguous: bool = False


def _cases(profile: str, mode: str, allowed: bool, seed: int):
    return [
        Case(f"{seed}-{family}", family, profile, allowed, mode)
        for family in ev.SPLIT_FAMILIES["test"]
    ]


def _fixture_freeze(monkeypatch, tmp_path):
    old = tmp_path / "old.json"
    write_json(old, {"cases": {"old": [{"scenario": {"id": "previous"}}]}})
    settings = tmp_path / "protocol.json"
    write_json(
        settings,
        {
            "schema_version": 1,
            "temperature": 0,
            "previous_frozen": {"path": "old.json", "sha256": sha256_file(old)},
            "training_configs": {},
            "methods": {"reference": {"runner": "rule"}},
            "panels": {
                "personalization": {
                    "methods": ["reference"],
                    "count_per_family": 1,
                    "seed": 2,
                    "sessions": 2,
                    "max_turns": 14,
                    "profile_pairs": {"eligible": ["fast", "audit"]},
                    "cells": {
                        "fast": {"approval": "allowed", "profile": "fast"},
                        "audit": {"approval": "allowed", "profile": "audit"},
                    },
                },
                "verification": {
                    "methods": ["reference"],
                    "count_per_family": 1,
                    "seed": 3,
                    "sessions": 2,
                    "max_turns": 14,
                    "cells": {"redundant": {"stress": "clean"}, "needed": {"stress": "missing"}},
                },
            },
        },
    )
    monkeypatch.setattr(ev, "source_hashes", lambda: {"evaluation.py": "sha"})
    monkeypatch.setattr(
        ev,
        "generate_pairs",
        lambda split, *, approval, count_per_family, seed: [
            SimpleNamespace(fast=fast, audit=audit)
            for fast, audit in zip(
                _cases("fast", "clean", approval == "allowed", seed),
                _cases("audit", "clean", approval == "allowed", seed),
                strict=True,
            )
        ],
    )
    monkeypatch.setattr(
        ev, "generate", lambda split, count, seed, *, stress: _cases("fast", stress, True, seed)
    )
    return old, settings, tmp_path / "frozen.json"


def test_freeze_is_idempotent_and_refuses_tampering(monkeypatch, tmp_path):
    _, settings, output = _fixture_freeze(monkeypatch, tmp_path)
    one = ev.freeze(settings, output)
    assert one == ev.freeze(settings, output) == ev.load_frozen(output)
    assert {row["scenario"]["profile"] for row in one["cases"]["personalization"]} == {
        "fast",
        "audit",
    }
    assert sum(ev._needs_extra(row) for row in one["cases"]["verification"]) == 2

    bad = copy.deepcopy(one)
    bad["cases"]["verification"][0]["scenario"]["family"] = "modified"
    write_json(output, bad)
    with pytest.raises(ValueError, match="changed"):
        ev.load_frozen(output)
    with pytest.raises(FileExistsError, match="already exists"):
        ev.freeze(settings, output)


def test_freeze_preserves_original_protocol(monkeypatch, tmp_path):
    old, settings, output = _fixture_freeze(monkeypatch, tmp_path)
    write_json(old, {"cases": {"old": []}})
    with pytest.raises(ValueError, match="original e6a4450"):
        ev.freeze(settings, output)
    assert not output.exists()


def test_freeze_rejects_reused_fixture_ids(monkeypatch, tmp_path):
    old, settings, output = _fixture_freeze(monkeypatch, tmp_path)
    families = ev.SPLIT_FAMILIES["test"]
    write_json(old, {"cases": {"old": [{"scenario": {"id": f"3-{families[0]}"}}]}})
    protocol = ev._read(settings)
    protocol["previous_frozen"]["sha256"] = sha256_file(old)
    write_json(settings, protocol)
    with pytest.raises(ValueError, match="disjoint"):
        ev.freeze(settings, output)


def test_requested_methods_use_one_process_each(monkeypatch, tmp_path):
    methods = ["first", "second"]
    monkeypatch.setattr(
        ev,
        "load_frozen",
        lambda _: {"protocol": {"panels": {"verification": {"methods": methods}}}},
    )
    monkeypatch.setattr(
        ev, "summarize", lambda *args: {"panel": "verification", "required_complete": True}
    )
    submitted = []
    monkeypatch.setattr(
        ev.subprocess, "run", lambda command, *, check: submitted.append((command, check))
    )
    args = argparse.Namespace(
        frozen=tmp_path / "frozen.json",
        panel="verification",
        artifacts=tmp_path,
        output=tmp_path / "results",
        methods=[],
    )
    ev._evaluate(args)
    assert [cmd[-1] for cmd, check in submitted if check] == methods
    assert all(cmd[2] == "tracemedic.decision_incidents.evaluation" for cmd, _ in submitted)


def test_replay_retains_original_batch_boundaries(monkeypatch):
    cases = [SimpleNamespace(id=str(i)) for i in range(7)]
    protocol = {"panels": {"verification": {"methods": ["reference"]}}}
    monkeypatch.setattr(ev, "load_frozen", lambda _: {"protocol": protocol})
    monkeypatch.setattr(ev, "_schedule", lambda *_: [("clean", 4, cases)])
    monkeypatch.setattr(ev, "checkpoint", lambda *args: (None, {"runner": "rule"}))
    calls = []

    def records(method, policy, runner, batch, cell, sessions, index, panel, protocol):
        calls.append((batch, sessions, index))
        return [{"case": case.id} for case in batch]

    monkeypatch.setattr(ev, "_records", records)
    assert ev.replay(None, "verification", None, "reference", "5") == [{"case": "5"}]
    assert calls == [(cases[4:], 4, 1)]
