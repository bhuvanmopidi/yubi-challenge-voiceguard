"""Read call records from disk and validate them, without ever crashing.

Contract: every non-empty input record turns into exactly one ``IngestResult``, either
a valid ``Call`` or an ``IngestError`` with readable reasons. Malformed JSON, wrong
types, bad timezones and unreadable files all become errors (later UNVERIFIED
verdicts), never exceptions that stop the run.

Supported formats:
* ``.jsonl``: one call object per line (blank lines skipped)
* ``.json``:  either a single call object or a list of call objects
* ``.txt``:   plain-text transcript(s), ``Agent: …`` / ``Customer: …`` lines (see adapt.py)
* a directory: every supported file in it, in sorted order

Field-name aliases, speaker labels and per-rule degradation of bad metadata: see adapt.py.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from voiceguard.adapt import adapt_record, parse_plain_text
from voiceguard.schemas import Call

MAX_RECORD_BYTES = 5 * 1024 * 1024  # guard against pathological single records


@dataclass(frozen=True)
class IngestError:
    source_line: int | None
    reasons: list[str]
    call_id: str | None = None
    input_sha256: str = ""


@dataclass(frozen=True)
class IngestOk:
    call: Call
    input_sha256: str
    source_line: int | None = None


IngestResult = IngestOk | IngestError


@dataclass
class IngestStats:
    ok: int = 0
    rejected: int = 0
    reasons: dict[str, int] = field(default_factory=dict)


def canonical_sha256(obj: Any) -> str:
    """Stable content hash: same logical record → same hash, regardless of key order/whitespace."""
    blob = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _best_effort_call_id(obj: Any) -> str | None:
    if isinstance(obj, dict):
        cid = obj.get("call_id")
        if isinstance(cid, str) and 0 < len(cid) <= 128:
            return cid
    return None


def _format_validation_error(exc: ValidationError) -> list[str]:
    out = []
    for err in exc.errors(include_url=False):
        loc = ".".join(str(p) for p in err["loc"]) or "<root>"
        out.append(f"{loc}: {err['msg']}")
    return out


def validate_record(obj: Any, source_line: int | None = None) -> IngestResult:
    """Validate one already-parsed JSON value. Never raises (fail-closed safety net)."""
    try:
        return _validate_record(obj, source_line)
    except Exception as exc:  # noqa: BLE001 - deliberate: one bad record must not kill the run
        return IngestError(
            source_line,
            [f"internal error while validating record: {type(exc).__name__}"],
            _best_effort_call_id(obj),
        )


def _validate_record(obj: Any, source_line: int | None) -> IngestResult:
    try:
        digest = canonical_sha256(obj)
    except (TypeError, ValueError, RecursionError) as exc:
        return IngestError(source_line, [f"record cannot be hashed: {type(exc).__name__}"])
    if not isinstance(obj, dict):
        return IngestError(
            source_line, [f"<root>: expected a JSON object, got {type(obj).__name__}"], None, digest
        )
    try:
        call = Call.model_validate(adapt_record(obj))
    except ValidationError as exc:
        return IngestError(
            source_line, _format_validation_error(exc), _best_effort_call_id(obj), digest
        )
    return IngestOk(call, digest, source_line)


def parse_line(raw: bytes, lineno: int | None) -> IngestResult | None:
    """One JSONL line → result (None for a blank line). Never raises. Shared by file and
    streaming modes, so both have exactly the same never-crash behaviour."""
    if not raw.strip():
        return None
    if len(raw) > MAX_RECORD_BYTES:
        return IngestError(lineno, [f"record exceeds {MAX_RECORD_BYTES} bytes"])
    try:
        # Strip the line terminator so JSON error columns point at the real position, and a
        # UTF-8 byte-order mark (Notepad, PowerShell 5.1 pipes), which is not content.
        obj = json.loads(raw.decode("utf-8").lstrip("﻿").rstrip("\r\n"))
    except UnicodeDecodeError:
        return IngestError(lineno, ["line is not valid UTF-8"])
    except json.JSONDecodeError as exc:
        return IngestError(lineno, [f"invalid JSON: {exc.msg} (col {exc.colno})"])
    except (ValueError, RecursionError) as exc:
        # Valid JSON syntax that Python refuses to load: integers over 4300
        # digits (ValueError) or very deep nesting (RecursionError).
        return IngestError(lineno, [f"unparseable JSON value: {type(exc).__name__}"])
    return validate_record(obj, lineno)


def _iter_jsonl(path: Path) -> Iterator[IngestResult]:
    with path.open("rb") as fh:
        for lineno, raw in enumerate(fh, start=1):
            res = parse_line(raw, lineno)
            if res is not None:
                yield res


def _iter_json(path: Path) -> Iterator[IngestResult]:
    try:
        obj = json.loads(path.read_text(encoding="utf-8-sig"))  # tolerate a byte-order mark
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:  # JSONDecodeError ⊂ ValueError
        yield IngestError(None, [f"invalid JSON file: {type(exc).__name__}: {exc}"[:500]])
        return
    records = obj if isinstance(obj, list) else [obj]
    for i, rec in enumerate(records, start=1):
        # For .json files "source_line" is the 1-based index within the list.
        yield validate_record(rec, i)


def _iter_txt(path: Path) -> Iterator[IngestResult]:
    try:
        text = path.read_bytes().decode("utf-8-sig")
    except UnicodeDecodeError:
        yield IngestError(None, ["text file is not valid UTF-8"])
        return
    for i, item in enumerate(parse_plain_text(text, path.stem), start=1):
        if isinstance(item, str):
            yield IngestError(i, [item])
        else:
            yield validate_record(item, i)


SUPPORTED_SUFFIXES = (".jsonl", ".json", ".txt")


def iter_calls(path: str | Path) -> Iterator[IngestResult]:
    """Yield one result per record in ``path``. Never raises for bad content."""
    p = Path(path)
    if p.is_dir():
        files = sorted(f for f in p.iterdir() if f.suffix.lower() in SUPPORTED_SUFFIXES)
        if not files:
            yield IngestError(None, [f"no .jsonl/.json/.txt files in directory: {p}"])
        for f in files:
            yield from iter_calls(f)
        return
    if not p.is_file():
        yield IngestError(None, [f"input file not found: {p}"])
        return
    suffix = p.suffix.lower()
    reader = {".json": _iter_json, ".txt": _iter_txt}.get(suffix, _iter_jsonl)
    try:
        yield from reader(p)
    except OSError as exc:  # permissions, file vanished mid-read, etc.
        yield IngestError(None, [f"could not read input file: {exc}"])
