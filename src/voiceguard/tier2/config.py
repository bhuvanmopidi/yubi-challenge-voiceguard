"""Tier 2 (LLM judge) configuration. Everything that changes judge behaviour lives here."""

from __future__ import annotations

import os
from pathlib import Path

# Haiku-class judge, pinned to an exact model ID (no aliases, no date suffix).
MODEL_ID = "claude-haiku-5-5"
# Anthropic first-party list prices for this model, prompts ≤ 100K tokens (USD per 1M tokens).
PRICE_INPUT_PER_MTOK = 0.10
PRICE_OUTPUT_PER_MTOK = 0.50

PROMPT_VERSION = "judge-v1"  # bump on ANY prompt change: it is part of every cache key
MAX_TOKENS = 4000  # covers adaptive thinking + the small structured answer
TIMEOUT_S = 30.0
MAX_RETRIES = 2  # SDK retries 408/409/429/5xx/connection errors with backoff
BUDGET_CAP_USD = 2.0  # hard cap on TOTAL recorded spend (ledger = the committed cache)

# Rules Tier 2 may adjudicate (semantic rules whose Tier 1 score fell in the review band).
JUDGED_RULES = ("THREAT_COERCION", "ABUSIVE_LANGUAGE", "MISLEADING_FINANCIAL_CLAIM")

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_CACHE = ROOT / "data" / "llm_cache" / "tier2_judgements.jsonl"

MODES = ("off", "offline", "live")


def mode_from_env() -> str:
    """VOICEGUARD_TIER2 = off | offline (default: cache, else mock) | live (cache, else API)."""
    mode = os.environ.get("VOICEGUARD_TIER2", "offline").strip().lower()
    if mode not in MODES:
        raise ValueError(f"VOICEGUARD_TIER2 must be one of {MODES}, got {mode!r}")
    return mode


def cost_usd(input_tokens: int, output_tokens: int) -> float:
    return (input_tokens * PRICE_INPUT_PER_MTOK + output_tokens * PRICE_OUTPUT_PER_MTOK) / 1e6
