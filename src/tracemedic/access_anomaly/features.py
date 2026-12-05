"""Point-in-time graph snapshots, features and relation-backed evidence."""

from __future__ import annotations

import math
from collections import defaultdict, deque
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from itertools import groupby

from .data import DAY, OPERATIONS, AccessEvent, Node, Organization, Relation

TABLE_FEATURES = (
    "read",
    "update",
    "export",
    "hour_sin",
    "hour_cos",
    "weekday_sin",
    "weekday_cos",
    "restricted_resource",
    "observed_resource",
    "observed_role",
    "log_actor_history",
    "log_recent_activity",
    "actor_resource_share",
    "actor_group_share",
    "actor_operation_share",
    "actor_hour_share",
    "actor_distinct_group_share",
    "actor_restricted_share",
    "actor_update_share",
    "actor_export_share",
)
NEIGHBOR_FEATURES = (
    "actor_history",
    "role_peer_history",
    "resource_history",
    "log_age_days",
    "same_resource",
    "same_group",
    "same_operation",
    "similar_hour",
    "restricted_resource",
)
_RELATION_TYPES = {
    "ACTOR_OF": ("identity", "event"),
    "TARGETS": ("event", "resource"),
    "USES_ROLE": ("event", "role"),
    "HAS_ROLE": ("identity", "role"),
    "ALLOWS": ("role", "resource"),
    "DENIES": ("role", "resource"),
}
_EVENT_RELATIONS = {"ACTOR_OF", "TARGETS", "USES_ROLE"}
_NEIGHBOR_WINDOW = 4 * DAY
_NEIGHBOR_LIMIT = 12


@dataclass(frozen=True, slots=True)
class RuleDecision:
    status: str
    reason: str
    evidence: tuple[Relation, ...]


@dataclass(frozen=True, slots=True)
class Case:
    org_id: str
    event_id: str
    identity_id: str
    timestamp: int
    table: tuple[float, ...]
    neighbors: tuple[tuple[float, ...], ...]
    rule: RuleDecision
    behavior_score: float
    behavior_reason: str
    behavior_evidence: tuple[Relation, ...]
    history_count: int
    neighbor_evidence: tuple[Relation, ...]
    neighbor_counts: tuple[int, int, int]


@dataclass(frozen=True, slots=True)
class _Observation:
    event: AccessEvent
    actor: Node | None
    role: Node | None
    resource: Node | None
    relations: tuple[Relation, ...]


class EvidenceIndex:
    """Indexes one organization and checks relation identity and visibility."""

    def __init__(self, organization: Organization):
        self.nodes = {node.id: node for node in organization.nodes}
        self.events = {event.id: event for event in organization.events}
        self.relations = set(organization.relations)
        self.event_edges: dict[str, list[Relation]] = defaultdict(list)
        self.assignments: dict[tuple[str, str], list[Relation]] = defaultdict(list)
        self.policies: dict[tuple[str, str, str | None], list[Relation]] = defaultdict(list)
        for relation in organization.relations:
            if relation.kind in _EVENT_RELATIONS:
                event_id = relation.target if relation.kind == "ACTOR_OF" else relation.source
                self.event_edges[event_id].append(relation)
            elif relation.kind == "HAS_ROLE":
                self.assignments[relation.source, relation.target].append(relation)
            elif relation.kind in {"ALLOWS", "DENIES"}:
                self.policies[relation.source, relation.target, relation.operation].append(relation)

    def _visible(self, relation: Relation, event: AccessEvent) -> bool:
        source = self.nodes.get(relation.source)
        target = self.nodes.get(relation.target)
        if (
            source is None
            or target is None
            or (source.kind, target.kind) != _RELATION_TYPES.get(relation.kind)
        ):
            return False
        if not max(source.timestamp, target.timestamp) <= relation.timestamp <= event.timestamp:
            return False
        for node in (source, target):
            if node.kind == "event":
                linked = self.events.get(node.id)
                if linked is None or linked.timestamp != node.timestamp:
                    return False
                if node.id != event.id and linked.timestamp >= event.timestamp:
                    return False
        return True

    def observe(self, event: AccessEvent) -> _Observation:
        edges = tuple(
            relation
            for relation in self.event_edges.get(event.id, ())
            if self._visible(relation, event)
        )
        by_kind: dict[str, set[str]] = defaultdict(set)
        for relation in edges:
            endpoint = relation.source if relation.kind == "ACTOR_OF" else relation.target
            by_kind[relation.kind].add(endpoint)

        def endpoint(kind: str) -> Node | None:
            ids = by_kind.get(kind, set())
            return self.nodes[next(iter(ids))] if len(ids) == 1 else None

        return _Observation(
            event, endpoint("ACTOR_OF"), endpoint("USES_ROLE"), endpoint("TARGETS"), edges
        )

    def rule(self, observation: _Observation) -> RuleDecision:
        event = observation.event
        actor, role, resource = observation.actor, observation.role, observation.resource
        if actor is None or role is None or resource is None:
            missing = [
                description
                for node, description in (
                    (actor, "actor"),
                    (role, "role used"),
                    (resource, "target resource"),
                )
                if node is None
            ]
            return RuleDecision(
                "abstain",
                "Missing or conflicting observation for " + ", ".join(missing) + ".",
                observation.relations,
            )

        memberships = [
            edge
            for edge in self.assignments.get((actor.id, role.id), ())
            if self._visible(edge, event)
        ]
        if not memberships:
            return RuleDecision(
                "abstain", "No observed role assignment covers this access.", observation.relations
            )
        assignment = max(memberships, key=lambda edge: edge.timestamp)
        evidence = (*observation.relations, assignment)
        policy = [
            edge
            for edge in self.policies.get((role.id, resource.id, event.operation), ())
            if self._visible(edge, event)
        ]
        if not policy:
            return RuleDecision(
                "abstain",
                "No dated policy covers the observed role, resource and operation.",
                evidence,
            )
        latest_time = max(edge.timestamp for edge in policy)
        latest = tuple(dict.fromkeys(edge for edge in policy if edge.timestamp == latest_time))
        evidence = (*evidence, *latest)
        if len({edge.kind for edge in latest}) > 1:
            return RuleDecision(
                "abstain", "The latest observed policy contains conflicting decisions.", evidence
            )
        if latest[0].kind == "DENIES":
            return RuleDecision(
                "violation",
                f"The latest dated role policy denies {event.operation} on the target.",
                evidence,
            )
        return RuleDecision(
            "allowed",
            f"The latest dated role policy allows {event.operation} on the target.",
            evidence,
        )

    def validate(self, event_id: str, relations: Iterable[Relation]) -> bool:
        event = self.events.get(event_id)
        if event is None:
            return False
        cited = tuple(relations)
        if any(edge not in self.relations or not self._visible(edge, event) for edge in cited):
            return False
        adjacent: dict[str, set[str]] = defaultdict(set)
        for edge in (*self.observe(event).relations, *cited):
            adjacent[edge.source].add(edge.target)
            adjacent[edge.target].add(edge.source)
        visited = {event_id}
        queue = deque([event_id])
        while queue:
            for other in adjacent[queue.popleft()] - visited:
                visited.add(other)
                queue.append(other)
        return all(edge.source in visited and edge.target in visited for edge in cited)


def validate_evidence(
    organization: Organization, event_id: str, relations: Iterable[Relation]
) -> bool:
    return EvidenceIndex(organization).validate(event_id, relations)


def _hour(timestamp: int) -> float:
    return timestamp % DAY / 3600


def _similar_hour(first: int, second: int) -> bool:
    gap = abs(_hour(first) - _hour(second))
    return min(gap, 24 - gap) <= 3


def _group(first: _Observation, second: _Observation) -> bool:
    return (
        first.resource is not None
        and second.resource is not None
        and first.resource.group == second.resource.group
    )


def _table(
    current: _Observation,
    history: Sequence[_Observation],
) -> tuple[tuple[float, ...], float, str, tuple[Relation, ...]]:
    timestamp = current.event.timestamp
    operation = current.event.operation
    count = len(history)
    matched_resource = sum(old.resource == current.resource for old in history)
    matched_group = sum(_group(old, current) for old in history)
    matched_operation = sum(old.event.operation == operation for old in history)
    matched_hour = sum(_similar_hour(old.event.timestamp, timestamp) for old in history)
    # Smoothing keeps first-time accesses distinct from observed impossibilities.
    resource_share = (matched_resource + 0.5) / (count + 1)
    group_share = (matched_group + 0.5) / (count + 1)
    operation_share = (matched_operation + 0.5) / (count + 1)
    hour_share = (matched_hour + 0.5) / (count + 1)
    hour_phase = math.tau * _hour(timestamp) / 24
    weekday_phase = math.tau * (timestamp // DAY % 7) / 7
    table = (
        *(float(operation == kind) for kind in OPERATIONS),
        math.sin(hour_phase),
        math.cos(hour_phase),
        math.sin(weekday_phase),
        math.cos(weekday_phase),
        float(current.resource is not None and current.resource.restricted),
        float(current.resource is not None),
        float(current.role is not None),
        math.log1p(count),
        math.log1p(sum(timestamp - old.event.timestamp <= 7 * DAY for old in history)),
        resource_share,
        group_share,
        operation_share,
        hour_share,
        len({old.resource.group for old in history if old.resource is not None}) / max(count, 1),
        sum(old.resource is not None and old.resource.restricted for old in history)
        / max(count, 1),
        sum(old.event.operation == "update" for old in history) / max(count, 1),
        sum(old.event.operation == "export" for old in history) / max(count, 1),
    )
    if not history:
        return (
            table,
            0.0,
            "No complete earlier accesses are visible for this identity.",
            current.relations,
        )
    behavior_score = 1 - (0.44 * hour_share + 0.36 * group_share + 0.20 * operation_share)
    reason = (
        f"Among {count} earlier complete accesses by the same identity, {matched_hour} occurred "
        f"within three clock hours, {matched_group} targeted the same resource group, and "
        f"{matched_operation} used the same operation. Cited relations show up to three recent examples."
    )
    evidence = tuple(
        dict.fromkeys(
            (*current.relations, *(edge for old in history[-3:] for edge in old.relations))
        )
    )
    return table, behavior_score, reason, evidence


def _recent(history: Sequence[_Observation], current: _Observation) -> Iterable[_Observation]:
    for past in reversed(history):
        if current.event.timestamp - past.event.timestamp > _NEIGHBOR_WINDOW:
            break
        yield past


def _neighborhood(
    current: _Observation,
    histories: Sequence[Sequence[_Observation]],
) -> tuple[tuple[tuple[float, ...], ...], tuple[Relation, ...], tuple[int, int, int]]:
    messages = []
    witnesses: list[Relation] = []
    counts = [0, 0, 0]
    for channel, history in enumerate(histories):
        limit_time = None
        for old in _recent(history, current):
            if channel == 1 and old.actor == current.actor:
                continue
            # Include ties at the boundary regardless of the ordering of opaque IDs.
            if limit_time is not None and old.event.timestamp < limit_time:
                break
            if counts[channel] == 0:
                witnesses.extend(old.relations)
            counts[channel] += 1
            if counts[channel] == _NEIGHBOR_LIMIT:
                limit_time = old.event.timestamp
            age_days = (current.event.timestamp - old.event.timestamp) / DAY
            messages.append(
                (
                    *(float(channel == index) for index in range(3)),
                    math.log1p(age_days),
                    float(old.resource == current.resource),
                    float(_group(old, current)),
                    float(old.event.operation == current.event.operation),
                    float(_similar_hour(old.event.timestamp, current.event.timestamp)),
                    float(old.resource is not None and old.resource.restricted),
                )
            )
    evidence = tuple(dict.fromkeys((*current.relations, *witnesses)))
    return tuple(sorted(messages)), evidence, (counts[0], counts[1], counts[2])


def build_cases(organization: Organization, event_ids: Collection[str] | None = None) -> list[Case]:
    """Keep every observed event in the stream, even when only some cases are returned."""
    graph = EvidenceIndex(organization)
    by_actor: dict[str, list[_Observation]] = defaultdict(list)
    by_role: dict[str, list[_Observation]] = defaultdict(list)
    by_resource: dict[str, list[_Observation]] = defaultdict(list)
    cases = []
    ordered = sorted(organization.events, key=lambda event: (event.timestamp, event.id))
    for timestamp, simultaneous in groupby(ordered, key=lambda event: event.timestamp):
        observations = [graph.observe(event) for event in simultaneous]
        for current in observations:
            event = current.event
            if event_ids is not None and event.id not in event_ids:
                continue
            actor_id = current.actor.id if current.actor is not None else ""
            history = by_actor[actor_id]
            role_history = by_role[current.role.id] if current.role is not None else []
            resource_history = (
                by_resource[current.resource.id] if current.resource is not None else []
            )
            table, score, reason, behavior_evidence = _table(current, history)
            neighbors, neighbor_evidence, counts = _neighborhood(
                current, (history, role_history, resource_history)
            )
            cases.append(
                Case(
                    organization.id,
                    event.id,
                    actor_id,
                    timestamp,
                    table,
                    neighbors,
                    graph.rule(current),
                    score,
                    reason,
                    behavior_evidence,
                    len(history),
                    neighbor_evidence,
                    counts,
                )
            )
        for observation in observations:
            if (
                observation.actor is not None
                and observation.role is not None
                and observation.resource is not None
            ):
                by_actor[observation.actor.id].append(observation)
                by_role[observation.role.id].append(observation)
                by_resource[observation.resource.id].append(observation)
    return cases
