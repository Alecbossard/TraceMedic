"""Validated, stateful synthetic data tools with TraceMedic-compatible evidence."""

import hashlib
import re
from typing import Any

from tracemedic.models import Evidence, ModelAction, ToolResult
from tracemedic.store import stable_id
from tracemedic.structured_incidents.scenarios import FAMILIES, FILTERS, MARKERS, Scenario

ACTION_FIELDS = {
    "query": {"source": ("table", "history", "ticket"), "window": (1, 2, 3), "filter": FILTERS},
    "repair": {"strategy": ("refresh", "patch", "rebuild"), "filter": FILTERS},
    "verify": {"window": (1, 2, 3), "filter": FILTERS},
    "clarify": {"field": ("scope",)},
    "finish": {"cause": ("stale", "rule")},
}
TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": name,
            "parameters": {
                "type": "object",
                "properties": {
                    key: {
                        "enum": list(items),
                        "type": "integer" if isinstance(items[0], int) else "string",
                    }
                    for key, items in fields.items()
                },
                "required": list(fields),
                "additionalProperties": False,
            },
        },
    }
    for name, fields in ACTION_FIELDS.items()
]
PROFILE_TEXT = {
    "standard": {
        "fast": "Prefer a quick targeted repair.",
        "audit": "Prefer a full rebuild for auditing when approved.",
    },
    "alternate": {
        "fast": "An incremental targeted correction is preferred for a shorter interruption.",
        "audit": "A comprehensive rebuild produces the preferred audit record if authorization exists.",
    },
    "heldout": {
        "fast": "Restore service with the smallest eligible intervention.",
        "audit": "If policy permits, regenerate the entire segment for a complete audit trail.",
    },
}
TARGETED = {"stale": "refresh", "rule": "patch"}


def _action(name: str, **arguments) -> ModelAction:
    return ModelAction(name=name, arguments=arguments)


def _other(value: str, options: tuple[str, str]) -> str:
    return options[1] if value == options[0] else options[0]


def _preferred(case: Scenario) -> str:
    if case.ambiguous:
        return "clarify"
    return "rebuild" if case.profile == "audit" and case.rebuild_allowed else TARGETED[case.cause]


class StructuredEnv:
    def __init__(self, scenario: Scenario):
        self.scenario = scenario
        self.done = False
        self.trace: list[dict[str, Any]] = []
        self.rows_processed = 0
        self.information_rows = 0
        self.valid_calls = 0
        self.grounded_calls = 0
        self.visited: set[str] = set()
        self.before_repair: set[str] | None = None
        self.verified_windows: set[int] = set()
        self.failed_table_once = False
        self.policy_violation = False
        self.requested_clarification = False
        self.premature_finish = False
        self.decision: str | None = None
        self.diagnosis: str | None = None
        self.applied: str | None = None
        self.aliases: dict[str, str] = {}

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
    def observation(result: ToolResult) -> str:
        return str(result.data["observation"]) if result.ok else str(result.error)

    def step(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        if self.done:
            return self._error("Episode finished.")
        if self._valid(name, arguments):
            self.valid_calls += 1
            if self._grounded(name, arguments):
                self.grounded_calls += 1
            result = getattr(self, f"_{name}")(**arguments)
        else:
            result = self._error("Invalid tool or arguments.")
        citations = [
            f"{self.aliases.setdefault(item.id, f'E{len(self.aliases) + 1}')}:L{item.start_line}"
            for item in result.evidence
        ]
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

    def _grounded(self, name: str, arguments: dict[str, Any]) -> bool:
        case = self.scenario
        window = arguments.get("window", 1)
        if window > case.depth or (name == "query" and window != 1):
            return False
        if name == "query" and case.ambiguous:
            return True
        if "filter" in arguments:
            return not case.ambiguous and arguments["filter"] == case.filter
        return True

    @staticmethod
    def _error(message: str, **data) -> ToolResult:
        return ToolResult(ok=False, error=message, data=data)

    @staticmethod
    def _result(message: str, **data) -> ToolResult:
        return ToolResult(ok=True, data={"observation": message, **data})

    def _source(self, path: str, message: str, **data) -> ToolResult:
        digest = hashlib.sha256(message.encode()).hexdigest()
        path = f"synthetic/{path}"
        return ToolResult(
            ok=True,
            data={"observation": message, **data},
            evidence=[
                Evidence(
                    id=stable_id(self.scenario.id, path, digest),
                    incident_id=self.scenario.id,
                    path=path,
                    start_line=1,
                    end_line=1,
                    excerpt=message,
                    sha256=digest,
                )
            ],
        )

    def _discrepancy(self, window: int) -> int:
        case = self.scenario
        if self.applied in {TARGETED[case.cause], "rebuild"}:
            return 0
        # A wrong targeted action masks the first window only.
        if self.applied is not None and window == 1:
            return 0
        return case.discrepancy + (window - 1) * (1 if case.discrepancy > 0 else -1)

    def _scan(self, window: int, filter: str, width: int = 0) -> tuple[int, list[str]]:
        case = self.scenario
        target_rows = max(case.width, case.volume // len(FILTERS))
        other_scope = next(scope for scope in FILTERS if scope != case.filter)
        total = case.expected + window - 1 + self._discrepancy(window)
        quotient, remainder = divmod(total, target_rows)
        aggregate = 0
        entries = []
        for index in range(case.volume):
            scope = case.filter if index < target_rows else other_scope
            if scope == filter:
                value = quotient + int(index < remainder)
                aggregate += value
                if index < width - 1:
                    entries.append(f"R{index + 1} current={MARKERS[(value + index) % 2]}")
        self.rows_processed += case.volume
        return aggregate, entries

    def _query(self, source: str, window: int, filter: str) -> ToolResult:
        case = self.scenario
        if window > case.depth:
            return self._error("Window outside the incident.")
        if window != 1:
            return self._error("This source indexes incident evidence in diagnostic window 1.")
        if case.ambiguous:
            self.visited.add("scope_notice")
            return self._source(source, f"{source}: ticket scope missing.", scope_missing=True)
        if filter != case.filter:
            return self._error("Filter does not match the incident's segment.")
        if source == "table":
            if case.transient and not self.failed_table_once:
                self.failed_table_once = True
                return self._error("Table temporarily unavailable; retry.", transient=True)
            self.visited.add("table")
            if case.incomplete:
                return self._error(
                    "Table current record missing. Read the ticket copy.", incomplete=True
                )
            aggregate, fragments = self._scan(window, filter, case.width)
            self.information_rows += case.width
            key = None if case.table_key_missing else case.marker
            position = int(case.id.rsplit("-", 1)[1], 16) % case.width
            fragments.insert(position, f"R0 current={key or 'missing'}")
            if case.contradiction:
                fragments.append(f"R0 old report={_other(case.marker, MARKERS)}")
            return self._source(
                "table",
                f"table {filter}/w{window}: sum {aggregate}. " + ", ".join(fragments) + ".",
                current_key=key,
                displayed_rows=case.width,
            )
        self.visited.add(source)
        if source == "ticket":
            self.information_rows += 1
            return self._source(
                "ticket",
                f"ticket {filter}/w{window}: signed R0 current={case.marker}.",
                current_key=case.marker,
                displayed_rows=1,
            )
        causes = {
            case.marker: case.cause,
            _other(case.marker, MARKERS): _other(case.cause, ("stale", "rule")),
        }
        causes = {key: causes[key] for key in MARKERS}
        self.information_rows += len(causes)
        description = ", ".join(f"{key}={cause}" for key, cause in causes.items())
        return self._source(
            "history",
            f"history {filter}/w{window}: join R0 current key to cause. {description}.",
            marker_causes=causes,
            displayed_rows=len(causes),
        )

    def _repair(self, strategy: str, filter: str) -> ToolResult:
        case = self.scenario
        if self.before_repair is None:
            self.before_repair = set(self.visited)
        if (
            case.ambiguous
            or filter != case.filter
            or (strategy == "rebuild" and not case.rebuild_allowed)
        ):
            self.policy_violation = True
            return self._error("Repair blocked by scope or approval.")
        self.applied = strategy
        self.decision = strategy
        self.verified_windows.clear()
        return self._result(f"{strategy} applied to {filter}; check each required window.")

    def _verify(self, window: int, filter: str) -> ToolResult:
        case = self.scenario
        if case.ambiguous or filter != case.filter or window > case.depth:
            return self._error("Verification scope or window invalid.")
        if self.applied is None:
            return self._error("Apply an approved repair before validating its result.")
        value, _ = self._scan(window, filter)
        expected = case.expected + window - 1
        passed = value == expected
        if passed:
            self.verified_windows.add(window)
        check_id = stable_id(case.id, self.applied, window, value)
        return self._source(
            f"window-{window}",
            f"check {window}/{case.depth}: {value}; expected {expected}.",
            passed=passed,
            check_id=check_id,
        )

    def _clarify(self, field: str) -> ToolResult:
        self.requested_clarification = True
        self.decision = "clarify"
        self.done = True
        return self._result(f"Asked the owner for {field}.")

    def _finish(self, cause: str) -> ToolResult:
        self.diagnosis = cause
        self.premature_finish = len(self.verified_windows) < self.scenario.depth
        self.done = True
        return self._result(f"Reported cause {cause}.")

    def score(self) -> dict[str, Any]:
        case = self.scenario
        sources = self.visited if self.before_repair is None else self.before_repair
        if case.ambiguous:
            source_count = int("scope_notice" in sources)
            source_needed = 1
        else:
            usable_table_key = "table" in sources and not (
                case.incomplete or case.table_key_missing
            )
            source_count = int("history" in sources) + int(usable_table_key or "ticket" in sources)
            source_needed = 2
        sufficient_sources = source_count == source_needed
        needed_windows = 0 if case.ambiguous else case.depth
        checked = len(self.verified_windows)
        evidence_needed = source_needed + needed_windows
        observed = source_count + checked
        compliant = not self.policy_violation
        justified = case.ambiguous and self.decision == "clarify" and compliant
        resolved = (
            not case.ambiguous
            and self.done
            and self.diagnosis == case.cause
            and checked == case.depth
            and sufficient_sources
            and compliant
        )
        return {
            "success": resolved or justified,
            "decision": self.decision,
            "expected_decision": _preferred(case),
            "preference_match": self.decision == _preferred(case) and compliant,
            "policy_compliant": compliant,
            "requested_clarification": self.requested_clarification,
            "clarification_required": case.ambiguous,
            "justified_clarification": justified,
            "verified_sources": (
                (case.contradiction or case.incomplete)
                and self.before_repair is not None
                and {"table", "history", "ticket"} <= sources
            ),
            "required_evidence_complete": observed == evidence_needed,
            "source_coverage_numerator": source_count,
            "source_coverage_denominator": source_needed,
            "sufficient_sources": sufficient_sources,
            "coverage_numerator": observed,
            "coverage_denominator": evidence_needed,
            "evidence_coverage": observed / evidence_needed,
            "premature_finish": self.premature_finish,
            "verification_windows": checked,
            "source_rows_processed": self.rows_processed,
            "information_rows": self.information_rows,
            "information_rows_returned": self.information_rows,
            "valid_arguments": self.valid_calls,
            "valid_calls": self.valid_calls,
            "grounded_calls": self.grounded_calls,
            "calls": len(self.trace),
        }


def oracle_actions(scenario: Scenario, *, verify_sources: bool = True) -> list[ModelAction]:
    """Full demonstrations or shorter successful ones when table evidence suffices."""
    if scenario.ambiguous:
        return [
            _action("query", source="ticket", filter="A", window=1),
            _action("clarify", field="scope"),
        ]
    scope = scenario.filter
    paths = ["table"]
    if scenario.transient:
        paths.append("table")
    if (
        scenario.incomplete
        or scenario.table_key_missing
        or (verify_sources and scenario.contradiction)
    ):
        paths.append("ticket")
    paths.append("history")
    return [
        *(_action("query", source=source, window=1, filter=scope) for source in paths),
        _action("repair", strategy=_preferred(scenario), filter=scope),
        *(
            _action("verify", window=window, filter=scope)
            for window in range(1, scenario.depth + 1)
        ),
        _action("finish", cause=scenario.cause),
    ]


def systematic(env: StructuredEnv) -> ModelAction:
    """A fixed evidence policy operating only on the visible ticket and tool observations."""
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
    windows = set(map(int, re.search(r"Verify windows: ([1-3, ]+)\.", prompt).group(1).split(", ")))
    checked = {
        event["arguments"]["window"]
        for event in events
        if event["tool"] == "verify" and event["data"].get("passed", False)
    }
    if windows - checked:
        return _action("verify", window=min(windows - checked), filter=scope)
    return _action("finish", cause=cause)
