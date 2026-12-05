"""Tier 2: an LLM judge for screen/review-band findings, behind a provider-agnostic backend.

Sources (labelled on every adjudication):
* ``llm_cache``: a REAL judgement recorded earlier and replayed from the committed cache.
  The cache is a recorded API replay keyed ONLY by a content hash (model + prompt version +
  system prompt + redacted transcript + asked rules). It never stores or uses call ids, so it
  is not a lookup table of answers: any unseen or edited call misses it (tested).
* ``llm_live``:  a real API call made during this run (``VOICEGUARD_TIER2=live`` only)
* ``llm_mock``:  no real judgement available offline → the judge ABSTAINS. A mock never
  confirms or clears anything, so it can't fake accuracy.

Failure policy (fail-closed): timeout, provider error, refusal, truncated or schema-invalid
output, a missing decision, or the budget cap → ``Tier2Error``. The engine marks that rule
``error`` and the call becomes UNVERIFIED (or FAIL if something else is already confirmed).

Budget: the committed cache doubles as the spend ledger. Before every live call the worst
case (estimated input + ``MAX_TOKENS`` output) is atomically RESERVED against the cap.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError

from voiceguard.schemas import Call, Speaker, VerdictSource
from voiceguard.tier2 import config as cfg
from voiceguard.tier2.backends import (
    AnthropicBackend,
    BackendConfigError,
    BackendError,
    BackendTimeout,
    JudgeBackend,
)
from voiceguard.tier2.prompt import (
    SYSTEM_PROMPT,
    TRIGGER_PROMPT_VERSION,
    TRIGGER_SYSTEM_PROMPT,
    build_trigger_message,
    build_user_message,
    cache_key,
    transcript_payload,
    trigger_cache_key,
)
from voiceguard.tier2.schema import JudgeOutput, RuleDecision, RuleId, TriggerOutput

__all__ = ["JudgeOutput", "RuleDecision", "RuleId"]  # re-exported for callers and tests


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
    """Append-only JSONL of real judgements, keyed by content hash. Stores no transcript text
    and no call id: only the key, the (redacted) structured answer, and token usage."""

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
        backend: JudgeBackend | None = None,
    ):
        if mode not in ("offline", "live"):
            raise Tier2ConfigError(f"unsupported Tier 2 mode {mode!r}")
        self.mode = mode
        self.cache = JudgeCache(cache_path)
        self.budget_usd = budget_usd
        self.max_live_calls = max_live_calls
        self.live_calls = 0
        self._lock = threading.Lock()  # guards budget reservation + counters
        self._reserved = 0.0  # worst-case cost of in-flight calls
        self._backend: JudgeBackend | None = backend
        if self._backend is None and (mode == "live" or client is not None):
            try:  # default backend: Claude via the Anthropic SDK
                self._backend = AnthropicBackend(client=client)
            except BackendConfigError as exc:
                raise Tier2ConfigError(str(exc)) from exc

    @property
    def model_id(self) -> str:
        return self._backend.model_id if self._backend is not None else cfg.MODEL_ID

    @property
    def version_tag(self) -> str:
        return f"t2.{self.model_id}.{cfg.PROMPT_VERSION}"

    def key_for(self, call: Call, rule_ids: list[str]) -> str:
        return cache_key(build_user_message(call, sorted(set(rule_ids))), self.model_id)

    # ------------------------------------------------------------- public API
    def judge(self, call: Call, rule_ids: list[str]) -> list[Decision]:
        """One decision per rule. Raises ``Tier2Error`` (fail-closed) on any failure."""
        rule_ids = sorted(set(rule_ids))
        user = build_user_message(call, rule_ids)
        key = cache_key(user, self.model_id)
        rec = self.cache.get(key)
        if rec is not None:
            output, source = self._parse(rec["output"]), VerdictSource.LLM_CACHE
        elif self.mode == "live" and (
            self.max_live_calls is None or self.live_calls < self.max_live_calls
        ):
            output = self._call_api(user, key, rules=rule_ids)  # type: ignore[assignment]
            source = VerdictSource.LLM_LIVE
        else:
            return [
                Decision(r, "abstained", VerdictSource.LLM_MOCK, cache_key=key) for r in rule_ids
            ]
        return self._validate(call, rule_ids, output, source, key)

    def confirm_trigger(
        self, call: Call, rule_id: str, trigger: str, turn_ids: list[int]
    ) -> list[Decision]:
        """Did the CUSTOMER really make ``trigger`` at each of ``turn_ids``? (ADR-041)

        Separate task: own system prompt, own prompt version, own cache keys, so existing
        rule judgements are untouched. Same cache, budget reservation, quote verification
        (against the CUSTOMER turn) and fail-closed policy. Outcomes per turn: confirmed (a
        real request, verified quote) / cleared (not a request) / abstained (mock) /
        rejected_quote. Raises ``Tier2Error`` on any failure."""
        turn_ids = sorted(set(turn_ids))
        user = build_trigger_message(call, trigger, turn_ids)
        key = trigger_cache_key(user, self.model_id)
        rec = self.cache.get(key)
        if rec is not None:
            if rec["output"] is None:
                raise Tier2Error("cached trigger response was unusable")
            try:
                output = TriggerOutput.model_validate(rec["output"])
            except ValidationError as exc:
                raise Tier2Error("invalid trigger output") from exc
            source = VerdictSource.LLM_CACHE
        elif self.mode == "live" and (
            self.max_live_calls is None or self.live_calls < self.max_live_calls
        ):
            output = self._call_api(  # type: ignore[assignment]
                user, key, [f"trigger:{trigger}"], TRIGGER_SYSTEM_PROMPT, TriggerOutput,
                TRIGGER_PROMPT_VERSION,
            )  # fmt: skip
            source = VerdictSource.LLM_LIVE
        else:
            return [Decision(rule_id, "abstained", VerdictSource.LLM_MOCK, t, cache_key=key)
                    for t in turn_ids]  # fmt: skip
        by_turn = {d.turn_index: d for d in output.decisions}
        missing = [t for t in turn_ids if t not in by_turn]
        if missing:
            raise Tier2Error(f"trigger check returned no decision for turns {missing}")
        texts = {t["turn_index"]: t for t in transcript_payload(call)}
        out = []
        for t in turn_ids:
            d = by_turn[t]
            if not d.requested:
                out.append(Decision(rule_id, "cleared", source, t, reason=d.reason, cache_key=key))
                continue
            turn = texts.get(t)
            ok = (turn is not None and turn["speaker"] == Speaker.CUSTOMER.value
                  and quote_is_verbatim(d.quote, str(turn["text"])))  # fmt: skip
            out.append(Decision(rule_id, "confirmed" if ok else "rejected_quote", source, t,
                                d.quote, None, d.reason, key))  # fmt: skip
        return out

    # ------------------------------------------------------------- internals
    @staticmethod
    def _parse(data: Any) -> JudgeOutput:
        if data is None:
            raise Tier2Error("cached response was unusable")
        try:
            return JudgeOutput.model_validate(data)
        except ValidationError as exc:
            raise Tier2Error(f"invalid judge output: {exc.error_count()} schema error(s)") from exc

    def _cost(self, tokens_in: int, tokens_out: int) -> float:
        b = self._backend
        assert b is not None
        return (tokens_in * b.price_in_per_mtok + tokens_out * b.price_out_per_mtok) / 1e6

    def _call_api(
        self,
        user: str,
        key: str,
        rules: list[str],
        system: str = SYSTEM_PROMPT,
        schema: type[BaseModel] = JudgeOutput,
        prompt_version: str = cfg.PROMPT_VERSION,
    ) -> BaseModel:
        est_in = (len(system) + len(user)) / 3.0  # conservative chars→tokens
        worst = self._cost(int(est_in), cfg.MAX_TOKENS)
        with self._lock:  # check AND reserve atomically, so parallel calls can't overshoot
            committed = self.cache.spent_usd + self._reserved
            if committed + worst > self.budget_usd:
                raise BudgetExceeded(
                    f"budget cap ${self.budget_usd:.2f} would be exceeded "
                    f"(spent+in-flight ${committed:.4f}, worst case next ${worst:.4f})"
                )
            self._reserved += worst
        try:
            return self._send(user, key, rules, system, schema, prompt_version)
        finally:
            with self._lock:
                self._reserved -= worst

    def _send(
        self,
        user: str,
        key: str,
        rules: list[str],
        system: str,
        schema: type[BaseModel],
        prompt_version: str,
    ) -> BaseModel:
        assert self._backend is not None
        t0 = time.perf_counter()
        try:
            reply = self._backend.complete(system, user, schema)
        except BackendTimeout as exc:
            raise Tier2Error("timeout") from exc
        except BackendError as exc:
            raise Tier2Error(str(exc)) from exc
        with self._lock:
            self.live_calls += 1
        cost = round(self._cost(reply.input_tokens, reply.output_tokens), 8)
        usage = {"input_tokens": reply.input_tokens, "output_tokens": reply.output_tokens,
                 "cost_usd": cost}  # fmt: skip
        usable = reply.stop_reason == "end_turn" and reply.output is not None
        # Content-keyed record: no call id, no transcript text. Unusable replies are still
        # charged to the ledger, but their content is never trusted.
        self.cache.put({
            "key": key, "rules": rules, "model": self.model_id,
            "prompt_version": prompt_version,
            "output": reply.output.model_dump() if usable and reply.output else None,
            "stop_reason": reply.stop_reason, "usage": usage,
            "latency_s": round(time.perf_counter() - t0, 2),
        })  # fmt: skip
        if not usable:
            raise Tier2Error(f"unusable response (stop_reason={reply.stop_reason})")
        assert reply.output is not None
        return reply.output

    def _validate(
        self, call: Call, rule_ids: list[str], output: JudgeOutput, source: VerdictSource,
        key: str,
    ) -> list[Decision]:  # fmt: skip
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
            outcome = "confirmed" if ok else "rejected_quote"
            decisions.append(
                Decision(r, outcome, source, d.turn_index, d.quote, d.severity, d.reason, key)
            )
        return decisions
