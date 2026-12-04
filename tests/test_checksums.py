"""Checksum validators: known vectors plus the error-detection properties we rely on."""

from __future__ import annotations

import random

from hypothesis import given
from hypothesis import strategies as st

from voiceguard import checksums as cs


def test_known_vectors():
    assert cs.verhoeff_valid("2363") and not cs.verhoeff_valid("2364")
    assert cs.verhoeff_check_digit("236") == "3"
    assert cs.luhn_valid("79927398713") and not cs.luhn_valid("79927398710")
    assert cs.card_valid("4111111111111111")
    assert cs.pan_valid("ABCPK1234F")
    assert not cs.pan_valid("ABCXK1234F")  # X is not a valid entity-type letter
    assert not cs.pan_valid("abcpk1234f")  # validators expect normalised upper case


def test_aadhaar_rules():
    assert not cs.aadhaar_valid("0" * 12)
    assert not cs.aadhaar_valid("12345678901")  # 11 digits


@given(st.integers(min_value=0, max_value=2**32))
def test_generated_identifiers_are_valid(seed):
    rng = random.Random(seed)
    assert cs.aadhaar_valid(cs.make_aadhaar(rng))
    assert cs.card_valid(cs.make_card(rng))
    assert cs.pan_valid(cs.make_pan(rng, "R"))
    assert not cs.aadhaar_valid(cs.make_aadhaar_lookalike(rng))


@given(st.integers(min_value=0, max_value=2**32), st.integers(0, 11), st.integers(1, 9))
def test_verhoeff_catches_every_single_digit_error(seed, pos, delta):
    """Verhoeff detects 100% of single-digit substitutions: a mistyped Aadhaar is never 'valid'."""
    a = cs.make_aadhaar(random.Random(seed))
    wrong = a[:pos] + str((int(a[pos]) + delta) % 10) + a[pos + 1 :]
    assert not cs.verhoeff_valid(wrong)


@given(st.integers(min_value=0, max_value=2**32), st.integers(0, 10))
def test_verhoeff_catches_adjacent_transpositions(seed, pos):
    a = cs.make_aadhaar(random.Random(seed))
    if a[pos] == a[pos + 1]:
        return
    swapped = a[:pos] + a[pos + 1] + a[pos] + a[pos + 2 :]
    assert not cs.verhoeff_valid(swapped)
