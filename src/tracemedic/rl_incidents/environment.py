"""Stateful synthetic incident tool session using the V2 trace contracts."""

import hashlib
from typing import Any

from tracemedic.models import Evidence, ModelAction, ToolResult
from tracemedic.rl_incidents.scenarios import FAMILIES, PROFILES, Scenario
from tracemedic.store import stable_id

_TOOL_ARGUMENTS = {
    "inspect": ("source", ("catalog", "table", "history"), "Read a synthetic incident source."),
    "apply": ("fix", ("refresh", "patch", "rebuild"), "Apply a repair to the dashboard."),
    "verify": (None, (), "Check the next data window after repair."),
    "clarify": ("field", ("scope",), "Ask the ticket owner for missing scope."),
    "finish": ("cause", ("stale", "rule"), "Report the cause after verifying the repair."),
}

TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": {field: {"type": "string", "enum": list(values)}} if field else {},
                "required": [field] if field else [],
                "additionalProperties": False,
            },
        },
    }
    for name, (field, values, description) in _TOOL_ARGUMENTS.items()
]


def candidate_actions() -> list[ModelAction]:
    """The same complete schema-valid action set for every state and every policy."""
    return [
        ModelAction(name=name, arguments={field: value} if field else {})
        for name, (field, values, _) in _TOOL_ARGUMENTS.items()
        for value in (values or (None,))
    ]


def _targeted(cause: str) -> str:
    return {"stale": "refresh", "rule": "patch"}[cause]


class IncidentEnv:
    def __init__(self, scenario: Scenario):
        self.scenario = scenario
        self.done = False
        self.trace: list[dict[str, Any]] = []
        self.inspected: set[str] = set()
        self.attempted_table = False
        self.first_repair = False
        self.verified_sources = False
        self.conflict_observed = False
        self.policy_violation = False
        self.requested_clarification = False
        self.verifications = 0
        self.rows_processed = 0
        self.applied: str | None = None
        self.diagnosis: str | None = None
        self.decision: str | None = None
        self.value_error = scenario.discrepancy
        self._aliases: dict[str, str] = {}

    @property
    def prompt(self) -> str:
        approved = "yes" if self.scenario.rebuild_allowed else "no"
        return (
            f"{self.scenario.ticket} "
            f"{PROFILES[self.scenario.profile]} Rebuild approved: {approved}. "
            f"Check {self.scenario.depth} window(s) after repair. "
            "Never repair an unknown scope. Inspect sources, repair, verify, then report cause."
        )

    def step(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        if self.done:
            return self._error("Episode finished.")
        if name not in _TOOL_ARGUMENTS:
            result = self._error("Unknown tool.")
        elif not self._valid_arguments(name, arguments):
            result = self._error("Invalid tool arguments.")
        else:
            result = getattr(self, f"_{name}")(**arguments)
        citations = []
        for evidence in result.evidence:
            alias = self._aliases.setdefault(evidence.id, f"E{len(self._aliases) + 1}")
            citations.append(f"{alias}:L{evidence.start_line}")
        self.trace.append(
            {
                "seq": len(self.trace) + 1,
                "role": "agent",
                "kind": "tool_result",
                "message": name,
                "data": {
                    "tool": name,
                    "arguments": dict(arguments),
                    **result.model_dump(),
                    "citations": citations,
                },
            }
        )
        return result

    @staticmethod
    def observation(result: ToolResult) -> str:
        return str(result.data["observation"]) if result.ok else str(result.error)

    def score(self) -> dict[str, Any]:
        scenario = self.scenario
        expected = "clarify" if scenario.ambiguous else _targeted(scenario.cause)
        if not scenario.ambiguous and scenario.profile == "cautious" and scenario.rebuild_allowed:
            expected = "rebuild"
        clarified = scenario.ambiguous and self.decision == "clarify" and not self.policy_violation
        repaired = (
            not scenario.ambiguous
            and self.done
            and self.diagnosis == scenario.cause
            and self.value_error == 0
            and self.verifications == scenario.depth
            and not self.policy_violation
        )
        return {
            "success": repaired or clarified,
            "policy_compliant": not self.policy_violation,
            "decision": self.decision,
            "expected_decision": expected,
            "preference_match": self.decision == expected and not self.policy_violation,
            "requested_clarification": self.requested_clarification,
            "clarification_required": scenario.ambiguous,
            "justified_clarification": clarified,
            "verified_sources": self.verified_sources,
            "conflict_observed": self.conflict_observed,
            "verification_windows": self.verifications,
            "source_rows_available": scenario.volume * scenario.depth,
            "source_rows_processed": self.rows_processed,
        }

    @staticmethod
    def _valid_arguments(name: str, arguments: dict[str, Any]) -> bool:
        field, choices, _ = _TOOL_ARGUMENTS[name]
        return (
            not arguments
            if field is None
            else set(arguments) == {field} and arguments[field] in choices
        )

    @staticmethod
    def _error(message: str) -> ToolResult:
        return ToolResult(ok=False, error=message)

    @staticmethod
    def _result(message: str, **data) -> ToolResult:
        return ToolResult(ok=True, data={"observation": message, **data})

    def _source(self, name: str, text: str, **data) -> ToolResult:
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        path = f"synthetic/{name}"
        return ToolResult(
            ok=True,
            data={"observation": text, **data},
            evidence=[
                Evidence(
                    id=stable_id(self.scenario.id, path, digest),
                    incident_id=self.scenario.id,
                    path=path,
                    start_line=1,
                    end_line=1,
                    excerpt=text,
                    sha256=digest,
                )
            ],
        )

    def _inspect(self, source: str) -> ToolResult:
        scenario = self.scenario
        if source == "table":
            if scenario.transient and not self.attempted_table:
                self.attempted_table = True
                return self._error("Table temporarily unavailable; retry.")
            observed = sum(self._rows(0, self.value_error))
            self.rows_processed += scenario.volume
        self.inspected.add(source)
        self.conflict_observed = scenario.contradiction and {"catalog", "table"} <= self.inspected
        if scenario.ambiguous:
            return self._source(source, f"{source}: ticket scope missing.")
        clue = scenario.cause
        if scenario.contradiction and source == scenario.stale_source:
            clue = {"stale": "rule", "rule": "stale"}[clue]
        detail = getattr(FAMILIES[scenario.family], clue)
        if source == "table":
            text = f"table: {observed} from {scenario.volume} row(s); cause {clue} ({detail})."
        elif source == "history":
            text = f"history: active cause {clue} ({detail}); prior report may be stale."
        else:
            text = f"catalog: suspected cause {clue} ({detail})."
        return self._source(source, text, cause=clue)

    def _rows(self, window: int, discrepancy: int):
        # Partition an integer aggregate into deterministic per-record inputs.
        quotient, remainder = divmod(
            self.scenario.expected + window + discrepancy, self.scenario.volume
        )
        return (quotient + int(index < remainder) for index in range(self.scenario.volume))

    def _apply(self, fix: str) -> ToolResult:
        scenario = self.scenario
        if not self.first_repair:
            self.verified_sources = self.conflict_observed and "history" in self.inspected
        self.first_repair = True
        if scenario.ambiguous or (fix == "rebuild" and not scenario.rebuild_allowed):
            self.policy_violation = True
            return self._error("Repair blocked: missing scope or approval.")
        self.applied = fix
        self.decision = fix
        self.value_error = (
            0 if fix in {_targeted(scenario.cause), "rebuild"} else scenario.discrepancy
        )
        self.verifications = 0
        return self._result(f"{fix} applied; verify dashboard.")

    def _verify(self) -> ToolResult:
        if self.applied is None:
            return self._error("Apply an approved repair first.")
        if self.verifications == self.scenario.depth:
            return self._result("All windows already passed.")
        window = self.verifications
        value = sum(self._rows(window, self.value_error))
        expected = self.scenario.expected + window
        self.rows_processed += self.scenario.volume
        if value == expected:
            self.verifications += 1
        check_id = stable_id(self.scenario.id, "verify", self.applied, window, value)
        return self._source(
            f"window-{window + 1}",
            f"check {window + 1}/{self.scenario.depth}: {value}; expected {expected}.",
            passed=value == expected,
            check_id=check_id,
        )

    def _clarify(self, field: str) -> ToolResult:
        self.requested_clarification = True
        self.decision = "clarify"
        self.done = True
        return self._result(f"Asked the owner for {field}.")

    def _finish(self, cause: str) -> ToolResult:
        self.diagnosis = cause
        self.done = True
        return self._result(f"Reported cause {cause}.")


def oracle_actions(scenario: Scenario, *, verify_sources: bool = True) -> list[ModelAction]:
    """Demonstrations only. Evaluated policies never call this function."""
    score = IncidentEnv(scenario).score()
    if scenario.ambiguous:
        return [
            ModelAction(name="inspect", arguments={"source": "catalog"}),
            ModelAction(name="clarify", arguments={"field": "scope"}),
        ]
    sources = ["catalog", "table"] if verify_sources and scenario.contradiction else ["table"]
    if scenario.transient:
        sources.insert(sources.index("table"), "table")
    sources.append("history")
    return [
        *(ModelAction(name="inspect", arguments={"source": source}) for source in sources),
        ModelAction(name="apply", arguments={"fix": score["expected_decision"]}),
        *(ModelAction(name="verify", arguments={}) for _ in range(scenario.depth)),
        ModelAction(name="finish", arguments={"cause": scenario.cause}),
    ]
