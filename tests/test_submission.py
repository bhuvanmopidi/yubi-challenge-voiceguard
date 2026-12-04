"""SUBMISSION.md conforms to the brief's template and its strict 800-word limit."""

from __future__ import annotations

import re
from pathlib import Path

TEXT = (Path(__file__).resolve().parents[1] / "SUBMISSION.md").read_text(encoding="utf-8")


def test_word_count_is_at_most_800():
    assert len(TEXT.split()) <= 800, len(TEXT.split())


def test_all_eight_template_sections_in_order():
    found = [int(n) for n in re.findall(r"^## (\d)\. ", TEXT, re.M)]
    assert found == [1, 2, 3, 4, 5, 6, 7, 8]


def test_header_fields_present():
    for field in ("Submission Header:", "Candidate Name:", "Institution & Roll Identifier:",
                  "GitHub Repository Link:", "Target Commit Hash:"):  # fmt: skip
        assert f"**{field}**" in TEXT, field
    sha = re.search(r"\*\*Target Commit Hash:\*\* (\S+)", TEXT).group(1)
    assert sha == "FREEZE_SHA_PLACEHOLDER" or re.fullmatch(r"[0-9a-f]{7,40}", sha)
