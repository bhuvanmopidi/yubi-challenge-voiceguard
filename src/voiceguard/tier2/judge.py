"""Tier 2: an LLM judge for calls whose Tier 1 score fell in the review band.

Sources (labelled on every adjudication):
* ``llm_cache``: a REAL judgement recorded earlier, replayed from the committed cache
* ``llm_live``:  a real API call made during this run (``VOICEGUARD_TIER2=live`` only)
* ``llm_mock``:  no real judgement available offline → the judge ABSTAINS (the finding stays
  NEEDS_REVIEW). A mock never confirms or clears anything, so it can't fake accuracy.

Failure policy (fail-closed): timeout, API error, refusal, truncated or schema-invalid output,
a missing decision, or the budget cap → ``Tier2Error``. The engine marks that rule ``error``
and the call becomes UNVERIFIED (or FAIL if something else is already confirmed).

Budget: the committed cache doubles as the spend ledger. Before every live call the worst
case (estimated input + ``MAX_TOKENS`` output) is checked against ``BUDGET_CAP_USD`` minus
everything already recorded. A cached call is never sent to the API again.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from voiceguard.schemas import Call, Speaker, VerdictSource
from voiceguard.tier2 import config as cfg
from voiceguard.tier2.prompt import (
    SYSTEM_PROMPT,
    build_user_message,
    cache_key,
    transcript_payload,
)

RuleId = Literal["THREAT_COERCION", "ABUSIVE_LANGUAGE", "MISLEADING_FINANCIAL_CLAIM"]


# ------------------------------------------------------------- structured output
class RuleDecision(BaseModel):
    rule_id: RuleId
    violated: bool
    turn_index: int
    quote: str
    severity: Literal["low", "medium", "high", "critical"]
    reason: str


class JudgeOutput(BaseModel):
    decisions: list[RuleDecision]


# ------------------------------------------------------------------- errors etc.
class Tier2Error(RuntimeError):
    pass


class BudgetExceeded(Tier2Error):
    pass


class Tier2ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Decision:
    rule_id: str
    outcome: str  # confirmed | cleared | abstained | rejected_quote
    source: VerdictSource
    turn_id: int | None = None
    quote: str | None = None
    severity: str | None = None
    reason: str | None = None
    cache_key: str | None = None


# ------------------------------------------------------------------------ cache
class JudgeCache:
    """Append-only JSONL of real judgements. Stores no transcript text: only the key,
    the (redacted) structured answer, and token usage."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.records: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        if self.path.exists():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    rec = json.loads(line)
                    self.records[rec["key"]] = rec

    def get(self, key: str) -> dict[str, Any] | None:
        return self.records.get(key)

    def put(self, rec: dict[str, Any]) -> None:
        with self._lock:
            self._put(rec)

    def _put(self, rec: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(rec, sort_keys=True, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        self.records[rec["key"]] = rec

    @property
    def spent_usd(self) -> float:
        return sum(r["usage"]["cost_usd"] for r in self.records.values())

    @property
    def usage_totals(self) -> dict[str, float]:
        return {
            "calls": len(self.records),
            "input_tokens": sum(r["usage"]["input_tokens"] for r in self.records.values()),
            "output_tokens": sum(r["usage"]["output_tokens"] for r in self.records.values()),
            "cost_usd": round(self.spent_usd, 6),
        }


# ------------------------------------------------------------------ quote check
_WS = re.compile(r"\s+")


def _norm(s: str) -> str:
    s = s.replace("’", "'").replace("‘", "'").replace("“", '"')
    s = s.replace("”", '"').casefold()
    return _WS.sub(" ", s).strip().strip("\"'.,;:!?…")


def quote_is_verbatim(quote: str, turn_text: str) -> bool:
    q = _norm(quote)
    return len(q) >= 12 and q in _norm(turn_text)


# ------------------------------------------------------------------------ judge
class Tier2Judge:
    def __init__(
        self,
        mode: str = "offline",
        cache_path: Path = cfg.DEFAULT_CACHE,
        client: Any = None,
        budget_usd: float = cfg.BUDGET_CAP_USD,
        max_live_calls: int | None = None,
    ):
        if mode not in ("offline", "live"):
            raise Tier2ConfigError(f"unsupported Tier 2 mode {mode!r}")
        self.mode = mode
        self.cache = JudgeCache(cache_path)
        self.budget_usd = budget_usd
        self.max_live_calls = max_live_calls
        self.live_calls = 0
        self._lock = threading.Lock()  # guards budget reservation + cache writes
        self._reserved = 0.0  # worst-case cost of in-flight calls
        self._client = client
        if mode == "live" and client is None:
            from dotenv import load_dotenv  # .env is optional; never printed or logged

            # Explicit path: ONLY ./.env in the working directory. A bare load_dotenv()
            # searches upward from this module's location and can pick up an unrelated
            # .env (AI_AUDIT_LOG #19). An existing environment variable always wins.
            load_dotenv(dotenv_path=Path.cwd() / ".env", override=False)
            if not os.environ.get("ANTHROPIC_API_KEY"):
                raise Tier2ConfigError(
                    "VOICEGUARD_TIER2=live needs ANTHROPIC_API_KEY (environment or .env)"
                )

    @property
    def version_tag(self) -> str:
        return f"t2.{cfg.MODEL_ID}.{cfg.PROMPT_VERSION}"

    def _client_or_create(self) -> Any:
        if self._client is None:
            import anthropic

            self._client = anthropic.Anthropic(timeout=cfg.TIMEOUT_S, max_retries=cfg.MAX_RETRIES)
        return self._client

    # ------------------------------------------------------------- public API
    def judge(self, call: Call, rule_ids: list[str]) -> list[Decision]:
        """One decision per rule. Raises ``Tier2Error`` (fail-closed) on any failure."""
        rule_ids = sorted(set(rule_ids))
        user = build_user_message(call, rule_ids)
        key = cache_key(user)
        rec = self.cache.get(key)
        if rec is not None:
            output, source = self._parse(rec["output"]), VerdictSource.LLM_CACHE
        elif self.mode == "live" and (
            self.max_live_calls is None or self.live_calls < self.max_live_calls
        ):
            output = self._call_api(call, rule_ids, user, key)
            source = VerdictSource.LLM_LIVE
        else:
            return [
                Decision(r, "abstained", VerdictSource.LLM_MOCK, cache_key=key) for r in rule_ids
            ]
        return self._validate(call, rule_ids, output, source, key)

    # ------------------------------------------------------------- internals
    @staticmethod
    def _parse(data: Any) -> JudgeOutput:
        try:
            return JudgeOutput.model_validate(data)
        except ValidationError as exc:
            raise Tier2Error(f"invalid judge output: {exc.error_count()} schema error(s)") from exc

    def _call_api(self, call: Call, rule_ids: list[str], user: str, key: str) -> JudgeOutput:
        est_in = (len(SYSTEM_PROMPT) + len(user)) / 3.0  # conservative chars→tokens
        worst = cfg.cost_usd(int(est_in), cfg.MAX_TOKENS)
        with self._lock:  # check AND reserve atomically, so parallel calls can't overshoot
            committed = self.cache.spent_usd + self._reserved
            if committed + worst > self.budget_usd:
                raise BudgetExceeded(
                    f"budget cap ${self.budget_usd:.2f} would be exceeded "
                    f"(spent+in-flight ${committed:.4f}, worst case next ${worst:.4f})"
                )
            self._reserved += worst
        try:
            return self._send(call, rule_ids, user, key)
        finally:
            with self._lock:
                self._reserved -= worst

    def _send(self, call: Call, rule_ids: list[str], user: str, key: str) -> JudgeOutput:
        import anthropic

        t0 = time.perf_counter()
        try:
            resp = self._client_or_create().messages.parse(
                model=cfg.MODEL_ID,
                max_tokens=cfg.MAX_TOKENS,
                system=SYSTEM_PROMPT,
                messages=[{"role": "user", "content": user}],
                output_format=JudgeOutput,
            )
        except anthropic.APITimeoutError as exc:
            raise Tier2Error("timeout") from exc
        except anthropic.APIError as exc:  # connection, rate limit, 4xx/5xx after retries
            raise Tier2Error(f"api error: {type(exc).__name__}") from exc
        with self._lock:
            self.live_calls += 1
        usage = resp.usage
        cost = cfg.cost_usd(usage.input_tokens, usage.output_tokens)
        rec_usage = {"input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens,
                     "cost_usd": round(cost, 8)}  # fmt: skip
        if resp.stop_reason != "end_turn" or resp.parsed_output is None:
            # Still record the spend (ledger) but never trust the content.
            self.cache.put({"key": key, "call_id": call.call_id, "rules": rule_ids,
                            "model": cfg.MODEL_ID, "prompt_version": cfg.PROMPT_VERSION,
                            "output": None, "stop_reason": resp.stop_reason, "usage": rec_usage,
                            "latency_s": round(time.perf_counter() - t0, 2)})  # fmt: skip
            raise Tier2Error(f"unusable response (stop_reason={resp.stop_reason})")
        output: JudgeOutput = resp.parsed_output
        self.cache.put({"key": key, "call_id": call.call_id, "rules": rule_ids,
                        "model": cfg.MODEL_ID, "prompt_version": cfg.PROMPT_VERSION,
                        "output": output.model_dump(), "stop_reason": resp.stop_reason,
                        "usage": rec_usage,
                        "latency_s": round(time.perf_counter() - t0, 2)})  # fmt: skip
        return output

    def _validate(
        self, call: Call, rule_ids: list[str], output: JudgeOutput | None, source: VerdictSource,
        key: str,
    ) -> list[Decision]:  # fmt: skip
        if output is None:
            raise Tier2Error("cached response was unusable")
        by_rule: dict[str, RuleDecision] = {}
        for d in output.decisions:
            if d.rule_id in rule_ids and d.rule_id not in by_rule:
                by_rule[d.rule_id] = d
        missing = [r for r in rule_ids if r not in by_rule]
        if missing:
            raise Tier2Error(f"judge returned no decision for {missing}")
        texts = {t["turn_index"]: t for t in transcript_payload(call)}
        decisions = []
        for r in rule_ids:
            d = by_rule[r]
            if not d.violated:
                decisions.append(Decision(r, "cleared", source, reason=d.reason, cache_key=key))
                continue
            turn = texts.get(d.turn_index)
            ok = (turn is not None and turn["speaker"] == Speaker.AGENT.value
                  and quote_is_verbatim(d.quote, str(turn["text"])))  # fmt: skip
            decisions.append(
                Decision(
                    r,
                    "confirmed" if ok else "rejected_quote",
                    source,
                    d.turn_index,
                    d.quote,
                    d.severity,
                    d.reason,
                    key,
                )  # fmt: skip
            )
        return decisions
