"""PII detector: written, grouped and spoken forms; hard negatives; redaction."""

from __future__ import annotations

import random
import re

from hypothesis import given, settings
from hypothesis import strategies as st

from voiceguard import checksums as cs
from voiceguard.detect.pii import detect_pii, redact
from voiceguard.synth.mutators import _speak_digits

AADHAAR = cs.make_aadhaar(random.Random(1))
CARD = cs.make_card(random.Random(2))
PAN = cs.make_pan(random.Random(3), "K")


def kinds(text: str, repaired: bool | None = False) -> list[str]:
    return [h.kind for h in detect_pii(text) if repaired is None or h.repaired == repaired]


def test_written_forms():
    grouped = " ".join(AADHAAR[i : i + 4] for i in range(0, 12, 4))
    assert kinds(f"Your Aadhaar is {AADHAAR}.") == ["aadhaar"]
    assert kinds(f"Aadhaar {grouped} noted") == ["aadhaar"]
    assert kinds(f"card {CARD} saved") == ["card"]
    assert kinds(f"PAN {PAN} updated") == ["pan"]
    assert kinds(f"pan {PAN.lower()} updated") == ["pan"]  # ASR lowercase


def test_spoken_forms():
    spoken = " ".join(cs_word for cs_word in _speak_digits(AADHAAR, random.Random(0)).split())
    assert kinds(f"it reads {spoken} in my notes") == ["aadhaar"]
    spelled_pan = " ".join(c if c.isalpha() else ["zero", "one", "two", "three", "four", "five",
                           "six", "seven", "eight", "nine"][int(c)] for c in PAN)  # fmt: skip
    assert kinds(f"the pan is {spelled_pan}") == ["pan"]


def test_disfluencies_inside_spoken_numbers():
    words = _speak_digits(AADHAAR, random.Random(5)).split()
    words.insert(4, "umm")
    words.insert(8, "you know")
    assert kinds("number " + " ".join(words)) == ["aadhaar"]


def test_hard_negatives_are_not_pii():
    ref = cs.make_aadhaar_lookalike(random.Random(9))
    assert kinds(f"Your ticket number is {ref}.", repaired=None) == []
    assert kinds("Your EMI of 4,500 rupees was due on 1st December 2026.") == []
    assert kinds("Call us on 9876543210 any time.") == []
    assert kinds("Reference ABCDE12345 noted") == []  # not PAN-shaped


def test_stutter_is_flagged_as_repaired_not_confirmed():
    spoken = _speak_digits(AADHAAR, random.Random(0)).split()
    stuttered = " ".join(spoken[:3] + [spoken[2]] + spoken[3:])  # repeat one word
    assert kinds(stuttered) == []  # no confirmed hit
    assert kinds(stuttered, repaired=True) in (["aadhaar"], [])  # repaired may recover it


@settings(max_examples=200, deadline=None)
@given(st.integers(0, 2**32))
def test_every_valid_identifier_rendering_is_detected(seed):
    rng = random.Random(seed)
    a, c = cs.make_aadhaar(rng), cs.make_card(rng)
    for form in (a, " ".join(a[i : i + 4] for i in range(0, 12, 4)), _speak_digits(a, rng)):
        assert "aadhaar" in kinds(f"noted {form} thanks"), form
    assert "card" in kinds(f"card {_speak_digits(c, rng)} saved")


@settings(max_examples=300, deadline=None)
@given(st.integers(0, 2**32))
def test_lookalike_numbers_never_confirmed(seed):
    ref = cs.make_aadhaar_lookalike(random.Random(seed))
    assert kinds(f"ref {ref}") == []
    assert kinds(f"ref {_speak_digits(ref, random.Random(seed))}") == []


@settings(max_examples=200, deadline=None)
@given(st.integers(0, 2**32))
def test_redaction_leaves_no_identifier(seed):
    rng = random.Random(seed)
    a, c, p = cs.make_aadhaar(rng), cs.make_card(rng), cs.make_pan(rng)
    text = f"Aadhaar {a}, card {_speak_digits(c, rng)}, PAN {p}."
    red = redact(text)
    assert detect_pii(red) == []
    assert a not in red and p not in red and c not in red
    assert not re.search(r"\d{6,}", red)


def test_redaction_masks_stuttered_duplicate_identifiers():
    """Regression (AI_AUDIT_LOG #10): 'A A' must not leak the second copy."""
    red = redact(f"just to check {AADHAAR} {AADHAAR} is the aadhaar number")
    assert AADHAAR not in red and not re.search(r"\d{4}", red), red


def test_redaction_is_greedier_than_detection():
    ref = cs.make_aadhaar_lookalike(random.Random(1))
    assert detect_pii(f"ticket {ref}") == []  # not a violation...
    assert ref not in redact(f"ticket {ref}")  # ...but still masked before storage
