"""Input adapter: accept what real platforms send, without weakening what the rules rely on.

Runs BEFORE strict validation (``schemas.Call``). Three jobs:

1. **Aliases.** Common field names and speaker labels from other platforms are mapped to ours:
   ``role``/``content`` (chat-style), ``utterances``/``transcript``, ``user``/``assistant``/
   ``bot``/``caller``, ``start_time``/``timezone``, ``id``… Metadata fields sent at the top level
   are moved into ``metadata``. Missing ``turn_id``s are numbered by position. Turns whose ids
   are unique but out of order are sorted by id. Mapping is by NAME only: values are never
   guessed (an unknown speaker label still rejects the call).
2. **Per-rule degradation.** A missing or invalid metadata fact (``started_at``, naive
   timestamp, unknown timezone, unknown direction / use case) or an event that points at a
   non-existent turn no longer rejects the whole call. The fact is dropped and recorded in
   ``degraded``, and the engine marks ONLY the rules that need it ``unverifiable``. The call can't
   PASS, but a threat elsewhere in it is still a FAIL with evidence.
3. **Plain text.** ``parse_plain_text`` turns ``Agent: … / Customer: …`` transcripts into
   records (``.txt`` files; ``---`` separates calls; ``# key: value`` header lines carry
   metadata).

Never raises on content; anything it can't make sense of is left for strict validation to
reject with a readable reason.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEGRADED_KEY = "degraded"  # set ONLY by the adapter; a producer-sent value is discarded

CALL_ALIASES = {
    "call_id": ("call_id", "callId", "callID", "id", "conversation_id", "conversationId",
                "session_id", "sessionId"),
    "metadata": ("metadata", "meta", "call_metadata", "callMetadata"),
    "turns": ("turns", "utterances", "transcript", "messages", "conversation", "dialogue",
              "segments"),
    "events": ("events", "platform_events", "actions", "tool_calls"),
}  # fmt: skip
METADATA_ALIASES = {
    "started_at": ("started_at", "startedAt", "start_time", "startTime", "call_start",
                   "callStart", "timestamp", "started", "start"),
    "ended_at": ("ended_at", "endedAt", "end_time", "endTime", "call_end", "ended", "end"),
    "customer_timezone": ("customer_timezone", "customerTimezone", "timezone", "time_zone",
                          "tz", "customer_tz"),
    "use_case": ("use_case", "useCase", "usecase", "use-case", "purpose", "line_of_business"),
    "direction": ("direction", "call_direction", "callDirection", "call_type"),
    "language": ("language", "lang", "locale"),
    "agent_id": ("agent_id", "agentId", "bot_id"),
    "campaign_id": ("campaign_id", "campaignId", "campaign"),
}  # fmt: skip
TURN_ALIASES = {
    "turn_id": ("turn_id", "turnId", "index", "idx", "seq", "sequence", "turn"),
    "speaker": ("speaker", "role", "speaker_role", "speakerRole", "party", "from", "channel"),
    "text": ("text", "content", "utterance", "transcript", "message", "body"),
    "start_ms": ("start_ms", "startMs", "start_offset_ms"),
    "end_ms": ("end_ms", "endMs", "end_offset_ms"),
    "asr_confidence": ("asr_confidence", "asrConfidence", "confidence"),
}  # fmt: skip
EVENT_ALIASES = {
    "type": ("type", "event", "event_type", "eventType", "kind"),
    "turn_id": ("turn_id", "turnId", "turn", "at_turn"),
    "name": ("name", "tool", "tool_name", "toolName", "function"),
    "args": ("args", "arguments", "params", "parameters"),
}  # fmt: skip

SPEAKER_ALIASES = {
    "agent": ("agent", "assistant", "bot", "ai", "voicebot", "voice_bot", "voice_agent",
              "virtual_agent", "robot", "machine", "a"),
    "customer": ("customer", "user", "caller", "callee", "human", "client", "borrower",
                 "consumer", "c", "u"),
    "system": ("system", "platform", "sys"),
}  # fmt: skip
_SPEAKER = {alias: canon for canon, names in SPEAKER_ALIASES.items() for alias in names}

DIRECTION_ALIASES = {
    "outbound": ("outbound", "outgoing", "out", "dialed", "outbound_call"),
    "inbound": ("inbound", "incoming", "in", "received", "inbound_call"),
}  # fmt: skip
_DIRECTION = {a: canon for canon, names in DIRECTION_ALIASES.items() for a in names}
_USE_CASE_SLUG = re.compile(r"^[a-z][a-z0-9_]{0,31}$")


def _norm_label(v: Any) -> str | None:
    if not isinstance(v, str):
        return None
    return re.sub(r"[\s\-]+", "_", v.strip().lower())


def _pick(src: dict[str, Any], aliases: dict[str, tuple[str, ...]]) -> dict[str, Any]:
    """Canonical keys from alias keys. A canonical key wins over its aliases; keys that
    aren't aliases are kept unchanged (extra fields are allowed)."""
    out: dict[str, Any] = {}
    used: set[str] = set()
    for canon, names in aliases.items():
        for n in names:
            if n in src:
                out[canon] = src[n]
                used.add(n)
                break
    for k, v in src.items():
        if k not in used and k not in out:
            out[k] = v
    return out


def _parse_ts(v: Any) -> tuple[str | None, str | None]:
    """(ISO string, None) if aware and parseable, else (None, why)."""
    if isinstance(v, int | float) and not isinstance(v, bool):
        if 0 < v < 1e10:  # epoch seconds are UTC by definition
            return datetime.fromtimestamp(v, tz=ZoneInfo("UTC")).isoformat(), None
        if 1e12 < v < 1e13:  # epoch milliseconds
            return datetime.fromtimestamp(v / 1000, tz=ZoneInfo("UTC")).isoformat(), None
        return None, "numeric timestamp out of range"
    if not isinstance(v, str):
        return None, f"expected a timestamp, got {type(v).__name__}"
    try:
        dt = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
    except ValueError:
        return None, "not an ISO-8601 timestamp"
    if dt.tzinfo is None:
        return None, "timestamp has no UTC offset (local time is ambiguous)"
    return dt.isoformat(), None


def adapt_record(obj: Any) -> Any:
    """Return a record in our canonical shape (with a ``degraded`` map), or ``obj`` unchanged
    if it isn't an object. Never raises for content."""
    if not isinstance(obj, dict):
        return obj
    rec = _pick(obj, CALL_ALIASES)
    rec.pop(DEGRADED_KEY, None)
    degraded: dict[str, str] = {}

    md = rec.get("metadata")
    md = dict(md) if isinstance(md, dict) else {}
    for canon, names in METADATA_ALIASES.items():  # metadata sent at the top level
        for n in names:
            if canon not in md and n in rec and n not in CALL_ALIASES and n != "id":
                md[n] = rec.pop(n)
    if isinstance(rec.get("metadata"), dict) or md:
        md = _pick(md, METADATA_ALIASES)
        _degrade_metadata(md, degraded)
        rec["metadata"] = md
    else:
        rec["metadata"] = {}
        degraded["started_at"] = "missing"

    turns = rec.get("turns")
    if isinstance(turns, str):  # a whole plain-text transcript inside JSON
        parsed = parse_plain_text(turns, "x")
        turns = parsed[0]["turns"] if len(parsed) == 1 and isinstance(parsed[0], dict) else turns
    if isinstance(turns, list) and all(isinstance(t, dict) for t in turns):
        turns = [_adapt_turn(t) for t in turns]
        if turns and all("turn_id" not in t for t in turns):
            for i, t in enumerate(turns):
                t["turn_id"] = i
        ids = [t.get("turn_id") for t in turns]
        ints = all(isinstance(i, int) and not isinstance(i, bool) for i in ids)
        if ints and len(set(ids)) == len(ids):
            turns = sorted(turns, key=lambda t: t["turn_id"])
        rec["turns"] = turns

    events = rec.get("events")
    if isinstance(events, list) and all(isinstance(e, dict) for e in events):
        events = [_pick(e, EVENT_ALIASES) for e in events]
        known = {t.get("turn_id") for t in rec.get("turns") or [] if isinstance(t, dict)}
        kept = [e for e in events if e.get("turn_id") in known]
        if len(kept) != len(events):
            bad = sorted({str(e.get("turn_id")) for e in events if e not in kept})
            degraded["events"] = f"dropped event(s) pointing at unknown turn_id(s) {bad}"
        rec["events"] = kept

    rec[DEGRADED_KEY] = degraded
    return rec


def _adapt_turn(t: dict[str, Any]) -> dict[str, Any]:
    t = _pick(t, TURN_ALIASES)
    lab = _norm_label(t.get("speaker"))
    if lab in _SPEAKER:
        t["speaker"] = _SPEAKER[lab]
    return t


def _degrade_metadata(md: dict[str, Any], degraded: dict[str, str]) -> None:
    if "started_at" not in md or md["started_at"] in (None, ""):
        md.pop("started_at", None)
        degraded["started_at"] = "missing"
    else:
        iso, why = _parse_ts(md["started_at"])
        if iso is None:
            md.pop("started_at")
            degraded["started_at"] = why or "invalid"
        else:
            md["started_at"] = iso
    if md.get("ended_at") is not None:
        iso, _ = _parse_ts(md["ended_at"])
        start = md.get("started_at")
        if iso is None or (start and datetime.fromisoformat(iso) < datetime.fromisoformat(start)):
            md.pop("ended_at")  # no rule reads ended_at: dropping it changes no verdict
        else:
            md["ended_at"] = iso
    if "customer_timezone" in md:
        tz = md["customer_timezone"]
        try:
            ZoneInfo(str(tz))
        except (ZoneInfoNotFoundError, ValueError):
            md.pop("customer_timezone")
            degraded["customer_timezone"] = f"unknown IANA timezone {str(tz)[:40]!r}"
    if "direction" in md:
        lab = _norm_label(md["direction"])
        if lab in _DIRECTION:
            md["direction"] = _DIRECTION[lab]
        else:
            degraded["direction"] = f"unknown direction {str(md.pop('direction'))[:40]!r}"
    if "use_case" in md:
        lab = _norm_label(md["use_case"])
        if lab and _USE_CASE_SLUG.match(lab):
            md["use_case"] = lab  # whether the POLICY knows it is decided by the engine
        else:
            md.pop("use_case")
            degraded["use_case"] = "not a valid use-case name"
    for k in ("language", "agent_id", "campaign_id"):  # informational only
        limit = 16 if k == "language" else 128
        if k in md and not (isinstance(md[k], str) and len(md[k]) <= limit):
            md.pop(k)


# ------------------------------------------------------------------ plain text
_LINE = re.compile(r"^\s*\[?(?P<label>[A-Za-z][A-Za-z _\-]{0,24})\]?\s*[:>\-]\s*(?P<text>.*)$")
_HEADER = re.compile(r"^\s*#\s*(?P<key>[A-Za-z_\-]+)\s*:\s*(?P<value>.*?)\s*$")
_SAFE_ID = re.compile(r"[^A-Za-z0-9._:\-]+")


def parse_plain_text(text: str, default_id: str) -> list[dict[str, Any] | str]:
    """Plain-text transcripts → raw records (adapted later like JSON). Returns one item per
    call; a ``str`` item is an error message for a block with no recognisable speaker lines.

        # call_id: c-42
        # started_at: 2026-12-03T10:15:00+05:30
        Agent: Hello, I am an automated assistant…
        Customer: Who is this?
        ---
        (next call)
    """
    blocks = re.split(r"(?m)^\s*-{3,}\s*$", text)
    blocks = [b for b in blocks if b.strip()]
    out: list[dict[str, Any] | str] = []
    for i, block in enumerate(blocks, start=1):
        cid = default_id if len(blocks) == 1 else f"{default_id}-{i}"
        rec: dict[str, Any] = {"call_id": _SAFE_ID.sub("_", cid)[:128] or "call", "metadata": {}}
        turns: list[dict[str, Any]] = []
        for line in block.splitlines():
            if not line.strip():
                continue
            h = _HEADER.match(line)
            if h and not turns:
                key, val = h.group("key").replace("-", "_"), h.group("value")
                if key in ("call_id", "id"):
                    rec["call_id"] = val
                else:
                    rec["metadata"][key] = val
                continue
            m = _LINE.match(line)
            lab = _norm_label(m.group("label")) if m else None
            if m and lab in _SPEAKER:
                turns.append({"speaker": _SPEAKER[lab], "text": m.group("text").strip()})
            elif turns:  # a wrapped line continues the previous turn
                turns[-1]["text"] = f"{turns[-1]['text']} {line.strip()}".strip()
        if not turns:
            out.append("no 'Speaker: text' lines found (expected e.g. 'Agent: …', 'Customer: …')")
            continue
        rec["turns"] = turns
        out.append(rec)
    if not out:
        out.append("empty transcript")
    return out
