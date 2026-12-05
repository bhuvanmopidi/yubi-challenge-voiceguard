"""Structured output every judge backend must return (provider-independent)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

RuleId = Literal["THREAT_COERCION", "ABUSIVE_LANGUAGE", "MISLEADING_FINANCIAL_CLAIM"]


class RuleDecision(BaseModel):
    rule_id: RuleId
    violated: bool
    turn_index: int
    quote: str
    severity: Literal["low", "medium", "high", "critical"]
    reason: str


class JudgeOutput(BaseModel):
    decisions: list[RuleDecision]


class TriggerDecision(BaseModel):
    """Did the CUSTOMER really make the request at this turn? (trigger confirmation, P7)"""

    turn_index: int
    requested: bool
    quote: str
    reason: str


class TriggerOutput(BaseModel):
    decisions: list[TriggerDecision]
