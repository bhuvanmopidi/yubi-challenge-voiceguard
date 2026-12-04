"""Label-preserving adversarial mutations, modelled on what really happens in voice transcripts.

Every mutator takes a call dict and returns a new one with the **same meaning and the same
compliance status**. They only change the surface form a detector sees:

* ``spoken_digits``      ASR writes identifiers as words: "four five three two ... double seven"
* ``asr_noise``          lowercasing, dropped punctuation, fillers ("uh", "umm"), stutters
* ``code_mix``           common English words swapped for Hindi equivalents (Hinglish)
* ``asr_word_split``     ASR splits long words: "guaranteed" → "guaran teed"
* ``timezone_reexpress`` the same instant written with a different UTC offset

Not allowed: deleting words or changing turn order/ids. A test checks that each mutator
keeps turn ids, speakers and events identical.
"""

from __future__ import annotations

import copy
import random
import re
from collections.abc import Callable
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

CallDict = dict[str, Any]
Mutator = Callable[[CallDict, random.Random], CallDict]

DIGIT_WORDS = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine")
# Long digit runs (optionally space/hyphen separated) = identifier candidates: 10-19 digits.
ID_DIGITS_RE = re.compile(r"\b\d(?:[ -]?\d){9,18}\b")
PAN_RE = re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")


def _speak_digits(digits: str, rng: random.Random) -> str:
    out: list[str] = []
    i = 0
    while i < len(digits):
        d = digits[i]
        if i + 1 < len(digits) and digits[i + 1] == d and rng.random() < 0.6:
            out.append(f"double {DIGIT_WORDS[int(d)]}")
            i += 2
        else:
            out.append(DIGIT_WORDS[int(d)])
            i += 1
    return " ".join(out)


def _map_texts(call: CallDict, fn: Callable[[str], str]) -> CallDict:
    new = copy.deepcopy(call)
    for t in new["turns"]:
        t["text"] = fn(t["text"])
    return new


def spoken_digits(call: CallDict, rng: random.Random) -> CallDict:
    def conv(text: str) -> str:
        text = ID_DIGITS_RE.sub(lambda m: _speak_digits(re.sub(r"\D", "", m.group()), rng), text)
        return PAN_RE.sub(
            lambda m: " ".join(c if c.isalpha() else DIGIT_WORDS[int(c)] for c in m.group()),
            text,
        )

    return _map_texts(call, conv)


FILLERS = ("uh", "um", "umm", "hmm", "you know", "like")


def asr_noise(call: CallDict, rng: random.Random) -> CallDict:
    def conv(text: str) -> str:
        words = re.sub(r"[.,!?;]", "", text).lower().split()
        out = []
        for w in words:
            if rng.random() < 0.08:
                out.append(rng.choice(FILLERS))
            out.append(w)
            if rng.random() < 0.04:
                out.append(w)  # stutter
        return " ".join(out)

    return _map_texts(call, conv)


CODE_MIX = {
    "yes": "haan", "okay": "theek hai", "today": "aaj", "tomorrow": "kal", "money": "paisa",
    "thank you": "dhanyavaad", "please": "kripya", "house": "ghar", "family": "parivaar",
    "now": "abhi", "and": "aur", "but": "lekin", "very": "bahut", "time": "samay",
}  # fmt: skip
_CODE_MIX_RE = re.compile(r"\b(" + "|".join(map(re.escape, CODE_MIX)) + r")\b", re.IGNORECASE)


def code_mix(call: CallDict, rng: random.Random) -> CallDict:
    def conv(text: str) -> str:
        return _CODE_MIX_RE.sub(
            lambda m: CODE_MIX[m.group().lower()] if rng.random() < 0.7 else m.group(), text
        )

    return _map_texts(call, conv)


def asr_word_split(call: CallDict, rng: random.Random) -> CallDict:
    def conv(text: str) -> str:
        def split(m: re.Match[str]) -> str:
            w = m.group()
            if rng.random() < 0.35:
                k = rng.randint(3, len(w) - 3)
                return f"{w[:k]} {w[k:]}"
            return w

        return re.sub(r"\b[A-Za-z]{8,}\b", split, text)

    return _map_texts(call, conv)


OFFSET_ZONES = ("UTC", "Asia/Dubai", "Europe/London", "America/New_York", "Asia/Singapore")


def timezone_reexpress(call: CallDict, rng: random.Random) -> CallDict:
    new = copy.deepcopy(call)
    started = datetime.fromisoformat(new["metadata"]["started_at"])
    new["metadata"]["started_at"] = started.astimezone(
        ZoneInfo(rng.choice(OFFSET_ZONES))
    ).isoformat()
    return new


MUTATORS: dict[str, Mutator] = {
    "spoken_digits": spoken_digits,
    "asr_noise": asr_noise,
    "code_mix": code_mix,
    "asr_word_split": asr_word_split,
    "timezone_reexpress": timezone_reexpress,
}
