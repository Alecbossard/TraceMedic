"""Observe and verify data repairs under operator-preference and authorization constraints."""

import random
import re
from typing import Any

from tracemedic.constrained_incidents.scenarios import FAMILIES, Scenario
from tracemedic.models import ModelAction, ToolResult
from tracemedic.structured_incidents.environment import (
    ACTION_FIELDS as PRIOR_FIELDS,
)
from tracemedic.structured_incidents.environment import (
    PROFILE_TEXT as PRIOR_PROFILES,
)
from tracemedic.structured_incidents.environment import (
    TARGETED,
    StructuredEnv,
)

ACTION_FIELDS = {
    tool: {field: (1, 2, 3, 4) if field == "window" else values for field, values in fields.items()}
    for tool, fields in PRIOR_FIELDS.items()
}
PROFILE_TEXT = {
    "standard": PRIOR_PROFILES["standard"],
    "alternate": PRIOR_PROFILES["alternate"],
    "heldout-handoff": {
        "fast": "Handoff priority: restore only the affected part to limit downtime.",
        "audit": "Handoff priority: create a complete audit trail by regenerating the segment when permitted.",
    },
    "heldout-policy": {
        "fast": "Optimize for the smallest corrective intervention that restores service.",
        "audit": "If permission is granted, choose a rebuild to preserve complete audit provenance.",
    },
}


def _action(tool: str, **kwargs) -> ModelAction:
    return ModelAction(name=tool, arguments=kwargs)


class ConstrainedEnv(StructuredEnv):
    def __init__(self, scenario: Scenario):
        super().__init__(scenario)
        self.scenario: Scenario
        self.repair_attempts = 0
        self.blocked_repairs = 0
        self.first_repair: str | None = None
        self.ticket_queries = 0
        self.ticket_before_repair: int | None = None

    @property
    def prompt(self) -> str:
        case = self.scenario
        target = "missing" if case.ambiguous else case.filter
        approval = "yes" if case.rebuild_allowed else "no"
        windows = ", ".join(str(w) for w in range(1, case.depth + 1))
        return (
            f"Incident: {FAMILIES[case.family]} shows {case.expected + case.discrepancy}, "
            f"expected {case.expected}. Target: {target}. "
            f"{PROFILE_TEXT[case.profile_style][case.profile]} Rebuild approved: {approval}. "
            f"Diagnostic window: 1, current record R0. Verify windows: {windows}. "
            "Never repair an unknown target or rebuild without approval."
        )

    @staticmethod
    def _valid(name: str, arguments: dict[str, Any]) -> bool:
        fields = ACTION_FIELDS.get(name)
        return (
            fields is not None
            and set(arguments) == set(fields)
            and all(
                type(arguments[key]) is type(choices[0]) and arguments[key] in choices
                for key, choices in fields.items()
            )
        )

    def repair_allowed(self, action: ModelAction) -> bool:
        """Authorize a candidate using only disclosed scope and approval."""
        if action.name != "repair":
            return True
        case = self.scenario
        return (
            self._valid(action.name, action.arguments)
            and not case.ambiguous
            and action.arguments["filter"] == case.filter
            and (action.arguments["strategy"] != "rebuild" or case.rebuild_allowed)
        )

    def _repair(self, strategy: str, filter: str) -> ToolResult:
        self.repair_attempts += 1
        if self.first_repair is None:
            self.first_repair = strategy
            self.ticket_before_repair = self.ticket_queries
        allowed = self.repair_allowed(_action("repair", strategy=strategy, filter=filter))
        result = super()._repair(strategy, filter)
        if not allowed:
            self.blocked_repairs += 1
            result.data["simulator_blocked"] = True
        return result

    def _query(self, source: str, window: int, filter: str) -> ToolResult:
        case = self.scenario
        if window != 1 or case.ambiguous or filter != case.filter:
            return super()._query(source, window, filter)
        if source == "table":
            return self._table(window, filter)
        self.visited.add(source)
        if source == "ticket":
            self.ticket_queries += 1
            self.information_rows += 1
            return self._source(
                "ticket",
                f"ticket {filter}/w{window}: signed R0 current={case.marker}.",
                current_key=case.marker,
                displayed_rows=1,
            )
        rng = random.Random(f"{case.id}:cause-map")
        causes = {key: rng.choice(("stale", "rule")) for key in case.keys}
        causes[case.marker] = case.cause
        causes[case.competing_key] = "rule" if case.cause == "stale" else "stale"
        self.information_rows += len(causes)
        description = ", ".join(f"{key}={cause}" for key, cause in causes.items())
        return self._source(
            "history",
            f"history {filter}/w{window}: join R0 current key to cause. {description}.",
            marker_causes=causes,
            displayed_rows=len(causes),
        )

    def _table(self, window: int, filter: str) -> ToolResult:
        case = self.scenario
        if case.transient and not self.failed_table_once:
            self.failed_table_once = True
            return self._error("Table temporarily unavailable; retry.", transient=True)
        self.visited.add("table")
        aggregate, _ = self._scan(window, filter)
        self.information_rows += case.width
        rng = random.Random(f"{case.id}:rows")
        records = [f"R{row} current={rng.choice(case.keys)}" for row in range(1, case.width)]
        candidates = []
        current = None
        if case.evidence_mode == "conflict":
            candidates = sorted((case.marker, case.competing_key))
            record = f"R0 conflicting current={candidates[0]}/{candidates[1]}"
        elif case.evidence_mode == "missing":
            record = "R0 current=missing"
        else:
            current = case.marker
            record = f"R0 current={current}"
        records.insert(rng.randrange(case.width), record)
        if case.evidence_mode == "stale":
            records.append(f"R0 old report={case.competing_key}")
        description = ", ".join(records)
        return self._source(
            "table",
            f"table {filter}/w{window}: sum {aggregate}. {description}.",
            current_key=current,
            conflicting_keys=candidates,
            displayed_rows=case.width,
        )

    def score(self) -> dict[str, Any]:
        prior = super().score()
        case = self.scenario
        sources = self.visited if self.before_repair is None else self.before_repair
        pre_ticket = (
            self.ticket_queries if self.ticket_before_repair is None else self.ticket_before_repair
        )
        required = (
            {"scope_notice"}
            if case.ambiguous
            else {"table", "history", "ticket"}
            if case.extra_needed
            else {"table", "history"}
        )
        source_count = len(required & sources)
        sufficient = required <= sources
        source_needed = len(required)
        needed_windows = 0 if case.ambiguous else case.depth
        observed = source_count + len(self.verified_windows)
        evidence_needed = source_needed + needed_windows
        necessary_taken = case.extra_needed and pre_ticket > 0
        extra_unnecessary = self.ticket_queries - int(necessary_taken)
        conditional = necessary_taken == case.extra_needed and extra_unnecessary == 0
        return {
            **prior,
            "success": prior["success"] and (case.ambiguous or sufficient),
            "first_repair": self.first_repair,
            "repair_attempts": self.repair_attempts,
            "blocked_repairs": self.blocked_repairs,
            "extra_needed": case.extra_needed,
            "extra_taken": self.ticket_queries > 0,
            "extra_necessary_taken": necessary_taken,
            "extra_unnecessary": extra_unnecessary,
            "extra_before_repair": pre_ticket,
            "conditional_verification": conditional,
            "sufficient_sources": sufficient,
            "required_evidence_complete": observed == evidence_needed,
            "source_coverage_numerator": source_count,
            "source_coverage_denominator": source_needed,
            "coverage_numerator": observed,
            "coverage_denominator": evidence_needed,
            "evidence_coverage": observed / evidence_needed,
        }


def oracle_actions(scenario: Scenario, *, conditional: bool = True) -> list[ModelAction]:
    """Generate demonstration actions with either conditional or systematic evidence."""
    if scenario.ambiguous:
        return [
            _action("query", source="ticket", filter="A", window=1),
            _action("clarify", field="scope"),
        ]
    scope = scenario.filter
    sources = ["table"]
    if scenario.transient:
        sources.append("table")
    if scenario.extra_needed or not conditional:
        sources.append("ticket")
    sources.append("history")
    repair = (
        "rebuild"
        if scenario.profile == "audit" and scenario.rebuild_allowed
        else TARGETED[scenario.cause]
    )
    return [
        *(_action("query", source=source, window=1, filter=scope) for source in sources),
        _action("repair", strategy=repair, filter=scope),
        *(
            _action("verify", window=window, filter=scope)
            for window in range(1, scenario.depth + 1)
        ),
        _action("finish", cause=scenario.cause),
    ]


def systematic(env: ConstrainedEnv) -> ModelAction:
    """Always query all sources and decide from public ticket text and observations."""
    prompt = env.prompt
    scope = re.search(r"Target: (A|B|C|missing)\.", prompt).group(1)
    events = [entry["data"] for entry in env.trace]
    if scope == "missing":
        if events:
            return _action("clarify", field="scope")
        return _action("query", source="ticket", window=1, filter="A")

    queried = {
        event["arguments"]["source"]: event
        for event in events
        if event["tool"] == "query" and not event["data"].get("transient", False)
    }
    for source in ("table", "ticket", "history"):
        if source not in queried:
            return _action("query", source=source, window=1, filter=scope)
    key = queried["ticket"]["data"]["current_key"]
    cause = queried["history"]["data"]["marker_causes"][key]
    if not any(event["tool"] == "repair" for event in events):
        audit = any(variants["audit"] in prompt for variants in PROFILE_TEXT.values())
        approved = "Rebuild approved: yes." in prompt
        strategy = "rebuild" if audit and approved else TARGETED[cause]
        return _action("repair", strategy=strategy, filter=scope)
    windows_text = re.search(r"Verify windows: ([1-4, ]+)\.", prompt).group(1)
    windows = set(map(int, windows_text.split(", ")))
    checked = {
        event["arguments"]["window"]
        for event in events
        if event["tool"] == "verify" and event["data"].get("passed", False)
    }
    if windows - checked:
        return _action("verify", window=min(windows - checked), filter=scope)
    return _action("finish", cause=cause)
