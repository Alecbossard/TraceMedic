"""Synthetic access logs and their typed, dated knowledge graph."""

from __future__ import annotations

import json
import random
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path

DAY = 86_400
START = 1_767_225_600
WARMUP_DAYS = 7
OPERATIONS = ("read", "update", "export")
PROFILES = ("routine", "operator", "reviewer", "roaming")
SPLIT_COUNTS = {"train": 10, "validation": 4, "test": 8}
SPLIT_STARTS = {"train": START, "validation": START + 35 * DAY, "test": START + 70 * DAY}


@dataclass(frozen=True, slots=True)
class Node:
    id: str
    kind: str
    timestamp: int
    group: str | None = None
    restricted: bool = False


@dataclass(frozen=True, slots=True)
class Relation:
    source: str
    kind: str
    target: str
    timestamp: int
    operation: str | None = None


@dataclass(frozen=True, slots=True)
class AccessEvent:
    id: str
    timestamp: int
    operation: str


@dataclass(frozen=True, slots=True)
class Organization:
    id: str
    nodes: tuple[Node, ...]
    relations: tuple[Relation, ...]
    events: tuple[AccessEvent, ...]
    score_from: int = START + WARMUP_DAYS * DAY


@dataclass(frozen=True, slots=True)
class Dataset:
    organizations: tuple[Organization, ...]
    splits: dict[str, str]
    labels: dict[str, str]
    profiles: dict[str, str]
    seed: int
    manifest: dict[str, dict[str, object]]


@dataclass(frozen=True, slots=True)
class _Identity:
    id: str
    role: Node
    profile: str
    zone: int


def _id(ids: random.Random) -> str:
    return f"{ids.getrandbits(96):024x}"


def _hour(rng: random.Random, person: _Identity, active_shift: int) -> int:
    ordinary = (active_shift + person.zone) % 24
    drift = rng.choice((-3, -2, -1, 0, 0, 1, 2, 3))
    if person.profile == "roaming" and rng.random() < 0.32:
        drift = rng.choice((-7, -4, 4, 7))
    return (ordinary + drift) % 24


def _ordinary_action(
    rng: random.Random,
    person: _Identity,
    active_group: str,
    permitted: list[tuple[Node, str]],
) -> tuple[Node, str]:
    operation_weights = {
        "routine": (8, 3, 1),
        "operator": (4, 8, 1),
        "reviewer": (7, 1, 4),
        "roaming": (6, 4, 2),
    }[person.profile]
    weights = []
    for resource, operation in permitted:
        weight = operation_weights[OPERATIONS.index(operation)]
        if resource.group == person.role.group:
            weight *= 2.7
        if resource.group == active_group and person.profile != "roaming":
            weight *= 4
        if resource.restricted and person.profile != "reviewer":
            weight *= 0.6
        weights.append(weight)
    return rng.choices(permitted, weights)[0]


def _organization(
    rng: random.Random,
    ids: random.Random,
    number: int,
    start: int,
) -> tuple[Organization, dict[str, str], dict[str, str], dict[str, object]]:
    org_id = _id(ids)
    groups = tuple(f"area-{i + 1}" for i in range(3 + number % 4))
    role_count = 3 + number % 3
    zone_spread = (0, 2, 5)[number % 3]
    activity_scale = (0.8, 1.0, 1.2)[(number // 2) % 3]
    shift_rotation = (0, 2, 4, 6)[(number // 3) % 4]
    warmup_days, active_days = WARMUP_DAYS, 19 + number % 4
    roles = [Node(_id(ids), "role", start, groups[i % len(groups)]) for i in range(role_count)]
    resources = [
        Node(_id(ids), "resource", start, group, index == 0)
        for group in groups
        for index in range(2 + rng.randrange(3))
    ]
    nodes = roles + resources
    relations: list[Relation] = []
    people: list[_Identity] = []
    for role in roles:
        profiles = list(PROFILES)
        rng.shuffle(profiles)
        for profile in profiles[: 3 + rng.randrange(2)]:
            person = _Identity(_id(ids), role, profile, rng.randint(-zone_spread, zone_spread))
            people.append(person)
            nodes.append(Node(person.id, "identity", start))
            relations.append(Relation(person.id, "HAS_ROLE", role.id, start))

    permissions: dict[str, dict[tuple[Node, str], bool]] = {}
    changes: dict[str, tuple[Node, str]] = {}
    change_time = start + (warmup_days + 3) * DAY
    for role in roles:
        policy = {
            (resource, operation): (
                rng.random() < (0.48 if resource.restricted else 0.76)
                or (resource.group == role.group and operation == "read")
            )
            for resource in resources
            for operation in OPERATIONS
        }
        permissions[role.id] = policy
        for (resource, operation), allowed in policy.items():
            relations.append(
                Relation(
                    role.id,
                    "ALLOWS" if allowed else "DENIES",
                    resource.id,
                    start,
                    operation,
                )
            )
        changed_rule = rng.choice(list(policy))
        changes[role.id] = changed_rule
        resource, operation = changed_rule
        relations.append(
            Relation(
                role.id,
                "DENIES" if policy[changed_rule] else "ALLOWS",
                resource.id,
                change_time,
                operation,
            )
        )

    labels: dict[str, str] = {}
    events: list[AccessEvent] = []
    intensity = {"routine": 1.12, "operator": 1.75, "reviewer": 0.95, "roaming": 1.32}
    for day in range(active_days):
        if start + day * DAY == change_time:
            for role_id, rule in changes.items():
                permissions[role_id][rule] = not permissions[role_id][rule]

        for role_index, role in enumerate(roles):
            policy = permissions[role.id]
            allowed = [action for action, permitted in policy.items() if permitted]
            denied = [action for action, permitted in policy.items() if not permitted]
            rotation = (day // (3 + number % 3) + role_index) % len(groups)
            active_group = groups[rotation]
            shifted = day // (4 + number % 3) % 2
            active_shift = (8 + 4 * (role_index % 3) + shift_rotation * shifted) % 24
            for person in (candidate for candidate in people if candidate.role == role):
                rate = activity_scale * intensity[person.profile]
                count = int(rate) + (rng.random() < rate % 1)
                if rng.random() < 0.11:
                    count += 1
                for _ in range(count):
                    event_id = _id(ids)
                    resource, operation = _ordinary_action(rng, person, active_group, allowed)
                    hour = _hour(rng, person, active_shift)
                    label = "normal"
                    if day >= warmup_days:
                        draw = rng.random()
                        if draw < 0.05 and denied:
                            # Same departments and hours can emit either decision family.
                            resource, operation = _ordinary_action(
                                rng, person, active_group, denied
                            )
                            label = "rule"
                        elif draw < 0.16:
                            # A legitimate permission can coexist with unusual workload context.
                            moved = False
                            if rng.random() < 0.69:
                                outside = [
                                    action
                                    for action in allowed
                                    if action[0].group not in {active_group, resource.group}
                                ]
                                if outside:
                                    resource, operation = _ordinary_action(
                                        rng, person, active_group, outside
                                    )
                                    moved = True
                            if not moved or rng.random() < 0.60:
                                hour = (hour + rng.choice((-9, -6, -4, 4, 6, 9))) % 24
                            label = "behavior"
                        elif draw < 0.21:
                            label = "ambiguous"
                        labels[event_id] = label

                    timestamp = start + day * DAY + hour * 3600 + rng.randrange(3600)
                    events.append(AccessEvent(event_id, timestamp, operation))
                    nodes.append(Node(event_id, "event", timestamp))
                    relations.append(Relation(person.id, "ACTOR_OF", event_id, timestamp))
                    gap = rng.choice(("TARGETS", "USES_ROLE")) if label == "ambiguous" else None
                    if gap != "TARGETS":
                        relations.append(Relation(event_id, "TARGETS", resource.id, timestamp))
                    if gap != "USES_ROLE":
                        relations.append(Relation(event_id, "USES_ROLE", role.id, timestamp))

    known_profiles = {person.id: person.profile for person in people}
    manifest = {
        "roles": len(roles),
        "resource_groups": len(groups),
        "resources": len(resources),
        "identities": len(people),
        "profile_counts": dict(sorted(Counter(known_profiles.values()).items())),
        "activity_scale": activity_scale,
        "identity_zone_spread_hours": zone_spread,
        "shift_rotation_hours": shift_rotation,
        "active_days": active_days,
        "warmup_days": warmup_days,
    }
    return (
        Organization(
            org_id,
            tuple(sorted(nodes, key=lambda node: (node.timestamp, node.id))),
            tuple(
                sorted(
                    relations,
                    key=lambda relation: (
                        relation.timestamp,
                        relation.source,
                        relation.kind,
                        relation.target,
                    ),
                )
            ),
            tuple(sorted(events, key=lambda event: (event.timestamp, event.id))),
            start + warmup_days * DAY,
        ),
        labels,
        known_profiles,
        manifest,
    )


def generate(seed: int = 2026) -> Dataset:
    rng = random.Random(seed)
    ids = random.Random(f"access-identifiers:{seed}")
    partition = [split for split, count in SPLIT_COUNTS.items() for _ in range(count)]
    random.Random(f"access-partitions:{seed}").shuffle(partition)
    orgs = []
    splits = {}
    labels = {}
    profiles = {}
    manifest = {}
    for i, split in enumerate(partition):
        org, org_labels, org_profiles, description = _organization(rng, ids, i, SPLIT_STARTS[split])
        orgs.append(org)
        splits[org.id] = split
        labels.update(org_labels)
        profiles.update(org_profiles)
        manifest[org.id] = description
    return Dataset(tuple(orgs), splits, labels, profiles, seed, manifest)


def save_dataset(dataset: Dataset, path: str | Path) -> None:
    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps({"version": 1, **asdict(dataset)}, separators=(",", ":")) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def load_dataset(path: str | Path) -> Dataset:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if raw.get("version") != 1:
        raise ValueError("Unsupported access anomaly dataset version")
    organizations = tuple(
        Organization(
            org["id"],
            tuple(Node(**node) for node in org["nodes"]),
            tuple(Relation(**relation) for relation in org["relations"]),
            tuple(AccessEvent(**event) for event in org["events"]),
            org["score_from"],
        )
        for org in raw["organizations"]
    )
    return Dataset(
        organizations, raw["splits"], raw["labels"], raw["profiles"], raw["seed"], raw["manifest"]
    )
