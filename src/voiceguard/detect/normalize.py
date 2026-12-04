"""Text normalisation for detection. Detectors never see raw text directly.

What it fixes, and why (each one is a real voice-transcript artefact):
* Unicode tricks: NFKC folds full-width and compatibility characters; zero-width characters
  are removed.
* Case and punctuation: ASR output is inconsistent, so we lowercase and replace punctuation
  with spaces (apostrophes are kept, for "don't").
* Split words: ASR sometimes splits a long word ("guaran teed"). We re-join adjacent tokens
  when the joined form is a word in our lexicon vocabulary. Re-joining only into known
  vocabulary words keeps false merges near zero.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable

_ZERO_WIDTH = dict.fromkeys(map(ord, "​‌‍⁠﻿­"))
_NON_WORD = re.compile(r"[^\w\s']+")
_SPACES = re.compile(r"\s+")


def basic_normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).translate(_ZERO_WIDTH).lower()
    text = text.replace("’", "'")
    return _SPACES.sub(" ", _NON_WORD.sub(" ", text)).strip()


def vocabulary_from_patterns(patterns: Iterable[str], min_len: int = 6) -> frozenset[str]:
    """Plain alphabetic words (≥ min_len letters) that appear literally in regex sources."""
    words: set[str] = set()
    for p in patterns:
        words.update(w for w in re.findall(r"[a-z]+", p) if len(w) >= min_len)
    return frozenset(words)


def repair_splits(text: str, vocab: frozenset[str]) -> str:
    """Join adjacent tokens (2 or 3) whose concatenation is a known vocabulary word."""
    if not vocab:
        return text
    toks = text.split(" ")
    out: list[str] = []
    i = 0
    while i < len(toks):
        merged = False
        for span in (3, 2):
            if i + span <= len(toks):
                joined = "".join(toks[i : i + span])
                if joined in vocab and all(toks[i : i + span]):
                    out.append(joined)
                    i += span
                    merged = True
                    break
        if not merged:
            out.append(toks[i])
            i += 1
    return " ".join(out)


def normalize(text: str, vocab: frozenset[str] = frozenset()) -> str:
    return repair_splits(basic_normalize(text), vocab)
