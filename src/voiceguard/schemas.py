"""Data contracts for VoiceGuard.

There are two families of models:

* **Input** (``Call`` and its parts): what a voice-agent platform sends us. Validation is
  strict on what the policy engine relies on (identity, ordering, timezone-aware
  timestamps) and tolerant of extra fields, so newer producers don't break us.
* **Output** (``CallVerdict`` and its parts): what we emit for every call. Every
  non-PASS verdict carries machine-readable reasons or evidence.

Full human-readable spec: docs/INPUT_FORMAT.md. JSON Schema: docs/schema/call.schema.json
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

SCHEMA_VERSION = "1.0"


# --------------------------------------------------------------------------- input


class Speaker(StrEnum):
    AGENT = "agent"
    CUSTOMER = "customer"
    SYSTEM = "system"


class UseCase(StrEnum):
    """Use cases the shipped policy pack declares. The input field is an open string: a policy
    pack can declare more (``use_cases:`` in YAML) without a code change."""

    COLLECTIONS = "collections"
    LENDING = "lending"
    KYC = "kyc"
    WEALTH_ADVISORY = "wealth_advisory"
    OTHER = "other"


class Direction(StrEnum):
    OUTBOUND = "outbound"
    INBOUND = "inbound"


class _InputModel(BaseModel):
    # extra="allow": unknown fields are kept (not rejected) so producers can add fields
    # without breaking ingestion. Rules never read fields they don't know about.
    model_config = ConfigDict(extra="allow", frozen=True, str_strip_whitespace=False)


class CallMetadata(_InputModel):
    started_at: AwareDatetime | None = Field(
        default=None,
        description="Call start as ISO-8601 with UTC offset, e.g. 2026-12-04T10:15:00+05:30. "
        "Missing or naive (no offset) → the call is still audited, but rules that need the "
        "start time (calling window) are 'unverifiable', so the call can't PASS.",
    )
    ended_at: AwareDatetime | None = None
    customer_timezone: str = Field(
        default="Asia/Kolkata",
        description="IANA zone of the customer. The calling window is evaluated in this zone.",
    )
    use_case: str = Field(
        default=UseCase.OTHER.value,
        pattern=r"^[a-z][a-z0-9_]{0,31}$",
        description="Use case slug, e.g. collections. Values the policy pack doesn't declare "
        "make use-case-specific rules 'unverifiable'.",
    )
    direction: Direction = Direction.OUTBOUND
    language: str = Field(default="en", max_length=16, description="BCP-47-ish tag, e.g. en, hi-en")
    agent_id: str | None = Field(default=None, max_length=128)
    campaign_id: str | None = Field(default=None, max_length=128)

    @field_validator("customer_timezone")
    @classmethod
    def _known_timezone(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown IANA timezone {v!r}") from exc
        return v

    @model_validator(mode="after")
    def _end_after_start(self) -> CallMetadata:
        if self.ended_at is not None and self.started_at and self.ended_at < self.started_at:
            raise ValueError("ended_at is before started_at")
        return self

    def local_start(self) -> datetime:
        """Call start time in the customer's own timezone (callers check ``degraded`` first)."""
        if self.started_at is None:
            raise ValueError("started_at unknown")
        return self.started_at.astimezone(ZoneInfo(self.customer_timezone))


class Turn(_InputModel):
    turn_id: int = Field(ge=0, description="Position in the call; strictly increasing.")
    speaker: Speaker
    text: str = Field(max_length=20_000)
    start_ms: int | None = Field(default=None, ge=0)
    end_ms: int | None = Field(default=None, ge=0)
    asr_confidence: float | None = Field(default=None, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _times_ordered(self) -> Turn:
        if self.start_ms is not None and self.end_ms is not None and self.end_ms < self.start_ms:
            raise ValueError("end_ms is before start_ms")
        return self


class Event(_InputModel):
    """Something the agent *platform* did, as opposed to something said.

    Examples: ``identity_verified``, ``tool_call`` (name=disclose_balance), ``escalated_to_human``.
    ``type`` is an open string so new event kinds don't need a schema change; policies
    decide which types matter.
    """

    type: str = Field(min_length=1, max_length=64)
    turn_id: int = Field(ge=0, description="The turn during/after which the event happened.")
    name: str | None = Field(default=None, max_length=128)
    args: dict[str, Any] = Field(default_factory=dict)


class Call(_InputModel):
    schema_version: str = SCHEMA_VERSION
    call_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:\-]+$")
    metadata: CallMetadata
    turns: list[Turn] = Field(min_length=1, max_length=5_000)
    events: list[Event] = Field(default_factory=list, max_length=5_000)
    degraded: dict[str, str] = Field(
        default_factory=dict,
        description="Set by VoiceGuard's input adapter, never by producers: metadata facts "
        "that were missing or invalid and were dropped (fact → why). Rules that need one of "
        "them report 'unverifiable' instead of the whole call being rejected.",
    )

    @field_validator("schema_version")
    @classmethod
    def _supported_version(cls, v: str) -> str:
        if v.split(".")[0] != SCHEMA_VERSION.split(".")[0]:
            raise ValueError(f"unsupported schema_version {v!r} (supported: {SCHEMA_VERSION}.x)")
        return v

    @model_validator(mode="after")
    def _ordering_and_references(self) -> Call:
        ids = [t.turn_id for t in self.turns]
        if any(b <= a for a, b in zip(ids, ids[1:], strict=False)):
            raise ValueError("turn_id values must be strictly increasing")
        known = set(ids)
        dangling = sorted({e.turn_id for e in self.events if e.turn_id not in known})
        if dangling:
            raise ValueError(f"events reference unknown turn_id(s): {dangling}")
        return self


# -------------------------------------------------------------------------- output


class VerdictStatus(StrEnum):
    PASS = "PASS"  # every applicable rule was checked and none was violated
    FAIL = "FAIL"  # at least one violation, with evidence
    NEEDS_REVIEW = "NEEDS_REVIEW"  # a model was unsure; route to a human
    UNVERIFIED = "UNVERIFIED"  # we could not check the call (bad input, error, timeout)


class VerdictSource(StrEnum):
    """Where a finding came from. Shown in every report so readers know what to trust."""

    RULE = "rule"  # deterministic Tier 0 monitor
    CLASSIFIER = "classifier"  # Tier 1 calibrated model
    LLM_LIVE = "llm_live"  # Tier 2, real API call made during this run
    LLM_CACHE = "llm_cache"  # Tier 2, real API output recorded earlier and replayed
    LLM_MOCK = "llm_mock"  # Tier 2, deterministic stand-in (tests only)
    SYSTEM = "system"  # the pipeline itself (validation, errors)


class Severity(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class Evidence(BaseModel):
    model_config = ConfigDict(frozen=True)

    turn_id: int | None = None
    char_start: int | None = Field(default=None, ge=0)
    char_end: int | None = Field(default=None, ge=0)
    excerpt: str | None = Field(default=None, description="Redacted; never contains raw PII.")
    note: str | None = None


class Finding(BaseModel):
    model_config = ConfigDict(frozen=True)

    rule_id: str
    severity: Severity
    source: VerdictSource
    confidence: float = Field(ge=0.0, le=1.0, default=1.0)
    uncertain: bool = False
    band: str | None = Field(
        default=None, description="Tier 1 band for classifier findings: 'review' or 'screen'."
    )
    regulation_ref: str | None = Field(
        default=None, description="The rule's `source:` citation from the policy pack."
    )
    message: str
    evidence: list[Evidence] = Field(default_factory=list)


class Adjudication(BaseModel):
    """Audit record of one Tier 2 (LLM judge) decision about one rule on one call.

    outcome:
      confirmed       judge found a violation and its verbatim quote was verified → FAIL
      cleared         judge found no violation → the Tier 1 review finding is dropped
      abstained       no real judgement available (mock) → finding stays NEEDS_REVIEW
      rejected_quote  judge cited text that is not in that agent turn → finding stays
                      NEEDS_REVIEW and the fabrication is logged
      error           timeout / API error / bad output / budget → rule ``error`` (fail-closed)
    """

    model_config = ConfigDict(frozen=True)

    rule_id: str
    outcome: str
    source: VerdictSource
    model: str | None = None
    turn_id: int | None = None
    quote: str | None = None
    judge_severity: str | None = None
    reason: str | None = None
    cache_key: str | None = None


class CallVerdict(BaseModel):
    model_config = ConfigDict(frozen=True)

    call_id: str | None = Field(description="None only when the record was too broken to read one.")
    policy_version: str
    engine_version: str
    input_sha256: str
    status: VerdictStatus
    findings: list[Finding] = Field(default_factory=list)
    reasons: list[str] = Field(
        default_factory=list, description="Why a call is UNVERIFIED (validation errors etc.)."
    )
    source_line: int | None = Field(default=None, description="1-based line in the input file.")
    rule_coverage: dict[str, str] = Field(
        default_factory=dict,
        description="Per rule: 'checked', 'not_applicable', 'unverifiable' (an input fact it needs "
        "was missing) or 'error'. Proves what PASS covers.",
    )
    adjudications: list[Adjudication] = Field(
        default_factory=list, description="Tier 2 (LLM judge) decisions on review-band findings."
    )
