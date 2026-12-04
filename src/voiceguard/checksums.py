"""Checksum and format validators for Indian identifiers and payment cards.

They let detectors tell a *real-looking* identifier from a random digit string. A 12-digit
loan reference number is not an Aadhaar number unless its Verhoeff check digit is valid,
which cuts false positives by about 10×. The generator uses the same functions to create
valid identifiers and deliberate checksum-failing look-alikes (hard negatives).

All validators expect digits/letters only; normalisation (spaces, spoken digits) happens upstream.
"""

from __future__ import annotations

import random
import re

# ---------------------------------------------------------------- Verhoeff (Aadhaar)
# Dihedral group D5 multiplication table, permutation table and inverse table.
_D = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9),
    (1, 2, 3, 4, 0, 6, 7, 8, 9, 5),
    (2, 3, 4, 0, 1, 7, 8, 9, 5, 6),
    (3, 4, 0, 1, 2, 8, 9, 5, 6, 7),
    (4, 0, 1, 2, 3, 9, 5, 6, 7, 8),
    (5, 9, 8, 7, 6, 0, 4, 3, 2, 1),
    (6, 5, 9, 8, 7, 1, 0, 4, 3, 2),
    (7, 6, 5, 9, 8, 2, 1, 0, 4, 3),
    (8, 7, 6, 5, 9, 3, 2, 1, 0, 4),
    (9, 8, 7, 6, 5, 4, 3, 2, 1, 0),
)
_P = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9),
    (1, 5, 7, 6, 2, 8, 3, 0, 9, 4),
    (5, 8, 0, 3, 7, 9, 6, 1, 4, 2),
    (8, 9, 1, 6, 0, 4, 3, 5, 2, 7),
    (9, 4, 5, 3, 1, 2, 6, 8, 7, 0),
    (4, 2, 8, 6, 5, 7, 3, 9, 0, 1),
    (2, 7, 9, 3, 8, 0, 6, 4, 1, 5),
    (7, 0, 4, 6, 9, 1, 3, 2, 5, 8),
)
_INV = (0, 4, 3, 2, 1, 5, 6, 7, 8, 9)


def verhoeff_valid(digits: str) -> bool:
    if not digits.isdigit():
        return False
    c = 0
    for i, ch in enumerate(reversed(digits)):
        c = _D[c][_P[i % 8][int(ch)]]
    return c == 0


def verhoeff_check_digit(payload: str) -> str:
    c = 0
    for i, ch in enumerate(reversed(payload)):
        c = _D[c][_P[(i + 1) % 8][int(ch)]]
    return str(_INV[c])


def aadhaar_valid(digits: str) -> bool:
    """12 digits, first digit 2-9 (UIDAI never issues 0/1), valid Verhoeff checksum."""
    return len(digits) == 12 and digits[0] in "23456789" and verhoeff_valid(digits)


# ------------------------------------------------------------------- Luhn (cards)
def luhn_valid(digits: str) -> bool:
    if not digits.isdigit() or len(digits) < 2:
        return False
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def luhn_check_digit(payload: str) -> str:
    for d in "0123456789":
        if luhn_valid(payload + d):
            return d
    raise AssertionError("unreachable")  # pragma: no cover


# Issuer prefix (IIN) ranges and the lengths each network issues. Luhn alone passes 1 in 10
# random numbers; requiring a real network prefix + matching length cuts that sharply.
_CARD_NETWORKS: tuple[tuple[tuple[int, int], int, frozenset[int]], ...] = (
    ((4, 4), 1, frozenset({16, 19})),  # Visa (13-digit cards are no longer issued)
    ((51, 55), 2, frozenset({16})),  # Mastercard
    ((2221, 2720), 4, frozenset({16})),  # Mastercard 2-series
    ((34, 34), 2, frozenset({15})),  # Amex
    ((37, 37), 2, frozenset({15})),  # Amex
    ((60, 60), 2, frozenset({16})),  # RuPay / Discover 6011
    ((65, 65), 2, frozenset({16})),  # RuPay / Discover
    ((81, 82), 2, frozenset({16})),  # RuPay
    ((508, 508), 3, frozenset({16})),  # RuPay
    ((36, 36), 2, frozenset({14})),  # Diners
    ((38, 38), 2, frozenset({14})),  # Diners
)


def card_network_ok(digits: str) -> bool:
    for (lo, hi), plen, lengths in _CARD_NETWORKS:
        if len(digits) in lengths and lo <= int(digits[:plen]) <= hi:
            return True
    return False


def card_valid(digits: str) -> bool:
    return digits.isdigit() and card_network_ok(digits) and luhn_valid(digits)


# ------------------------------------------------------------------------ PAN
# AAAPL1234C: 3 letters, entity type (P=person, C=company...), surname initial, 4 digits, check.
PAN_RE = re.compile(r"^[A-Z]{3}[ABCFGHJLPT][A-Z][0-9]{4}[A-Z]$")


def pan_valid(text: str) -> bool:
    return bool(PAN_RE.match(text))


# --------------------------------------------------------------- generators
def make_aadhaar(rng: random.Random) -> str:
    payload = str(rng.randint(2, 9)) + "".join(str(rng.randint(0, 9)) for _ in range(10))
    return payload + verhoeff_check_digit(payload)


def make_aadhaar_lookalike(rng: random.Random) -> str:
    """12 digits that are NOT a valid Aadhaar (wrong checksum). Used as hard negatives."""
    while True:
        s = str(rng.randint(2, 9)) + "".join(str(rng.randint(0, 9)) for _ in range(11))
        if not aadhaar_valid(s):
            return s


def make_card(rng: random.Random) -> str:
    prefix = rng.choice(("4", f"5{rng.randint(1, 5)}", "60", "65"))  # Visa / MC / RuPay
    payload = prefix + "".join(str(rng.randint(0, 9)) for _ in range(15 - len(prefix)))
    return payload + luhn_check_digit(payload)


def make_pan(rng: random.Random, surname_initial: str = "K") -> str:
    letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    head = "".join(rng.choice(letters) for _ in range(3))
    digits = "".join(str(rng.randint(0, 9)) for _ in range(4))
    return f"{head}P{surname_initial.upper()[:1]}{digits}{rng.choice(letters)}"
