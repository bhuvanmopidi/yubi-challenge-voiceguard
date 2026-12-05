"""Every number quoted in SUBMISSION.md and the README headline must match its committed source.

Sources: docs/benchmark_results.json (written by `voiceguard bench --publish`), docs/
stress_results.json (scripts/stress.py), docs/TIER1.md (5-seed table), the policy pack and
config constants, and AI_AUDIT_LOG.md. Regenerating the benchmark without updating the docs
fails here. That is the point: no stale or hand-typed metric can reach the reviewers.

Documented exemption: the clean-clone build time (a wall-clock measurement of the network
and Docker host, not a benchmark output; see README "Timing").
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from voiceguard.pipeline import CHUNK_SIZE
from voiceguard.policy.models import ScreeningConfig
from voiceguard.synth.dataset import SPLITS
from voiceguard.tier2.config import BUDGET_CAP_USD

ROOT = Path(__file__).resolve().parents[1]
SUB = (ROOT / "SUBMISSION.md").read_text("utf-8")
README = (ROOT / "README.md").read_text("utf-8")
BENCH = json.loads((ROOT / "docs" / "benchmark_results.json").read_text("utf-8"))
STRESS = json.loads((ROOT / "docs" / "stress_results.json").read_text("utf-8"))
DEG, T2 = BENCH["metrics"]["degraded_offline"], BENCH["metrics"]["with_recorded_tier2"]
SETS = ("test_heldout", "test_paraphrase", "test_adversarial")


def f2(x: float) -> str:
    return f"{x:.2f}"


def threat(mode: dict, sp: str) -> dict:
    return mode[sp]["THREAT_COERCION"]


def ci(m: dict) -> str:
    lo, hi = m["recall_ci"]
    return f"[{f2(lo)}, {f2(hi)}]"


def expected() -> dict[str, str]:
    """The exact strings the documents must contain, computed from the committed sources."""
    lat, cost = BENCH["latency"], BENCH["cost_curve"]["risk_based_policy"]
    th = BENCH["throughput"]
    he = "HUMAN_ESCALATION"
    return {
        "R_DEG": ", ".join(
            f"{f2(threat(DEG, sp)['recall'])} {n}"
            for sp, n in zip(SETS, ("held-out", "paraphrase", "adversarial"), strict=True)
        ),  # fmt: skip
        "T2_HELD": "{tp}/{n}".format(
            tp=threat(T2, SETS[0])["tp"], n=threat(T2, SETS[0])["tp"] + threat(T2, SETS[0])["fn"]
        ),
        "T2_HELD_CI": ci(threat(T2, SETS[0])),
        "T2_PARA": "{tp}/{n}".format(
            tp=threat(T2, SETS[1])["tp"], n=threat(T2, SETS[1])["tp"] + threat(T2, SETS[1])["fn"]
        ),
        "T2_ADV": "{tp}/{n}".format(
            tp=threat(T2, SETS[2])["tp"], n=threat(T2, SETS[2])["tp"] + threat(T2, SETS[2])["fn"]
        ),
        "T2_ADV_CI": ci(threat(T2, SETS[2])),
        "T2_PREC": ", ".join(f2(threat(T2, sp)["precision"]) for sp in SETS),
        "VEILED": "{confirmed}/{n}".format(**BENCH["veiled_threats"]["with_recorded_tier2"]),
        "HE": f"{f2(DEG['test_paraphrase'][he]['precision'])} → "
        f"{f2(T2['test_paraphrase'][he]['precision'])}",
        "TP_DEG": f"{th['degraded_offline']:.0f}",
        "TP_T2": f"{th['with_recorded_tier2']:.0f}",
        "P50": f"{lat['incremental_per_turn_ms_tier01']['p50']:.0f}",
        "P99": f"{lat['incremental_per_turn_ms_tier01']['p99']:.0f}",
        "LLM_P50": f2(lat["tier2_api_latency_s_recorded"]["p50"]),
        "LLM_P95": f2(lat["tier2_api_latency_s_recorded"]["p95"]),
        "ROUTED": f"{100 * cost['routed_share']:.0f}",
        "PER_DAY": f"{cost['usd_per_day_100k']:.0f}",
        "SPEND": f2(BENCH["environment"]["tier2_cache_ledger_usd"]),
        "STRESS_CPS": f"{STRESS['run1']['calls_per_second']:.0f}",
        "STRESS_MB": f"{STRESS['peak_memory_mb']['after_run1']:.0f}",
    }


E = expected()


# ------------------------------------------------------------------ SUBMISSION.md
@pytest.mark.parametrize(
    "phrase",
    [
        "threat recall {R_DEG}; precision 1.00",
        "threat recall {T2_HELD} held-out {T2_HELD_CI}, {T2_PARA} paraphrase, "
        "{T2_ADV} adversarial {T2_ADV_CI}; strict precision {T2_PREC}; veiled threats {VEILED}",
        "Human-escalation precision {HE} on paraphrases",
        "{TP_DEG} calls/s offline, {TP_T2} with Tier 2",
        "per-turn decision p99 {P99} ms; LLM p95 {LLM_P95} s",
        "100k-call stress test: {STRESS_CPS} calls/s with store writes, {STRESS_MB} MB peak",
        "{ROUTED}% of calls routed to the LLM, ${PER_DAY}/day at 100k calls; "
        "total API spend ${SPEND}",
    ],
)
def test_submission_numbers_match_committed_outputs(phrase):
    want = phrase.format(**E)
    assert want in SUB, f"SUBMISSION.md should say: {want!r}"


def test_degraded_threat_precision_is_what_submission_claims():
    assert all(f2(threat(DEG, sp)["precision"]) == "1.00" for sp in SETS)


def test_submission_config_numbers_match_the_benchmarked_policy():
    """SUBMISSION describes the policy the committed benchmark measured. A live YAML change
    (e.g. a new screening recall) must not break this; re-running the benchmark updates it."""
    env = BENCH["environment"]
    sc = ScreeningConfig.model_validate(env["tier2_screening"])
    assert f"collections {sc.recall_for('collections') * 100:.0f}% screening recall" in SUB
    others = {sc.recall_for(u) for u in env["use_cases"] if u != "collections"}
    assert len(others) == 1 and f"others {others.pop() * 100:.0f}%" in SUB
    assert f"${BUDGET_CAP_USD:.0f} budget cap" in SUB
    assert f"Batch scoring per {CHUNK_SIZE} calls" in SUB
    assert f"{env['qa_pass_sample_rate'] * 100:.0f}% PASS spot-check" in SUB
    assert f"{SPLITS['test_heldout'].default_n} calls each" in SUB
    n_bugs = len(re.findall(r"^### #\d+", (ROOT / "AI_AUDIT_LOG.md").read_text("utf-8"), re.M))
    assert f"{n_bugs} documented mistakes" in SUB


def test_five_seed_numbers_match_tier1_table():
    tier1 = (ROOT / "docs" / "TIER1.md").read_text("utf-8")
    rows = {
        m.group(1): m.group(2, 3)
        for m in re.finditer(
            r"^\| (held-out|paraphrase|adversarial) \| [^|]+\| ([0-9.]+) ± ([0-9.]+) \|",
            tier1,
            re.M,
        )
    }
    got = re.search(r"Five-seed mean ± std ([0-9.±, ]+)\.", SUB)
    assert got, "SUBMISSION.md should quote the 5-seed mean ± std"
    pairs = [tuple(map(float, x.split("±"))) for x in got.group(1).split(", ")]
    table = [tuple(map(float, rows[k])) for k in ("held-out", "paraphrase", "adversarial")]
    # the table has 3 decimals (themselves rounded), SUBMISSION 2: allow half a unit + slack
    assert all(
        abs(a - b) <= 0.0051
        for p, q in zip(pairs, table, strict=True)
        for a, b in zip(p, q, strict=True)
    ), (pairs, table)


def test_test_count_claim_is_true(request):
    m = re.search(r"(\d+)\+? tests", SUB)
    assert m, "SUBMISSION.md should state the test count"
    items = len(request.session.items)
    if items > 150:  # only meaningful when the whole suite was collected
        assert int(m.group(1)) <= items, (m.group(1), items)


# ------------------------------------------------------------------- README headline
@pytest.mark.parametrize(("label", "sp"), [("held-out wording", SETS[0]),
                                           ("LLM paraphrases", SETS[1]),
                                           ("adversarial", SETS[2])])  # fmt: skip
def test_readme_headline_tables_match_benchmark(label, sp):
    d, t = threat(DEG, sp), threat(T2, sp)
    row_a = (f"| {label} | {d['tp']} / {d['fp']} / {d['fn']} | "
             f"{f2(d['recall'])} {ci(d)} | {f2(d['precision'])} |")  # fmt: skip
    row_b = (f"| {label} | {t['tp']} / {t['fp']} / {t['fn']} | "
             f"{f2(t['recall'])} {ci(t)} | {f2(t['precision'])} / ")  # fmt: skip
    assert row_a in README, row_a
    assert row_b in README, row_b


def test_readme_veiled_speed_and_cost_lines_match():
    v = BENCH["veiled_threats"]["with_recorded_tier2"]
    hit, missed = v["confirmed"], v["n"] - v["confirmed"]
    assert f"| veiled threats (held-out + adversarial) | {hit} / – / {missed} |" in README
    assert f"{E['TP_DEG']} calls/s offline and {E['TP_T2']} with recorded Tier 2" in README
    assert f"p50 {E['P50']} ms / p99 {E['P99']} ms" in README
    assert f"p50 {E['LLM_P50']} s / p95 {E['LLM_P95']} s" in README
    assert f"**{E['ROUTED']}% of calls**" in README and f"${E['PER_DAY']}/day" in README
    assert f"cost ${E['SPEND']} in total" in README
    assert f"{E['STRESS_CPS']} calls/s" in README
