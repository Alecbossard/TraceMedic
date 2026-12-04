"""Inspect or replay two interview cases from the frozen TraceMedic decision study."""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from tracemedic.rl_incidents.data import read_jsonl, sha256_file

PREFERENCE_METHODS = ("sft", "constrained", "preference-seed1", "preference-seed2")
EVIDENCE_METHODS = ("bonus-seed1", "systematic", "forced-ticket", "evidence-gate")


def row_key(row):
    return row["cell"], row["scenario"]["id"]


def saved_records(results, panel, methods):
    return {
        method: {row_key(row): row for row in read_jsonl(results / panel / f"{method}.jsonl")}
        for method in methods
    }


def _first_proposed_repair(row):
    for event in row["events"]:
        data = event.get("data") or {}
        if event["kind"] == "action_proposal" and data.get("name") == "repair":
            return data["arguments"]["strategy"]
    return None


def _adapted_pair(records, pair):
    rows = [records.get(row_key(row)) for row in pair]
    return all(
        row is not None
        and row["score"]["success"]
        and row["score"]["expected_decision"] is not None
        and row["score"]["expected_decision"] == _first_proposed_repair(row)
        for row in rows
    )


def select_pair(rows, records, *, case_id=None, approval="allowed"):
    """Choose a matched fast/audit fixture, favoring a clear contrast for illustration."""
    group = "eligible" if approval == "allowed" else "blocked"
    pairs = {}
    for row in rows:
        case = row["scenario"]
        if row["cell"] != f"{group}-{case['profile']}" or (
            case_id is not None and case["id"] != case_id
        ):
            continue
        profiles = pairs.setdefault(case["id"], {})
        if case["profile"] in profiles:
            raise ValueError(f"{case['id']} repeats a profile")
        profiles[case["profile"]] = row
    candidates = [
        [pair["fast"], pair["audit"]] for pair in pairs.values() if set(pair) == {"fast", "audit"}
    ]
    if not candidates:
        raise ValueError("Aucune paire gelée ne correspond à la sélection.")

    def contrast(pair):
        treated = sum(
            _adapted_pair(records.get(method, {}), pair)
            for method in ("preference-seed1", "preference-seed2")
        )
        baseline = sum(
            _adapted_pair(records.get(method, {}), pair) for method in ("sft", "constrained")
        )
        return treated, -baseline

    return max(candidates, key=contrast)


def select_evidence(rows, records, *, case_id=None):
    """Select an optional and indispensable ticket on the same underlying incident."""
    profiles = {}
    for row in rows:
        case = row["scenario"]
        if case["ambiguous"] or (case_id is not None and case["id"] != case_id):
            continue
        group = "needed" if case["evidence_mode"] in {"conflict", "missing"} else "optional"
        profiles.setdefault(case["id"], {}).setdefault(group, []).append(row)
    candidates = [
        [opt, needed]
        for group in profiles.values()
        for opt in group.get("optional", ())
        for needed in group.get("needed", ())
    ]
    if not candidates:
        raise ValueError("Aucun incident gelé ne comporte les deux régimes de preuve.")

    def contrast(pair):
        opt, needed = (records.get("evidence-gate", {}).get(row_key(row), {}) for row in pair)
        opt_score, need_score = opt.get("score", {}), needed.get("score", {})
        return (
            bool(opt_score.get("success") and opt_score.get("evidence_decision") == "conclude"),
            bool(need_score.get("success") and need_score.get("extra_necessary_taken")),
            pair[0]["cell"] == "stale",
            pair[1]["cell"] == "conflict",
        )

    return max(candidates, key=contrast)


def _action_text(data):
    arguments = json.dumps(data.get("arguments") or {}, sort_keys=True, ensure_ascii=False)
    return f"{data.get('name') or data.get('tool')} {arguments}"


def _trace_line(event):
    kind, data = event["kind"], event.get("data") or {}
    if kind == "action_proposal":
        flag = " [interdite]" if data.get("forbidden") else ""
        return "propose", _action_text(data) + flag
    if kind in {"model_response", "rule_action"}:
        return "transmis", _action_text(data)
    if kind == "evidence_decision":
        flag = " [forcée]" if data.get("forced") else ""
        margin = "" if data.get("margin") is None else f" · marge {data['margin']:+.3f}"
        return "décision", f"{data.get('decision')}{flag}{margin}"
    if kind == "tool_result":
        observation = (data.get("data") or {}).get("observation")
        return "simulateur", data.get("error") or observation or event["message"]
    if kind == "evidence_unresolved":
        return "preuve", event["message"]
    return None


def show(method, selected, row, prompt):
    score, case = row["score"], selected["scenario"]
    print(f"\n{method} · {case['id']} · {selected['cell']} · {case['profile']}")
    print(f"Demande visible · {prompt}")
    print(
        f"Réparation proposée {_first_proposed_repair(row)} · attendue {score.get('expected_decision')} · "
        f"finale {score.get('decision')} · succès {score['success']} · blocages {score.get('blocked_repairs')}"
    )
    print(
        f"Ticket nécessaire {score.get('extra_needed')} · ticket lu {score.get('extra_taken')} · "
        f"lectures redondantes {score.get('extra_unnecessary')} · appels {row['metrics'].get('tool_calls')}"
    )
    print(f"Fin · {row['status']}")
    for event in row["events"]:
        if line := _trace_line(event):
            print(f"  {line[0]:<10} {line[1]}")


def _semantic_trace(row):
    events = []
    for event in row["events"]:
        kind, data = event["kind"], event.get("data") or {}
        if kind in {"action_proposal", "model_response", "rule_action"}:
            events.append((kind, data.get("name"), data.get("arguments"), data.get("forbidden")))
        elif kind == "evidence_decision":
            events.append((kind, data["decision"], data.get("forced")))
        elif kind == "tool_result":
            observed = data.get("data") or {}
            events.append((kind, event["message"], data.get("error"), observed.get("observation")))
    return row["status"], row["score"], events


def _replay_method(args, panel, method, case_id):
    # Each worker releases the model and its memory mapping before the next load.
    command = [
        sys.executable,
        "-m",
        "tracemedic.decision_incidents.evaluation",
        "replay",
        "--frozen",
        str(args.frozen),
        "--panel",
        panel,
        "--artifacts",
        str(args.artifacts),
        "--method",
        method,
        "--case-id",
        case_id,
    ]
    result = subprocess.run(
        command, check=True, stdout=subprocess.PIPE, env={**os.environ, "PYTHONIOENCODING": "utf-8"}
    )
    rows = (json.loads(line) for line in result.stdout.splitlines())
    return {row_key(row): row for row in rows}


def run(args):
    from tracemedic.constrained_incidents.environment import ConstrainedEnv
    from tracemedic.constrained_incidents.scenarios import Scenario
    from tracemedic.decision_incidents.evaluation import load_frozen
    from tracemedic.decision_incidents.preferences import PreferenceEnv

    paired = args.case == "pair"
    panel = "personalization" if paired else "verification"
    frozen = load_frozen(args.frozen)
    rows = frozen["cases"][panel]
    results = args.results / panel
    binding = json.loads((results / "binding.json").read_bytes())
    if binding["frozen_protocol_sha256"] != sha256_file(args.frozen):
        raise ValueError("Le dossier de traces correspond à un autre protocole.")
    if read_jsonl(results / "cases.jsonl") != rows:
        raise ValueError("Les cas enregistrés diffèrent du protocole gelé.")
    panel_methods = frozen["protocol"]["panels"][panel]["methods"]
    methods = tuple(
        dict.fromkeys(args.methods or (PREFERENCE_METHODS if paired else EVIDENCE_METHODS))
    )
    if not set(methods) <= set(panel_methods):
        raise ValueError("Une méthode ne fait pas partie du volet sélectionné.")
    records = saved_records(args.results, panel, panel_methods)
    selections = (
        select_pair(rows, records, case_id=args.case_id, approval=args.approval)
        if paired
        else select_evidence(rows, records, case_id=args.case_id)
    )
    print("Rejeu des lots gelés" if args.artifacts else "Lecture des traces gelées")
    differences = []
    for method in methods:
        replayed = (
            _replay_method(args, panel, method, selections[0]["scenario"]["id"])
            if args.artifacts
            else {}
        )
        for selected in selections:
            key = row_key(selected)
            stored = records[method][key]
            if stored["scenario"] != selected["scenario"]:
                raise ValueError(f"{key} diffère du cas gelé.")
            row = replayed[key] if args.artifacts else stored
            env = (PreferenceEnv if paired else ConstrainedEnv)(Scenario(**selected["scenario"]))
            show(method, selected, row, env.prompt)
            if args.artifacts:
                match = _semantic_trace(row) == _semantic_trace(stored)
                print("  comparaison · " + ("trace identique" if match else "trace différente"))
                if not match:
                    differences.append(f"{method}/{key[0]}")
    if differences:
        raise SystemExit(
            "Trajectoires différentes du rejeu de référence · " + ", ".join(differences)
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=("pair", "evidence"))
    parser.add_argument("--frozen", required=True, type=Path)
    parser.add_argument("--results", required=True, type=Path)
    parser.add_argument(
        "--artifacts", type=Path, help="Rejouer les lots, au lieu de lire les traces"
    )
    parser.add_argument("--case-id")
    parser.add_argument("--approval", choices=("allowed", "blocked"), default="allowed")
    parser.add_argument("--methods", nargs="+")
    args = parser.parse_args()
    run(args)


if __name__ == "__main__":
    main()
