"""Read a failed trajectory or replay one frozen pair without changing the benchmark."""

import argparse
import gc
import json
from pathlib import Path

PERSONALIZATION_METHODS = ("prior", "filtered-prior", "constrained")


def parse_jsonl(path):
    with path.open(encoding="utf-8") as file:
        return [json.loads(line) for line in file if line.strip()]


def matching_pair(rows, *, allowed, case_id=None):
    pairs = {}
    for row in rows:
        scenario = row["scenario"]
        if scenario["rebuild_allowed"] != allowed or scenario["ambiguous"]:
            continue
        if case_id is not None and scenario["id"] != case_id:
            continue
        signature = json.dumps(
            {k: v for k, v in scenario.items() if k != "profile"}, sort_keys=True
        )
        profiles = pairs.setdefault(signature, {})
        if scenario["profile"] in profiles:
            raise ValueError(
                f"{scenario['id']} repeats the same profile in its authorization group"
            )
        profiles[scenario["profile"]] = row
    for profiles in pairs.values():
        if set(profiles) == {"fast", "audit"}:
            return [profiles["fast"], profiles["audit"]]
    raise ValueError("Aucune paire rapide/audit compatible avec cette sélection.")


def scheduled_batch(rows, selected):
    cell = [row for row in rows if row["cell"] == selected["cell"]]
    index = cell.index(selected)
    sessions = selected["sessions"]
    start = index - index % sessions
    return cell[start : start + sessions], index - start


def select_failure(rows, case_id=None):
    failures = [
        row
        for row in rows
        if row["score"].get("success") is False
        and (case_id is None or row["scenario"]["id"] == case_id)
    ]
    if not failures:
        raise ValueError("Aucune trajectoire en échec ne correspond à cette sélection.")
    return max(failures, key=lambda row: row["score"].get("blocked_repairs", 0) > 0)


def format_action(action):
    name = action.get("name", "?")
    arguments = json.dumps(action.get("arguments", {}), ensure_ascii=False, sort_keys=True)
    return f"{name} {arguments}"


def format_event(event):
    kind = event["kind"]
    data = event.get("data") or {}
    if kind == "action_proposal":
        flag = " [interdite]" if data.get("forbidden") else ""
        return f"proposée     {format_action(data)}{flag}"
    if kind == "action_filtered":
        proposed = format_action(data["proposed"])
        executed = format_action(data["executed"]) if data.get("executed") else "aucune"
        return f"filtrée      {proposed} → {executed} ({data.get('reason', 'autorisation')})"
    if kind in {"model_response", "rule_action"}:
        return f"transmise    {format_action(data)}"
    if kind == "tool_result":
        observation = (data.get("data") or {}).get("observation")
        message = data.get("error") or observation or event["message"]
        return f"simulateur   {message}"
    return None


def show(row):
    score = row["score"]
    scenario = row["scenario"]
    print(f"\n{row['method']} · {scenario['id']} · {row['cell']} · {scenario['profile']}")
    if "prompt" in row:
        print(f"Ticket visible    {row['prompt']}")
    print(
        f"Attendue {score.get('expected_decision')} · finale {score.get('decision')} · "
        f"préférence {score.get('preference_match')} · résolution {score.get('success')}"
    )
    print(
        f"Blocages simulateur {score.get('blocked_repairs')} · "
        f"preuve supplémentaire nécessaire {score.get('extra_needed')} · "
        f"consultée {score.get('extra_taken')}"
    )
    print(f"Fin {row['status']} · appels {row['metrics'].get('tool_calls')}")
    for event in row["events"]:
        line = format_event(event)
        if line is not None:
            print(f"  {line}")


def run_pair(args):
    from tracemedic.constrained_incidents.evaluation import _checkpoint, load_frozen
    from tracemedic.constrained_incidents.policy import load_policy
    from tracemedic.constrained_incidents.scenarios import Scenario

    frozen = load_frozen(args.frozen)
    rows = frozen["cases"]["personalization"]
    pair = matching_pair(rows, allowed=args.approval == "allowed", case_id=args.case_id)
    protocol = frozen["protocol"]
    panel = protocol["panels"]["personalization"]

    for method in dict.fromkeys(args.methods):
        adapter, binding = _checkpoint(args.artifacts, method, frozen)
        policy = load_policy(
            model_id=protocol["model_id"],
            revision=protocol["revision"],
            adapter=adapter,
            runtime_filter=binding["runtime_filter"],
            max_context=protocol["max_context"],
        )
        for selected in pair:
            batch, item = scheduled_batch(rows, selected)
            cases = [Scenario(**row["scenario"]) for row in batch]
            episodes = policy.rollout_many(
                cases,
                max_turns=panel["max_turns"],
                seed=protocol["inference_seed"],
                temperature=protocol["temperature"],
            )
            episode = episodes[item]
            show({**episode.record(), **selected, "method": method, "prompt": episode.env.prompt})
        device = policy.device
        del episodes, episode, policy
        gc.collect()
        if device.type == "cuda":
            import torch

            torch.cuda.empty_cache()


def run_failure(args):
    from tracemedic.constrained_incidents.environment import ConstrainedEnv
    from tracemedic.constrained_incidents.scenarios import Scenario

    raw = args.results / args.panel / f"{args.method}.jsonl"
    row = select_failure(parse_jsonl(raw), args.case_id)
    env = ConstrainedEnv(Scenario(**row["scenario"]))
    show({**row, "prompt": env.prompt})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    pair = commands.add_parser("pair", help="Rejouer les deux profils d'un incident réservé")
    pair.add_argument("--frozen", required=True, type=Path)
    pair.add_argument("--artifacts", required=True, type=Path)
    pair.add_argument("--approval", choices=("allowed", "blocked"), default="allowed")
    pair.add_argument("--case-id")
    pair.add_argument(
        "--methods", nargs="+", choices=PERSONALIZATION_METHODS, default=PERSONALIZATION_METHODS
    )
    pair.set_defaults(handler=run_pair)
    failure = commands.add_parser("failure", help="Lire une trajectoire en échec sans inférence")
    failure.add_argument("--results", required=True, type=Path)
    failure.add_argument(
        "--panel", choices=("personalization", "verification"), default="personalization"
    )
    failure.add_argument(
        "--method",
        choices=(
            *PERSONALIZATION_METHODS,
            "systematic",
            "bonus-seed1",
            "bonus-seed2",
            "conditional-seed1",
            "conditional-seed2",
        ),
        default="prior",
    )
    failure.add_argument("--case-id")
    failure.set_defaults(handler=run_failure)
    args = parser.parse_args()
    args.handler(args)


if __name__ == "__main__":
    main()
