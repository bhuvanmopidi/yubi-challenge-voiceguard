"""Provider-agnostic judge backends.

The judge (judge.py) only knows this interface:

    class JudgeBackend(Protocol):
        model_id: str                      # goes into every cache key and policy_version
        price_in_per_mtok: float           # USD per 1M input tokens (budget ledger)
        price_out_per_mtok: float          # USD per 1M output tokens
        def complete(self, system: str, user: str, schema=JudgeOutput) -> BackendReply: ...

``complete`` must return a ``BackendReply`` whose ``output`` is a validated instance of
``schema`` (``JudgeOutput`` for rule judgements, ``TriggerOutput`` for trigger confirmation)
(or ``None`` if the model didn't produce one), and must raise ``BackendTimeout`` /
``BackendError`` for transport failures. Everything else (prompt, injection defence, quote
verification, cache, budget, fail-closed policy) is provider-independent and stays in the
judge. docs/TIER2.md §11 shows how to add an OpenAI or self-hosted (vLLM / Ollama) backend.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel

from voiceguard.tier2 import config as cfg
from voiceguard.tier2.schema import JudgeOutput


class BackendError(RuntimeError):
    """Transport/provider failure (connection, rate limit after retries, 4xx/5xx)."""


class BackendTimeout(BackendError):
    pass


class BackendConfigError(RuntimeError):
    """Backend can't start (e.g. missing credentials)."""


@dataclass(frozen=True)
class BackendReply:
    output: BaseModel | None  # None → unusable (refusal, truncation, invalid JSON)
    stop_reason: str  # "end_turn" means a complete answer; anything else is untrusted
    input_tokens: int
    output_tokens: int


class JudgeBackend(Protocol):
    model_id: str
    price_in_per_mtok: float
    price_out_per_mtok: float

    def complete(
        self, system: str, user: str, schema: type[BaseModel] = JudgeOutput
    ) -> BackendReply: ...


class AnthropicBackend:
    """Claude via the official Anthropic SDK, using structured output (``messages.parse``)."""

    def __init__(
        self,
        client: Any = None,
        model_id: str = cfg.MODEL_ID,
        price_in_per_mtok: float = cfg.PRICE_INPUT_PER_MTOK,
        price_out_per_mtok: float = cfg.PRICE_OUTPUT_PER_MTOK,
    ):
        self.model_id = model_id
        self.price_in_per_mtok = price_in_per_mtok
        self.price_out_per_mtok = price_out_per_mtok
        self._client = client
        if client is None:
            from dotenv import load_dotenv  # .env is optional; never printed or logged

            # Explicit path: ONLY ./.env in the working directory (AI_AUDIT_LOG #19).
            load_dotenv(dotenv_path=Path.cwd() / ".env", override=False)
            if not os.environ.get("ANTHROPIC_API_KEY"):
                raise BackendConfigError(
                    "live Tier 2 needs ANTHROPIC_API_KEY (environment or ./.env)"
                )

    def _get_client(self) -> Any:
        if self._client is None:
            import anthropic

            self._client = anthropic.Anthropic(timeout=cfg.TIMEOUT_S, max_retries=cfg.MAX_RETRIES)
        return self._client

    def complete(
        self, system: str, user: str, schema: type[BaseModel] = JudgeOutput
    ) -> BackendReply:
        import anthropic

        try:
            resp = self._get_client().messages.parse(
                model=self.model_id,
                max_tokens=cfg.MAX_TOKENS,
                system=system,
                messages=[{"role": "user", "content": user}],
                output_format=schema,
            )
        except anthropic.APITimeoutError as exc:
            raise BackendTimeout("timeout") from exc
        except anthropic.APIError as exc:  # connection, rate limit, 4xx/5xx after retries
            raise BackendError(f"api error: {type(exc).__name__}") from exc
        return BackendReply(
            output=resp.parsed_output,
            stop_reason=str(resp.stop_reason),
            input_tokens=int(resp.usage.input_tokens),
            output_tokens=int(resp.usage.output_tokens),
        )
