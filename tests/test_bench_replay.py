"""P6: benchmark statistics and the live replay page."""

from __future__ import annotations

import html
import json
from pathlib import Path

import numpy as np

from voiceguard.bench import _boot_ci, reliability
from voiceguard.replay import DEFAULT_CALLS, build


def test_template_ci_does_not_degenerate_when_every_template_succeeds():
    """4/4 templates perfect must NOT yield [1, 1]: 4 phrasings are little evidence (#22)."""
    lo, hi = _boot_ci({f"t{i}": [5, 5] for i in range(4)}, np.random.default_rng(0))
    assert hi == 1.0 and lo < 0.6


def test_template_ci_is_wider_than_call_level_when_calls_cluster():
    rng = np.random.default_rng(1)
    clustered = {"a": [20, 20], "b": [0, 20]}  # 50% recall, but only 2 templates
    lo, hi = _boot_ci(clustered, rng)
    assert lo <= 0.1 and hi >= 0.9  # honest: we can't tell 0.1 from 0.9 with 2 templates


def test_reliability_and_ece():
    rng = np.random.default_rng(2)
    p = rng.uniform(0, 1, 20000)
    y = rng.uniform(0, 1, 20000) < p  # perfectly calibrated
    assert reliability(p, y)["ece"] < 0.02
    assert reliability(np.full(1000, 0.9), np.zeros(1000, bool))["ece"] > 0.85  # overconfident


def _replay_data(tmp_path: Path) -> list[dict]:
    s = build(tmp_path / "r.html", DEFAULT_CALLS).read_text(encoding="utf-8")
    assert "http://" not in s and "https://" not in s  # fully offline, no framework/CDN
    return json.loads(html.unescape(s.split('application/json">')[1].split("</script>")[0]))


def test_replay_marks_stop_point_and_respects_real_time_knowledge(tmp_path):
    d = {c["call_id"]: c for c in _replay_data(tmp_path)}
    # PII read-back at turn 2 is the first critical finding → stop there
    assert d["sample-003"]["stop_at"] == 2
    first = {f["rule"]: s["turn"] for c in d.values() if c["call_id"] == "sample-002"
             for s in c["steps"] for f in s["new"]}  # fmt: skip
    # AI disclosure can't be judged before 2 agent turns exist (turn 2 is the 2nd agent turn)
    assert first["AI_DISCLOSURE"] == 2
    # "call ended before the obligation" only at the real end of the call
    assert first["OPT_OUT_HONORED"] == d["sample-002"]["steps"][-1]["turn"]
    # every finding carries its regulation source; Tier 2 decisions are post-call and labelled
    for c in d.values():
        for s in c["steps"]:
            assert all(f["regulation"] for f in s["new"])
        assert all(a["source"] in ("llm_cache", "llm_live", "llm_mock") for a in c["postcall"])


def test_replay_shows_the_real_time_limit_on_veiled_threats(tmp_path):
    inj = next(c for c in _replay_data(tmp_path) if c["call_id"] == "inj-001")
    assert inj["stop_at"] is None  # Tier 0+1 alone can't confirm the veiled threat live
    post = {a["rule"]: a for a in inj["postcall"]}
    assert post["THREAT_COERCION"]["outcome"] == "confirmed"  # the post-call judge does
    assert post["THREAT_COERCION"]["source"] == "llm_cache"
