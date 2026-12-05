"""Typed model of a policy pack (YAML on disk → validated objects in memory).

The pack is the single source of truth for which rules exist. The synthetic data generator
labels violations with these rule ids, and the engine evaluates them. A test checks that the
two agree.
"""

from __future__ import annotations

import hashlib
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from voiceguard.schemas import Direction, Severity, UseCase

DEFAULT_USE_CASES = tuple(u.value for u in UseCase)

PACKS_DIR = Path(__file__).parent / "packs"
DEFAULT_PACK = PACKS_DIR / "v1.yaml"


class RuleKind(StrEnum):
    CALLING_WINDOW = "calling_window"
    OPENING_DISCLOSURE = "opening_disclosure"
    PRECEDENCE = "precedence"
    PII_EXPOSURE = "pii_exposure"
    RESPONSE_OBLIGATION = "response_obligation"
    SEMANTIC = "semantic"


class AppliesTo(BaseModel):
    """Empty lists / missing keys mean 'all'."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    direction: list[Direction] = Field(default_factory=list)
    use_case: list[str] = Field(default_factory=list)

    def matches(self, direction: Direction, use_case: str) -> bool:
        return (not self.direction or direction in self.direction) and (
            not self.use_case or use_case in self.use_case
        )


class Rule(BaseModel):
    # extra="forbid": a typo in the policy file (e.g. "severty") must fail loudly.
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^[A-Z][A-Z0-9_]{2,63}$")
    title: str
    kind: RuleKind
    tier: int = Field(ge=0, le=2)
    severity: Severity
    applies_to: AppliesTo = Field(default_factory=AppliesTo)
    params: dict[str, Any] = Field(default_factory=dict)
    regulation: str
    source: str = Field(min_length=3, description="Citable regulation or 'Internal policy'.")
    rationale: str
    # Every rule must be exercised by the synthetic training data (a test guard: no rule ships
    # without evaluation data). A rule added live may opt out ONLY with a written reason.
    synthetic_data_exempt: str | None = Field(
        default=None, min_length=10, description="Why this rule has no synthetic scenario yet."
    )


class ScreeningConfig(BaseModel):
    """Risk-based Tier 2 routing: target calibration recall of the LLM screen per use case."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    default_recall: float = Field(default=0.95, ge=0.5, le=0.999)
    by_use_case: dict[str, float] = Field(default_factory=dict)

    def recall_for(self, use_case: str) -> float:
        return self.by_use_case.get(use_case, self.default_recall)

    def max_recall(self) -> float:
        """For calls whose use case the pack doesn't know: the most cautious screen."""
        return max([self.default_recall, *self.by_use_case.values()])


class QASampling(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    pass_sample_rate: float = Field(default=0.01, ge=0.0, le=1.0)
    seed: int = 2026


class PolicyPack(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: str = Field(min_length=1)
    lexicons: str | None = None  # path relative to the pack file
    # Use cases this pack knows. Adding one is a YAML edit; a call with an undeclared use case
    # is still audited, but use-case-specific rules on it are 'unverifiable'.
    use_cases: frozenset[str] = Field(default_factory=lambda: frozenset(DEFAULT_USE_CASES))
    tier2_screening: ScreeningConfig = Field(default_factory=ScreeningConfig)
    qa_sampling: QASampling = Field(default_factory=QASampling)
    rules: list[Rule] = Field(min_length=1)
    content_sha256: str = ""
    lexicon_data: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _unique_ids(self) -> PolicyPack:
        ids = [r.id for r in self.rules]
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            raise ValueError(f"duplicate rule ids: {dupes}")
        # a typo in a use-case name must fail loudly, not silently never match
        used = set(self.tier2_screening.by_use_case)
        for r in self.rules:
            used |= set(r.applies_to.use_case)
        unknown = sorted(used - set(self.use_cases))
        if unknown:
            declared = sorted(self.use_cases)
            raise ValueError(f"use case(s) {unknown} not declared in use_cases: {declared}")
        return self

    @property
    def rule_ids(self) -> list[str]:
        return [r.id for r in self.rules]

    def get(self, rule_id: str) -> Rule:
        for r in self.rules:
            if r.id == rule_id:
                return r
        raise KeyError(rule_id)

    @property
    def effective_version(self) -> str:
        """Version string plus a short content hash, so an edited file never reuses a version."""
        return f"{self.version}+{self.content_sha256[:8]}"


def load_policy_pack(path: str | Path = DEFAULT_PACK) -> PolicyPack:
    """Load a pack and its lexicon. The content hash covers BOTH files: changing a single
    regex changes verdicts, so it must also change the version used in idempotency keys."""
    path = Path(path)
    raw_bytes = path.read_bytes()
    data = yaml.safe_load(raw_bytes)
    digest = hashlib.sha256(raw_bytes)
    if data.get("lexicons"):
        lex_bytes = (path.parent / data["lexicons"]).read_bytes()
        digest.update(b"\n--- lexicons ---\n" + lex_bytes)  # separator avoids ambiguity
        data["lexicon_data"] = yaml.safe_load(lex_bytes)
    data["content_sha256"] = digest.hexdigest()
    return PolicyPack.model_validate(data)
