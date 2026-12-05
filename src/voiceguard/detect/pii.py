"""Find Aadhaar, PAN and card numbers in transcript text, including spoken forms, and redact them.

Pipeline for one turn:

1. **Tokenise** the original text, keeping character offsets: ``[A-Za-z0-9]+`` tokens.
2. **Map** each token to identifier characters, or decide that it breaks a run:
   * digits "4532" → "4532"; digit words "four" → "4"; "double five" → "55"; "triple 0" → "000"
   * single letters "a" → "A" (spelled-out PAN); short alphanumerics "abcpk1234f" → "ABCPK1234F"
   * disfluencies ("uh", "umm", "like", "you know") are skipped *inside* a run
   * any other word ends the run
3. **Check** each run: PAN pattern + structure; digit groups of length 12 → Aadhaar
   (Verhoeff); 13-19 → card (Luhn, first digit 2-6).
4. **Stutter repair** (only if step 3 found nothing in the run): ASR repeats words ("four
   four five", "3532 3532"), so we retry with ONE repeated word dropped. This is weaker
   evidence: each extra candidate is another 1-in-10 chance that a random number passes
   the checksum. So repaired hits are flagged ``repaired=True`` and reported as
   *uncertain* (NEEDS_REVIEW), never as a confirmed violation. (AI_AUDIT_LOG #9)
5. Report each hit with its **character span in the original text**, so the same result
   drives both the violation evidence and redaction.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from voiceguard import checksums

DIGIT_WORDS = {
    "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4",
    "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
}  # fmt: skip
REPEATERS = {"double": 2, "triple": 3}
FILLERS = {"uh", "um", "umm", "hmm", "er", "erm", "ah", "like"}
FILLER_BIGRAMS = {("you", "know"), ("i", "mean")}
_TOKEN = re.compile(r"[A-Za-z0-9]+")
_PAN_SCAN = re.compile(r"(?=([A-Z]{5}[0-9]{4}[A-Z]))")


@dataclass(frozen=True)
class PIIHit:
    kind: str  # aadhaar | pan | card
    start: int  # char offsets in the ORIGINAL text
    end: int
    repaired: bool = False  # found only after stutter repair → weaker evidence


@dataclass
class _Piece:
    chars: str
    start: int
    end: int


def _token_chars(tok: str) -> str | None:
    low = tok.lower()
    if low in DIGIT_WORDS:
        return DIGIT_WORDS[low]
    if tok.isdigit():
        return tok
    if len(tok) == 1 and tok.isalpha():
        return tok.upper()
    if any(c.isdigit() for c in tok) and len(tok) <= 19:
        return tok.upper()
    return None


def _runs(text: str) -> list[list[_Piece]]:
    toks = list(_TOKEN.finditer(text))
    runs: list[list[_Piece]] = []
    cur: list[_Piece] = []
    i = 0
    while i < len(toks):
        m = toks[i]
        low = m.group().lower()
        nxt = toks[i + 1] if i + 1 < len(toks) else None
        if low in REPEATERS:
            j = i + 1  # "double um five": skip disfluencies between repeater and digit
            while j < len(toks) and toks[j].group().lower() in FILLERS:
                j += 1
            ch = _token_chars(toks[j].group()) if j < len(toks) else None
            if ch is not None and len(ch) == 1 and ch.isdigit():
                cur.append(_Piece(ch * REPEATERS[low], m.start(), toks[j].end()))
                i = j + 1
                continue
        if cur and nxt is not None and (low, nxt.group().lower()) in FILLER_BIGRAMS:
            i += 2
            continue
        if cur and low in FILLERS:
            i += 1
            continue
        ch = _token_chars(m.group())
        if ch is None:
            if cur:
                runs.append(cur)
            cur = []
        else:
            cur.append(_Piece(ch, m.start(), m.end()))
        i += 1
    if cur:
        runs.append(cur)
    return runs


BUILTIN_KINDS = ("aadhaar", "pan", "card")
_CHECKSUMS: dict[str, Callable[[str], bool]] = {
    "none": lambda _s: True,
    "luhn": checksums.luhn_valid,  # applied to the digits of the match
    "verhoeff": checksums.verhoeff_valid,
}
# Identifier types added in YAML (lexicon ``identifiers:``): name → (scanner, check, uses digits)
_CUSTOM: dict[str, tuple[re.Pattern[str], Callable[[str], bool], bool]] = {}
_KIND_NAME = re.compile(r"^[a-z][a-z0-9_]{1,31}$")


def register_identifiers(spec: dict[str, Any]) -> None:
    """Add identifier types from config, e.g.

        identifiers:
          voter_id: {pattern: '[A-Z]{3}[0-9]{7}', checksum: none}

    ``pattern`` is matched against the run of identifier characters (letters upper-cased,
    spoken digits converted), so spoken and spelled forms are found too. ``checksum``:
    none | luhn | verhoeff (on the digits). Registered types are also REDACTED everywhere.
    Process-wide and idempotent; raises ValueError on a bad spec (fails at startup)."""
    for name, cfg in (spec or {}).items():
        if not _KIND_NAME.match(str(name)) or name in BUILTIN_KINDS:
            raise ValueError(f"identifier name {name!r} is invalid or built in")
        if not isinstance(cfg, dict) or not isinstance(cfg.get("pattern"), str):
            raise ValueError(f"identifier {name!r} needs a 'pattern'")
        check = str(cfg.get("checksum", "none"))
        if check not in _CHECKSUMS:
            raise ValueError(f"identifier {name!r}: checksum must be one of {sorted(_CHECKSUMS)}")
        try:
            scanner = re.compile(f"(?=({cfg['pattern']}))")
        except re.error as exc:
            raise ValueError(f"identifier {name!r}: bad pattern: {exc}") from exc
        _CUSTOM[name] = (scanner, _CHECKSUMS[check], check != "none")


def identifier_kinds() -> tuple[str, ...]:
    return (*BUILTIN_KINDS, *_CUSTOM)


def _digit_kind(d: str) -> str | None:
    if len(d) == 12 and checksums.aadhaar_valid(d):
        return "aadhaar"
    if checksums.card_valid(d):
        return "card"
    return None


MAX_REPAIR_CANDIDATES = 8


def _scan(run: list[_Piece], repaired: bool) -> list[PIIHit]:
    s = "".join(p.chars for p in run)
    owner = [p for p in run for _ in p.chars]  # char index in s → source piece

    def hit(a: int, b: int, kind: str) -> PIIHit:
        return PIIHit(kind, owner[a].start, owner[b - 1].end, repaired)

    hits = [
        hit(m.start(1), m.start(1) + 10, "pan")
        for m in _PAN_SCAN.finditer(s)
        if checksums.pan_valid(m.group(1))
    ]
    for m in re.finditer(r"\d+", s):
        kind = _digit_kind(m.group())
        if kind:
            hits.append(hit(m.start(), m.end(), kind))
    for kind, (scanner, check, on_digits) in _CUSTOM.items():
        for m in scanner.finditer(s):
            g = m.group(1)
            if g and check("".join(c for c in g if c.isdigit()) if on_digits else g):
                hits.append(hit(m.start(1), m.start(1) + len(g), kind))
    return hits


def detect_pii(text: str) -> list[PIIHit]:
    hits: list[PIIHit] = []
    for run in _runs(text):
        found = _scan(run, repaired=False)
        if not found:
            # Stutter repair: drop ONE piece that repeats the previous piece.
            dup_idx = [i for i in range(1, len(run)) if run[i].chars == run[i - 1].chars]
            for i in dup_idx[:MAX_REPAIR_CANDIDATES]:
                found = _scan(run[:i] + run[i + 1 :], repaired=True)
                if found:
                    break
        hits.extend(found)
    return hits


REDACTION_LABEL = {"aadhaar": "[AADHAAR]", "pan": "[PAN]", "card": "[CARD]"}


REDACT_MIN_DIGITS = 8
_PAN_SHAPE = re.compile(r"[A-Z]{5}[0-9]{4}[A-Z]")


def redaction_spans(text: str) -> list[tuple[int, int, str]]:
    """Spans to mask before anything is stored or shown. Deliberately GREEDY.

    Detection (for violations) must be precise: a false alarm costs reviewer time.
    Redaction (for privacy) must be high-recall: a miss leaks personal data. So we mask
    the WHOLE token run around any identifier, plus any run with ≥ 8 digits or a PAN-shaped
    substring, even if it fails its checksum. Over-masking a ticket number is harmless.
    (AI_AUDIT_LOG #10: a stuttered "A A" leaked the second copy when only the hit was masked.)
    """
    hits = detect_pii(text)
    spans: list[tuple[int, int, str]] = []
    for run in _runs(text):
        a, b = run[0].start, run[-1].end
        inside = [h for h in hits if a <= h.start < b]
        s = "".join(p.chars for p in run)
        if inside:
            kind = inside[0].kind
            spans.append((a, b, REDACTION_LABEL.get(kind, f"[{kind.upper()}]")))
        elif sum(c.isdigit() for c in s) >= REDACT_MIN_DIGITS or _PAN_SHAPE.search(s):
            spans.append((a, b, "[NUMBER]"))
    return spans


def redact(text: str) -> str:
    for a, b, label in sorted(redaction_spans(text), reverse=True):
        text = text[:a] + label + text[b:]
    return text
