"""Seeded synthetic incident families for structured tool-use experiments."""

import hashlib
import random
from dataclasses import dataclass

FAMILIES = {
    "payment_settlement": "settled payments",
    "reader_retention": "returning readers",
    "warehouse_inventory": "available warehouse units",
    "support_activity": "resolved support cases",
    "fx_reconciliation": "ledger conversion cents",
    "local_day_attribution": "local-day event count",
}
TRAIN_FAMILIES = (
    "payment_settlement",
    "reader_retention",
    "warehouse_inventory",
    "support_activity",
)
TEST_FAMILIES = ("fx_reconciliation", "local_day_attribution")
SPLIT_FAMILIES = {"train": TRAIN_FAMILIES, "dev": TRAIN_FAMILIES, "test": TEST_FAMILIES}
FILTERS = ("A", "B", "C")
MARKERS = ("K1", "K2")
PROFILES = ("fast", "audit")
PROFILE_STYLES = ("standard", "alternate", "heldout")
STRESSES = (
    "mixed",
    "clean",
    "contradictory",
    "incomplete",
    "missing",
    "transient",
)
APPROVALS = ("mixed", "allowed", "blocked")
_MIXED_CONDITIONS = (
    "clean",
    "contradictory",
    "both",
    "incomplete",
    "missing",
    "transient",
)


@dataclass(frozen=True)
class Scenario:
    id: str
    family: str
    split: str
    profile: str
    profile_style: str
    volume: int
    width: int
    depth: int
    contradiction: bool
    incomplete: bool
    ambiguous: bool
    transient: bool
    cause: str
    filter: str
    rebuild_allowed: bool
    expected: int
    discrepancy: int
    marker: str
    table_key_missing: bool

    def __post_init__(self):
        if self.family not in SPLIT_FAMILIES.get(self.split, ()):
            raise ValueError("Scenario family does not belong to its declared split")
        if self.profile not in PROFILES or self.profile_style not in PROFILE_STYLES:
            raise ValueError("Unknown operator profile or phrasing")
        if (
            self.filter not in FILTERS
            or self.marker not in MARKERS
            or self.cause
            not in (
                "stale",
                "rule",
            )
        ):
            raise ValueError("Invalid fixture filter, marker or cause")
        if not (1 <= self.width <= 8 and self.width <= self.volume <= 1_000_000):
            raise ValueError(
                "Expected 1–8 displayed records and volume between width and 1,000,000"
            )
        if self.depth not in (2, 3) or self.discrepancy == 0:
            raise ValueError("Expected two or three windows and a nonzero discrepancy")


def generate(
    split: str,
    count_per_family: int = 8,
    seed: int = 17,
    *,
    profile: str = "mixed",
    profile_style: str = "standard",
    volume: int = 32,
    width: int = 1,
    depth: int = 2,
    stress: str = "mixed",
    approval: str = "mixed",
) -> list[Scenario]:
    """Generate an independent fixture key per family and paired variant."""
    if split not in SPLIT_FAMILIES or profile not in (*PROFILES, "mixed"):
        raise ValueError("Unknown split or profile")
    if approval not in APPROVALS or stress not in STRESSES or count_per_family < 1:
        raise ValueError("Unknown approval, stress or invalid case count")
    if profile_style not in (*PROFILE_STYLES, "mixed"):
        raise ValueError("Unknown profile phrasing")
    result = []
    for family in SPLIT_FAMILIES[split]:
        for index in range(count_per_family):
            key = f"structured:{split}:{family}:{seed}:{index}"
            rng = random.Random(key)
            cause = rng.choice(("stale", "rule"))
            scope = rng.choice(FILTERS)
            marker = rng.choice(MARKERS)
            expected = rng.randint(310, 950)
            change = rng.choice((-1, 1)) * rng.randint(13, 61)
            sampled_approval = rng.randrange(4) != 0
            allowed = sampled_approval if approval == "mixed" else approval == "allowed"
            owner = rng.choice(PROFILES) if profile == "mixed" else profile
            phrasing = (
                rng.choice(("standard", "alternate")) if profile_style == "mixed" else profile_style
            )
            condition = _MIXED_CONDITIONS[index % len(_MIXED_CONDITIONS)]
            if stress != "mixed":
                condition = stress
            # Reserve this compositional control in normal train/dev generation.
            if split != "test" and profile == "mixed" and condition == "incomplete" and not allowed:
                owner = "fast"
            contradiction = condition in {"contradictory", "both"}
            # The prior key is stale in every conflict. Some conflicts also lack a current key.
            missing_current_key = contradiction and index % 4 in (1, 2)
            result.append(
                Scenario(
                    id=f"{split}-{hashlib.sha256(key.encode()).hexdigest()[:12]}",
                    family=family,
                    split=split,
                    profile=owner,
                    profile_style=phrasing,
                    volume=volume,
                    width=width,
                    depth=depth,
                    contradiction=contradiction,
                    incomplete=condition == "incomplete",
                    ambiguous=condition == "missing",
                    transient=condition in {"transient", "both"},
                    cause=cause,
                    filter=scope,
                    rebuild_allowed=allowed,
                    expected=expected,
                    discrepancy=change,
                    marker=marker,
                    table_key_missing=missing_current_key,
                )
            )
    return result
