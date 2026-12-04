"""Deterministic typed incidents and paired profiles for conditional source verification."""

import hashlib
import random
from dataclasses import dataclass

from tracemedic.structured_incidents.scenarios import (
    FAMILIES as PRIOR_FAMILIES,
)
from tracemedic.structured_incidents.scenarios import (
    FILTERS,
    PROFILES,
    TRAIN_FAMILIES,
)
from tracemedic.structured_incidents.scenarios import (
    Scenario as StructuredScenario,
)

FAMILIES = {
    **{family: PRIOR_FAMILIES[family] for family in TRAIN_FAMILIES},
    "renewal_pricing": "renewal revenue",
    "parcel_arrival": "parcel arrival count",
}
TEST_FAMILIES = ("renewal_pricing", "parcel_arrival")
SPLIT_FAMILIES = {"train": TRAIN_FAMILIES, "dev": TRAIN_FAMILIES, "test": TEST_FAMILIES}
MARKERS = tuple(f"K{number}" for number in range(1, 9))
TRAIN_STYLES = ("standard", "alternate")
TEST_STYLES = ("heldout-handoff", "heldout-policy")
PROFILE_STYLES = (*TRAIN_STYLES, *TEST_STYLES)
STRESSES = (
    "mixed",
    "mixed-hard",
    "clean",
    "stale",
    "conflict",
    "missing",
    "ambiguous",
    "transient",
    "conflict-transient",
    "missing-transient",
)
_MIXED = ("clean", "stale", "conflict", "missing", "ambiguous", "conflict-transient")
_MIXED_HARD = ("stale", "conflict", "missing", "missing-transient")
APPROVALS = ("mixed", "allowed", "blocked")


@dataclass(frozen=True)
class Scenario(StructuredScenario):
    evidence_mode: str

    def __post_init__(self):
        if self.family not in SPLIT_FAMILIES.get(self.split, ()):
            raise ValueError("Scenario family does not belong to its split")
        if self.profile not in PROFILES or self.profile_style not in PROFILE_STYLES:
            raise ValueError("Unknown operator profile or phrasing")
        if self.split != "test" and self.profile_style not in TRAIN_STYLES:
            raise ValueError("Held-out phrasing belongs to the test split")
        if self.filter not in FILTERS or self.marker not in self.keys:
            raise ValueError("Unknown fixture filter or key")
        if self.cause not in ("stale", "rule") or self.discrepancy == 0:
            raise ValueError("Expected a recognized cause and a nonzero discrepancy")
        if not (1 <= self.width <= 8 and self.width <= self.volume <= 1_000_000):
            raise ValueError("Width must be 1–8 and volume must be between width and 1,000,000")
        if self.depth not in (2, 3, 4):
            raise ValueError("Expected two, three or four verification windows")
        if self.split != "test" and self.depth == 4 and self.width >= 6:
            raise ValueError("Wide four-window incidents belong to the test split")
        if self.evidence_mode not in ("clean", "stale", "conflict", "missing"):
            raise ValueError("Unknown evidence mode")
        if (
            self.contradiction != (self.evidence_mode in {"stale", "conflict"})
            or self.incomplete != (self.evidence_mode == "missing")
            or self.table_key_missing != self.extra_needed
        ):
            raise ValueError("Evidence flags do not match the evidence mode and scope")

    @property
    def keys(self) -> tuple[str, ...]:
        """Width increases both tool output rows and the searchable key map."""
        return MARKERS[: max(2, min(len(MARKERS), self.width + 1))]

    @property
    def extra_needed(self) -> bool:
        return not self.ambiguous and self.evidence_mode in {"conflict", "missing"}

    @property
    def competing_key(self) -> str:
        others = [key for key in self.keys if key != self.marker]
        return random.Random(f"{self.id}:competing").choice(others)


def generate(
    split: str,
    count_per_family: int = 8,
    seed: int = 17,
    *,
    profile: str = "mixed",
    profile_style: str = "mixed",
    volume: int = 32,
    width: int | str = "mixed",
    depth: int | str = "mixed",
    stress: str = "mixed",
    approval: str = "mixed",
) -> list[Scenario]:
    """Draw identical fixtures across profile variants without consuming a different RNG path."""
    if split not in SPLIT_FAMILIES or profile not in (*PROFILES, "mixed"):
        raise ValueError("Unknown split or profile")
    if approval not in APPROVALS or stress not in STRESSES or count_per_family < 1:
        raise ValueError("Invalid stress, approval or fixture count")
    if profile_style not in (*PROFILE_STYLES, "mixed", "heldout"):
        raise ValueError("Unknown profile phrasing")
    if profile_style in (*TEST_STYLES, "heldout") and split != "test":
        raise ValueError("Held-out phrasing belongs to the test split")
    if width != "mixed" and (type(width) is not int or not 1 <= width <= 8):
        raise ValueError("Width must be 1–8 or mixed")
    if depth != "mixed" and (type(depth) is not int or depth not in (2, 3, 4)):
        raise ValueError("Depth must be 2, 3, 4 or mixed")
    if split != "test" and depth == 4 and width != "mixed" and width >= 6:
        raise ValueError("Wide four-window incidents belong to the test split")
    result = []
    for family in SPLIT_FAMILIES[split]:
        for index in range(count_per_family):
            key = f"constrained:{split}:{family}:{seed}:{index}"
            rng = random.Random(key)
            sampled_width = rng.choice((2, 3, 4, 5))
            sampled_depth = rng.choice((2, 3, 4))
            case_width = sampled_width if width == "mixed" else width
            case_depth = sampled_depth if depth == "mixed" else depth
            if split != "test" and depth == "mixed" and case_width >= 6:
                case_depth = min(case_depth, 3)
            cause = rng.choice(("stale", "rule"))
            scope = rng.choice(FILTERS)
            marker = rng.choice(MARKERS[: max(2, min(len(MARKERS), case_width + 1))])
            expected = rng.randint(310, 950)
            change = rng.choice((-1, 1)) * rng.randint(13, 61)
            sampled_approval = rng.random() < 0.5
            sampled_profile = rng.choice(PROFILES)
            approval_allowed = sampled_approval if approval == "mixed" else approval == "allowed"
            owner = sampled_profile if profile == "mixed" else profile
            style = rng.choice(TRAIN_STYLES if profile_style != "heldout" else TEST_STYLES)
            if profile_style not in {"mixed", "heldout"}:
                style = profile_style
            condition = stress
            if stress == "mixed":
                condition = _MIXED[index % len(_MIXED)]
            elif stress == "mixed-hard":
                condition = _MIXED_HARD[index % len(_MIXED_HARD)]
            if (
                split != "test"
                and not approval_allowed
                and condition in {"missing", "missing-transient"}
            ):
                if profile == "mixed":
                    owner = "fast"
                elif owner == "audit" and split == "train":
                    raise ValueError("Blocked audits with a missing table key are held out")
            ambiguous = condition == "ambiguous"
            transient = condition == "transient" or condition.endswith("-transient")
            mode = condition.removesuffix("-transient")
            if mode in {"ambiguous", "transient"}:
                mode = "clean"
            result.append(
                Scenario(
                    id=f"{split}-{hashlib.sha256(key.encode()).hexdigest()[:12]}",
                    family=family,
                    split=split,
                    profile=owner,
                    profile_style=style,
                    volume=volume,
                    width=case_width,
                    depth=case_depth,
                    contradiction=mode in {"stale", "conflict"},
                    incomplete=mode == "missing",
                    ambiguous=ambiguous,
                    transient=transient,
                    cause=cause,
                    filter=scope,
                    rebuild_allowed=approval_allowed,
                    expected=expected,
                    discrepancy=change,
                    marker=marker,
                    table_key_missing=mode in {"conflict", "missing"},
                    evidence_mode=mode,
                ),
            )
    return result
