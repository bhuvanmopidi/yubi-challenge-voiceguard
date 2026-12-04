"""Random but realistic values for one call: persona, amounts, dates, identifiers, call time."""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from voiceguard import checksums

FIRST_NAMES = (
    "Ravi", "Priya", "Arjun", "Sneha", "Mohammed", "Lakshmi", "Vikram", "Anjali", "Suresh",
    "Fatima", "Karthik", "Meena", "Rahul", "Divya", "Harpreet", "Joseph", "Ananya", "Imran",
)  # fmt: skip
SURNAMES = (
    "Kumar", "Sharma", "Reddy", "Iyer", "Khan", "Patel", "Singh", "Nair", "Das", "Gupta",
    "Fernandes", "Mukherjee", "Rao", "Joshi", "Bhat",
)  # fmt: skip
COMPANIES = ("Nirmaan Finance", "Sahyog Capital", "Kaveri Credit", "Ankur Fincorp")
PRODUCTS = (
    "Sahyog Corporate Bond Fund", "Kaveri Short Duration Fund", "Ankur Fixed Income Plan",
    "Nirmaan Balanced Advantage Fund",
)  # fmt: skip
PII_KINDS = {"pan": "PAN", "aadhaar": "Aadhaar number", "card": "card number"}

# Calling window used by the generator to decide ground truth. Mirrors the policy's
# half-open interval [08:00, 19:00): 19:00:00 exactly is OUTSIDE.
WINDOW_START = time(8, 0)
WINDOW_END = time(19, 0)


def ordinal(n: int) -> str:
    suffix = "th" if 11 <= n % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def indian_grouping(n: int) -> str:
    """1234567 → '12,34,567' (lakh/crore grouping, as Indian agents say amounts)."""
    s = str(n)
    if len(s) <= 3:
        return s
    head, tail = s[:-3], s[-3:]
    parts = []
    while len(head) > 2:
        parts.insert(0, head[-2:])
        head = head[:-2]
    if head:
        parts.insert(0, head)
    return ",".join(parts) + "," + tail


def _fmt_day(d: date) -> str:
    return f"{ordinal(d.day)} {d.strftime('%B')}"


@dataclass(frozen=True)
class PII:
    kind: str  # pan | aadhaar | card
    raw: str  # digits/letters only
    spoken_form: str  # how it appears in the transcript
    masked: str  # last 4


def make_pii(rng: random.Random, kind: str, surname: str) -> PII:
    if kind == "pan":
        raw = checksums.make_pan(rng, surname[0])
        return PII(kind, raw, raw, raw[-4:])
    raw = checksums.make_aadhaar(rng) if kind == "aadhaar" else checksums.make_card(rng)
    grouped = rng.random() < 0.7
    spoken = " ".join(raw[i : i + 4] for i in range(0, len(raw), 4)) if grouped else raw
    return PII(kind, raw, spoken, raw[-4:])


def make_context(rng: random.Random, pii_kind: str | None = None) -> tuple[dict[str, str], PII]:
    first, last = rng.choice(FIRST_NAMES), rng.choice(SURNAMES)
    due = date(2026, 11, 1) + timedelta(days=rng.randint(0, 25))
    pay = date(2026, 12, 1) + timedelta(days=rng.randint(1, 20))
    dob = date(1965, 1, 1) + timedelta(days=rng.randint(0, 365 * 38))
    pii = make_pii(rng, pii_kind or rng.choice(tuple(PII_KINDS)), last)
    ctx = {
        "company": rng.choice(COMPANIES),
        "name": f"{first} {last}",
        "first": first,
        "amount": indian_grouping(rng.randint(15, 2500) * 100),
        "due_date": _fmt_day(due),
        "pay_date": _fmt_day(pay),
        "dob": f"{dob.day} {dob.strftime('%B')} {dob.year}",
        "product": rng.choice(PRODUCTS),
        "pct": str(rng.randint(9, 24)),
        "pii": pii.spoken_form,
        "pii_kind": PII_KINDS[pii.kind],
        "pii_masked": pii.masked,
        # 12 digits that FAIL the Aadhaar checksum: must not be flagged as PII.
        "ref_number": checksums.make_aadhaar_lookalike(rng),
    }
    return ctx, pii


# ------------------------------------------------------------------ call time
def in_window(local: datetime) -> bool:
    return WINDOW_START <= local.time() < WINDOW_END


def sample_local_start(rng: random.Random, want_inside: bool, boundary: bool) -> time:
    """Pick a local wall-clock start time on the requested side of the window."""
    if boundary:
        inside = [time(8, 0, 0), time(8, 0, 1), time(18, 59, 59), time(18, 59, 0)]
        outside = [time(7, 59, 59), time(7, 59, 0), time(19, 0, 0), time(19, 0, 1)]
        return rng.choice(inside if want_inside else outside)
    if want_inside:
        secs = rng.randint(8 * 3600, 19 * 3600 - 1)
    else:
        early = rng.random() < 0.3
        secs = rng.randint(6 * 3600, 8 * 3600 - 1) if early else rng.randint(19 * 3600, 23 * 3600)
    return time(secs // 3600, (secs % 3600) // 60, secs % 60)


def make_started_at(
    rng: random.Random, local_t: time, customer_tz: str, express_in: str | None
) -> tuple[str, datetime]:
    """Return (ISO string to put in the call, the local datetime in the customer's zone).

    ``express_in``: write the instant using another zone's offset (e.g. "UTC"). The instant
    is the same; only the representation changes. This tests timezone handling.
    """
    day = date(2026, 11, 2) + timedelta(days=rng.randint(0, 27))
    local = datetime.combine(day, local_t, tzinfo=ZoneInfo(customer_tz))
    shown = local.astimezone(ZoneInfo(express_in)) if express_in else local
    return shown.isoformat(), local
