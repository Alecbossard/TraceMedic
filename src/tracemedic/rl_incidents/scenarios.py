"""Seeded synthetic data, with an explicit family-level research split."""

import hashlib
import random
from dataclasses import dataclass


@dataclass(frozen=True)
class Family:
    metric: str
    stale: str
    rule: str


FAMILIES = {
    "sales_freshness": Family("settled sales", "receipt export late", "returns counted twice"),
    "usage_mapping": Family("billable minutes", "meter batch late", "trial minutes included"),
    "inventory_snapshot": Family(
        "available units", "warehouse batch late", "reserved units included"
    ),
    "support_rollup": Family("closed tickets", "ticket snapshot late", "reopened tickets counted"),
    "currency_rounding": Family("ledger cents", "FX rates snapshot late", "rounding per row"),
    "timezone_boundary": Family("daily arrivals", "midnight partition late", "wrong local day"),
}
TRAIN_FAMILIES = tuple(FAMILIES)[:4]
TEST_FAMILIES = tuple(FAMILIES)[4:]
SPLIT_FAMILIES = {"train": TRAIN_FAMILIES, "dev": TRAIN_FAMILIES, "test": TEST_FAMILIES}
PROFILES = {
    "balanced": "Prefer a targeted repair.",
    "speed": "Prefer a quick targeted repair.",
    "cautious": "Prefer rebuild when approved, otherwise use a targeted repair.",
}
STRESSES = ("mixed", "clean", "contradictory", "missing", "transient")


@dataclass(frozen=True)
class Scenario:
    id: str
    family: str
    split: str
    profile: str
    volume: int
    depth: int
    contradiction: bool
    ambiguous: bool
    transient: bool
    cause: str
    stale_source: str
    rebuild_allowed: bool
    expected: int
    discrepancy: int
    ticket: str


def generate(
    split: str,
    count_per_family: int = 8,
    seed: int = 17,
    *,
    profile: str = "balanced",
    volume: int = 1,
    depth: int = 1,
    stress: str = "mixed",
) -> list[Scenario]:
    """Produce fixtures independently of traversal order and evaluation variants."""
    if split not in SPLIT_FAMILIES or profile not in PROFILES or stress not in STRESSES:
        raise ValueError("Unknown split, profile or stress condition.")
    if min(count_per_family, volume, depth) < 1:
        raise ValueError("Count, volume and depth must be positive.")

    cases = []
    for family in SPLIT_FAMILIES[split]:
        for index in range(count_per_family):
            key = f"{split}:{family}:{seed}:{index}"
            rng = random.Random(key)
            expected = rng.randint(310, 950)
            cause = rng.choice(("stale", "rule"))
            change = rng.randint(13, 61) * rng.choice((-1, 1))
            condition = ("clean", "contradictory", "both", "missing")[index % 4]
            if stress != "mixed":
                condition = stress
            case_id = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
            metric = FAMILIES[family].metric
            subject = rng.choice(("Dashboard", "Morning report", "Ops report"))
            cases.append(
                Scenario(
                    id=f"{split}-{case_id}",
                    family=family,
                    split=split,
                    profile=profile,
                    volume=volume,
                    depth=depth,
                    contradiction=condition in {"contradictory", "both"},
                    ambiguous=condition == "missing",
                    transient=condition in {"transient", "both"},
                    cause=cause,
                    stale_source=rng.choice(("catalog", "table")),
                    rebuild_allowed=rng.randrange(4) != 0,
                    expected=expected,
                    discrepancy=change,
                    ticket=f"{subject}: {metric} shows {expected + change}; expected {expected}.",
                )
            )
    return cases
