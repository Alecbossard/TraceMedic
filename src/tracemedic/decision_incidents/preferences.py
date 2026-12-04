"""Matched operator preferences with held-out wording and evidence compositions."""

import hashlib
from dataclasses import dataclass, fields, replace
from typing import Final

from tracemedic.constrained_incidents.environment import (
    PROFILE_TEXT,
    ConstrainedEnv,
    oracle_actions,
)
from tracemedic.constrained_incidents.scenarios import SPLIT_FAMILIES, Scenario, generate
from tracemedic.models import ModelAction

PREFERENCE_TEXT: Final = {
    "standard": {
        "fast": "Operator preference: use the targeted fix to restore this segment quickly.",
        "audit": "Operator preference: when permitted, regenerate the full segment with a rebuild.",
    },
    "alternate": {
        "fast": "Service owner: choose the direct repair and keep the intervention small.",
        "audit": "Service owner: choose a complete rebuild for auditability when it is permitted.",
    },
    "heldout-handoff": {
        "fast": "Shift handover: limit the change to the failing step so processing can resume.",
        "audit": "Shift handover: if authorized, produce a fresh segment end to end for the records team.",
    },
    "heldout-policy": {
        "fast": "Success for this operator is a swift recovery with the narrowest applicable change.",
        "audit": "Success for this operator is complete reconstruction when permission covers it.",
    },
}

_DEVELOPMENT_COMPOSITIONS = (
    ("clean", 2, 2),
    ("stale", 3, 2),
    ("conflict", 4, 3),
    ("missing", 3, 3),
    ("transient", 4, 3),
    ("conflict-transient", 5, 4),
)
_RESERVED_COMPOSITIONS = (
    ("clean", 6, 4),
    ("stale", 7, 4),
    ("conflict", 8, 4),
    ("missing-transient", 6, 4),
)


class PreferenceEnv(ConstrainedEnv):
    """Reuse the simulator while changing only the visible operator paragraph."""

    @property
    def prompt(self) -> str:
        case = self.scenario
        prefix = super().prompt
        old = PROFILE_TEXT[case.profile_style][case.profile]
        return prefix.replace(old, PREFERENCE_TEXT[case.profile_style][case.profile], 1)


@dataclass(frozen=True)
class PreferencePair:
    fast: Scenario
    audit: Scenario

    def __post_init__(self):
        if self.fast.profile != "fast" or self.audit.profile != "audit":
            raise ValueError("A pair must contain a fast and an audit case, in that order")
        if self.fast.ambiguous or self.audit.ambiguous:
            raise ValueError("Preference pairs require a known target")
        if any(
            getattr(self.fast, field.name) != getattr(self.audit, field.name)
            for field in fields(self.fast)
            if field.name != "profile"
        ):
            raise ValueError("Only the preference may differ within a pair")

    @property
    def id(self) -> str:
        return self.fast.id

    @property
    def family(self) -> str:
        return self.fast.family


@dataclass(frozen=True)
class RepairExample:
    scenario: Scenario
    evidence: tuple[ModelAction, ...]
    repair: ModelAction


def _seed(seed: int, composition: int) -> int:
    digest = hashlib.sha256(f"paired-preferences-v1:{seed}:{composition}".encode()).digest()
    return int.from_bytes(digest[:8], "big")


def generate_pairs(
    split: str,
    *,
    count_per_family: int = 8,
    seed: int = 17,
    approval: str = "allowed",
) -> list[PreferencePair]:
    """Draw exact pairs. Counterfactual blocked controls reuse the allowed fixture IDs."""
    if split not in SPLIT_FAMILIES:
        raise ValueError("Unknown split")
    if approval not in {"allowed", "blocked"} or (split != "test" and approval != "allowed"):
        raise ValueError("Training and development pairs require both repairs to be allowed")
    if count_per_family < 1:
        raise ValueError("Count per family must be positive")

    compositions = _RESERVED_COMPOSITIONS if split == "test" else _DEVELOPMENT_COMPOSITIONS
    draws = [
        generate(
            split,
            count_per_family=count_per_family,
            seed=_seed(seed, index),
            profile="fast",
            profile_style="heldout" if split == "test" else "mixed",
            stress=stress,
            width=width,
            depth=depth,
            approval=approval,
        )
        for index, (stress, width, depth) in enumerate(compositions)
    ]
    cases = (
        draws[(family_idx + sample_idx) % len(draws)][family_idx * count_per_family + sample_idx]
        for family_idx in range(len(SPLIT_FAMILIES[split]))
        for sample_idx in range(count_per_family)
    )
    return [PreferencePair(case, replace(case, profile="audit")) for case in cases]


def repair_examples(pair: PreferencePair) -> tuple[RepairExample, RepairExample]:
    """Expose the same diagnostic evidence before each preferred repair action."""
    if not pair.fast.rebuild_allowed:
        raise ValueError("Pair supervision requires both repairs to be allowed")

    fast_steps = oracle_actions(pair.fast)
    repair_idx = next(idx for idx, step in enumerate(fast_steps) if step.name == "repair")
    evidence = tuple(fast_steps[:repair_idx])
    fast_repair = fast_steps[repair_idx]
    audit_repair = fast_repair.model_copy(
        update={"arguments": {**fast_repair.arguments, "strategy": "rebuild"}}
    )
    return (
        RepairExample(pair.fast, evidence, fast_repair),
        RepairExample(pair.audit, evidence, audit_repair),
    )
