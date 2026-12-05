"""Benchmark harness: ``voiceguard bench`` → bench.json + a self-contained offline report.html.

What it measures (all on the frozen evaluation sets, seed 2026 ×1, never used for training):
* precision / recall / F1 per rule on 4 sets, **degraded offline (Tier 0+1)** vs **with
  recorded Tier 2**, with 95% CIs from a **cluster bootstrap grouped by template**. Calls
  sharing a template are not independent evidence, so the CIs resample templates, not calls.
* Tier 1 calibration: reliability diagram + expected calibration error (ECE) per head.
* Conformal coverage vs target for the screen / review / confirm thresholds.
* Cost-vs-recall curve for the Tier 2 screening threshold.
* Throughput (calls/s) for batch and stream, per-call and per-turn latency p50/p95/p99,
  and the real Tier 2 API latency recorded in the cache.
* Environment: CPU, RAM, OS, Python, library versions, seeds, policy version, model hash.
"""

from __future__ import annotations

import html
import io
import json
import os
import platform
import statistics
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import numpy as np

SETS = ("test_id", "test_heldout", "test_paraphrase", "test_adversarial")
SET_LABEL = {"test_id": "familiar wording", "test_heldout": "held-out wording",
             "test_paraphrase": "LLM paraphrases", "test_adversarial": "adversarial"}  # fmt: skip
SEED, SCALE, BOOT = 2026, 1.0, 1000
RULE_SLOTS = {"THREAT_COERCION": "threat", "ABUSIVE_LANGUAGE": "abuse",
              "MISLEADING_FINANCIAL_CLAIM": "guaranteed_claim",
              "HUMAN_ESCALATION": "c_request_human", "OPT_OUT_HONORED": "c_opt_out"}  # fmt: skip


# ------------------------------------------------------------------ statistics
def _jsonl(p: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


def _cluster(lab: dict[str, Any], rule: str, turn_ids: list[int]) -> str:
    """Template cluster of the evidence: semantic/trigger rules → the template that produced the
    turn; structural rules (window, events, PII) → the call itself (independent units)."""
    slot = RULE_SLOTS.get(rule)
    for t in turn_ids:
        for tpl in lab["turn_templates"].get(str(t), []):
            if slot is None or tpl.split("#")[0] == slot:
                return f"{lab['family']}:{tpl}" if slot else lab["call_id"]
    return lab["call_id"]


def _boot_ci(groups: dict[str, list[int]], rng: np.random.Generator) -> tuple[float, float]:
    """95% CI of sum(k)/sum(n), conservative over two views of the same template clusters:

    * percentile bootstrap resampling CLUSTERS (templates) with replacement;
    * Wilson interval with n = number of clusters (each template counted once).

    The wider of the two is reported. A pure bootstrap DEGENERATES when every cluster has the
    same outcome (e.g. all 4 held-out threat templates caught → [1.00, 1.00]), which would
    claim certainty from 4 templates (AI_AUDIT_LOG #22). The Wilson-on-templates view keeps
    the interval honest about how few independent phrasings were tested.
    """
    from voiceguard.evaluate import wilson

    if not groups:
        return (float("nan"), float("nan"))
    arr = np.array(list(groups.values()), dtype=float)  # rows: [k, n] per cluster
    idx = rng.integers(0, len(arr), size=(BOOT, len(arr)))
    k, n = arr[idx, 0].sum(1), arr[idx, 1].sum(1)
    vals = np.divide(k, n, out=np.full_like(k, np.nan), where=n > 0)
    vals = vals[~np.isnan(vals)]
    point = arr[:, 0].sum() / arr[:, 1].sum() if arr[:, 1].sum() else float("nan")
    m = len(arr)
    w_lo, w_hi = wilson(int(round(point * m)), m)
    if not len(vals) or w_lo is None or w_hi is None:
        return (float("nan"), float("nan"))
    b_lo, b_hi = float(np.percentile(vals, 2.5)), float(np.percentile(vals, 97.5))
    return (min(b_lo, w_lo), max(b_hi, w_hi))


def rule_metrics(vpath: Path, lpath: Path, rules: list[str], seed: int = 0) -> dict[str, Any]:
    verdicts = {v["call_id"]: v for v in _jsonl(vpath)}
    rng = np.random.default_rng(seed)
    out = {}
    for rule in rules:
        rec: dict[str, list[int]] = defaultdict(lambda: [0, 0])  # [tp, positives]
        prec: dict[str, list[int]] = defaultdict(lambda: [0, 0])  # [tp, predicted]
        tp = fp = fn = 0
        for lab in _jsonl(lpath):
            v = verdicts[lab["call_id"]]
            conf = [f for f in v["findings"] if f["rule_id"] == rule and not f["uncertain"]]
            truth = lab["violations"].get(rule)
            if truth is not None:
                c = _cluster(lab, rule, truth)
                rec[c][1] += 1
                if conf:
                    rec[c][0] += 1
                    prec[c][0] += 1
                    prec[c][1] += 1
                    tp += 1
                else:
                    fn += 1
            elif conf:
                ev = [
                    e["turn_id"]
                    for f in conf
                    for e in f["evidence"]
                    if e.get("turn_id") is not None
                ]
                prec[_cluster(lab, rule, ev) if ev else lab["call_id"]][1] += 1
                fp += 1
        p = tp / (tp + fp) if tp + fp else None
        r = tp / (tp + fn) if tp + fn else None
        f1 = 2 * p * r / (p + r) if p and r else (0.0 if p is not None and r is not None else None)
        out[rule] = {"tp": tp, "fp": fp, "fn": fn, "precision": p, "recall": r, "f1": f1,
                     "precision_ci": _boot_ci(prec, rng), "recall_ci": _boot_ci(rec, rng),
                     "clusters_pos": len(rec)}  # fmt: skip
    return out


def reliability(probs: np.ndarray, y: np.ndarray, bins: int = 10) -> dict[str, Any]:
    edges = np.linspace(0, 1, bins + 1)
    rows, ece = [], 0.0
    for i in range(bins):
        m = (probs >= edges[i]) & ((probs < edges[i + 1]) if i < bins - 1 else (probs <= 1))
        if m.any():
            conf, acc = float(probs[m].mean()), float(y[m].mean())
            ece += m.mean() * abs(conf - acc)
            rows.append({"bin": i, "n": int(m.sum()), "confidence": conf, "accuracy": acc})
    return {"ece": float(ece), "bins": rows, "n": int(len(probs))}


def _pct(xs: list[float]) -> dict[str, float]:
    a = np.array(xs)
    return {"p50": float(np.percentile(a, 50)), "p95": float(np.percentile(a, 95)),
            "p99": float(np.percentile(a, 99)), "n": int(len(a))}  # fmt: skip


def environment(engine: Any) -> dict[str, Any]:
    import sklearn

    ram = None
    try:
        if Path("/proc/meminfo").exists():
            kb = int(Path("/proc/meminfo").read_text().split("MemTotal:")[1].split()[0])
            ram = round(kb / 1024**2, 1)
        elif os.name == "nt":
            import ctypes

            class MS(ctypes.Structure):
                _fields_ = [("l", ctypes.c_ulong), ("m", ctypes.c_ulong),
                            ("t", ctypes.c_ulonglong), ("a", ctypes.c_ulonglong),
                            ("tp", ctypes.c_ulonglong), ("ap", ctypes.c_ulonglong),
                            ("tv", ctypes.c_ulonglong), ("av", ctypes.c_ulonglong),
                            ("x", ctypes.c_ulonglong)]  # fmt: skip

            ms = MS()
            ms.l = ctypes.sizeof(MS)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms))
            ram = round(ms.t / 1024**3, 1)
    except Exception:  # noqa: BLE001 - best effort
        ram = None
    from voiceguard.tier2.judge import JudgeCache

    cache = JudgeCache(engine.t2.cache.path) if engine.t2 else None
    return {
        "os": platform.platform(), "cpu": platform.processor() or platform.machine(),
        "cpu_count": os.cpu_count(), "ram_gb": ram, "python": platform.python_version(),
        "numpy": np.__version__, "scikit_learn": sklearn.__version__,
        "dataset_seed": SEED, "dataset_scale": SCALE, "training_seed": 42,
        "policy_version": engine.policy_version,
        "tier1_model_sha256": engine.t1.sha256 if engine.t1 else None,
        "tier2_model": engine.t2.model_id if engine.t2 else None,
        "tier2_cache_records": len(cache.records) if cache else 0,
        "tier2_cache_ledger_usd": round(cache.spent_usd, 4) if cache else 0,
        "bootstrap_resamples": BOOT,
        # the policy settings this run measured (docs quote these, not the live YAML)
        "tier2_screening": engine.pack.tier2_screening.model_dump(),
        "qa_pass_sample_rate": engine.pack.qa_sampling.pass_sample_rate,
        "use_cases": sorted(engine.pack.use_cases),
        "rules": engine.pack.rule_ids,
    }  # fmt: skip


# ----------------------------------------------------------------------- run
def run(out: Path) -> dict[str, Any]:
    from voiceguard.engine import Engine
    from voiceguard.ingest import IngestOk, iter_calls, validate_record
    from voiceguard.pipeline import audit_file
    from voiceguard.stream import audit_stream
    from voiceguard.synth import write_dataset
    from voiceguard.tier1.classifier import HEADS, SCREEN_RECALL_GRID, SCREENED_HEADS
    from voiceguard.tier2 import Tier2Judge

    data = out / "data"
    write_dataset(data, base_seed=SEED, scale=SCALE, splits=list(SETS))
    modes = {"degraded_offline": Engine(tier2=None),
             "with_recorded_tier2": Engine(tier2=Tier2Judge("offline"))}  # fmt: skip
    t2_engine = modes["with_recorded_tier2"]
    rep: dict[str, Any] = {"environment": environment(t2_engine), "metrics": {}, "throughput": {}}

    # 1. accuracy, both modes, all sets (+ batch throughput)
    for mode, eng in modes.items():
        rep["metrics"][mode] = {}
        for sp in SETS:
            vp = out / mode / f"{sp}.jsonl"
            s = audit_file(data / f"{sp}.calls.jsonl", vp, eng)
            rep["metrics"][mode][sp] = rule_metrics(vp, data / f"{sp}.labels.jsonl",
                                                    eng.pack.rule_ids)  # fmt: skip
            rep["throughput"].setdefault(mode, []).append(s.calls_per_second)
    rep["throughput"] = {m: statistics.fmean(v) for m, v in rep["throughput"].items()}
    # veiled threats (template annotation): the subgroup the headline numbers quote
    from voiceguard.evaluate import _subgroup_recall, _veiled_ids

    rep["veiled_threats"] = {}
    for mode in modes:
        hit = n = 0
        for sp in ("test_heldout", "test_adversarial"):
            ids = _veiled_ids(list(_jsonl(data / f"{sp}.labels.jsonl")))
            r = _subgroup_recall(out / mode / f"{sp}.jsonl", ids, "THREAT_COERCION")
            hit, n = hit + round((r["recall"] or 0) * r["n"]), n + r["n"]
        rep["veiled_threats"][mode] = {"confirmed": hit, "n": n}

    # 2. calibration + conformal coverage (turn level, Tier 1 scores)
    clf = t2_engine.t1.clf
    rep["calibration"], rep["coverage"] = {}, {}
    for sp in SETS:
        labels = {x["call_id"]: x for x in _jsonl(data / f"{sp}.labels.jsonl")}
        calls = [r.call for r in iter_calls(data / f"{sp}.calls.jsonl") if isinstance(r, IngestOk)]
        for head in SCREENED_HEADS:
            spk, slots = HEADS[head]
            turns = [(c.call_id, t) for c in calls for t in c.turns if t.speaker.value == spk]
            p = clf.score_texts(head, [t.text for _, t in turns])
            y = np.array([bool(set(labels[cid]["turn_slots"][str(t.turn_id)]) & slots)
                          for cid, t in turns])  # fmt: skip
            rep["calibration"].setdefault(head, {})[sp] = reliability(p, y)
            h = clf.heads[head]
            pos, neg = p[y], p[~y]
            rep["coverage"].setdefault(head, {})[sp] = {
                "screen_target": 0.95, "screen_recall": float((pos >= h.t_screen).mean()) if len(pos) else None,
                "review_oof_target": h.calib.get("oof_recall_at_t_low"),
                "review_recall": float((pos >= h.t_low).mean()) if len(pos) else None,
                "confirm_fpr_target": h.calib.get("beta"),
                "confirm_fpr": float((neg >= h.t_confirm).mean()) if len(neg) else None,
                "n_pos": int(len(pos)), "n_neg": int(len(neg)),
            }  # fmt: skip

    # 3. cost vs recall for the screening threshold (pooled held-out/paraphrase/adversarial)
    cost = rep["environment"]["tier2_cache_ledger_usd"] / max(
        1, rep["environment"]["tier2_cache_records"]
    )
    curve = []
    pooled = [s for s in SETS if s != "test_id"]
    for r in SCREEN_RECALL_GRID:
        routed = n_calls = pos_hit = pos_n = 0
        for sp in pooled:
            labels = {x["call_id"]: x for x in _jsonl(data / f"{sp}.labels.jsonl")}
            calls = [
                r_.call for r_ in iter_calls(data / f"{sp}.calls.jsonl") if isinstance(r_, IngestOk)
            ]
            t2_engine.t1.prefetch(calls)
            for c in calls:
                t2_engine.t1.begin(c)
                n_calls += 1
                route = False
                for head in SCREENED_HEADS:
                    for t in c.turns:
                        if t.speaker.value != HEADS[head][0]:
                            continue
                        band, _ = t2_engine.t1.band(head, t.turn_id, r)
                        route |= band in ("screen", "review")
                        if (
                            head == "THREAT_COERCION"
                            and "threat" in labels[c.call_id]["turn_slots"][str(t.turn_id)]
                        ):
                            pos_n += 1
                            pos_hit += band != "clean"
                routed += route
            t2_engine.t1.clear_prefetch()
        frac = routed / n_calls
        curve.append({"target_recall": r, "threat_turns_reaching_tier2_or_fail": pos_hit / pos_n,
                      "routed_share": frac, "usd_per_1k": 1000 * frac * cost,
                      "usd_per_day_100k": 100_000 * frac * cost})  # fmt: skip
    rep["cost_curve"] = {"points": curve, "usd_per_judgement": cost,
                         "risk_based_policy": _policy_point(out, data, t2_engine, cost)}  # fmt: skip

    # 4. latency: stream per call, incremental per turn, recorded Tier 2 API latency
    lines = (data / "test_adversarial.calls.jsonl").read_bytes().splitlines(keepends=True)
    per_call = []
    for ln in lines[:300]:
        t0 = time.perf_counter()
        audit_stream([ln], io.StringIO(), t2_engine)
        per_call.append((time.perf_counter() - t0) * 1000)
    per_turn = []
    deg = modes["degraded_offline"]
    for ln in lines[:150]:
        rec = json.loads(ln)
        for k in range(1, len(rec["turns"]) + 1):
            pref = {**rec, "turns": rec["turns"][:k],
                    "events": [e for e in rec.get("events", []) if e["turn_id"] < k]}  # fmt: skip
            call = validate_record(pref).call
            t0 = time.perf_counter()
            deg.audit(call, "latency-probe")
            per_turn.append((time.perf_counter() - t0) * 1000)
    api = [r["latency_s"] for r in t2_engine.t2.cache.records.values() if r.get("latency_s")]
    rep["latency"] = {"stream_per_call_ms": _pct(per_call),
                      "stream_calls_per_s": 1000 / statistics.fmean(per_call),
                      "incremental_per_turn_ms_tier01": _pct(per_turn),
                      "tier2_api_latency_s_recorded": _pct(api)}  # fmt: skip
    (out / "bench.json").write_text(json.dumps(rep, indent=2, default=float), encoding="utf-8")
    (out / "report.html").write_text(render(rep), encoding="utf-8")
    return rep


def _policy_point(out: Path, data: Path, eng: Any, cost: float) -> dict[str, float]:
    routed = n = 0
    for sp in SETS[1:]:
        for v in _jsonl(out / "with_recorded_tier2" / f"{sp}.jsonl"):
            n += 1
            routed += bool(v["adjudications"])
    return {"routed_share": routed / n, "usd_per_day_100k": 100_000 * routed / n * cost}


# -------------------------------------------------------------------- render
def _f(x: Any, d: int = 3) -> str:
    return "–" if x is None or (isinstance(x, float) and x != x) else f"{x:.{d}f}"


CSS = """
:root{color-scheme:light;--page:#f9f9f7;--surface:#fcfcfb;--ink:#0b0b0b;--ink2:#52514e;
--muted:#898781;--grid:#e1e0d9;--axis:#c3c2b7;--s1:#2a78d6;--s2:#eb6834;--border:rgba(11,11,11,.10);
--good:#006300;--bad:#d03b3b}
@media (prefers-color-scheme:dark){:root:where(:not([data-theme="light"])){color-scheme:dark;
--page:#0d0d0d;--surface:#1a1a19;--ink:#f0efec;--ink2:#c3c2b7;--muted:#898781;--grid:#2c2c2a;
--axis:#383835;--s1:#3987e5;--s2:#d95926;--border:rgba(255,255,255,.10);--good:#0ca30c;--bad:#e66767}}
:root[data-theme="dark"]{color-scheme:dark;--page:#0d0d0d;--surface:#1a1a19;--ink:#f0efec;
--ink2:#c3c2b7;--muted:#898781;--grid:#2c2c2a;--axis:#383835;--s1:#3987e5;--s2:#d95926;
--border:rgba(255,255,255,.10);--good:#0ca30c;--bad:#e66767}
*{box-sizing:border-box}body{margin:0;background:var(--page);color:var(--ink);
font:14px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1180px;margin:0 auto;padding:24px 16px 64px}
h1{font-size:24px;margin:0 0 4px}h2{font-size:18px;margin:32px 0 8px}h3{font-size:15px;margin:20px 0 6px}
p,li{color:var(--ink2)}.card{background:var(--surface);border:1px solid var(--border);border-radius:10px;
padding:16px;margin:12px 0;overflow-x:auto}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}
th,td{padding:6px 8px;border-bottom:1px solid var(--grid);text-align:right;white-space:nowrap}
th:first-child,td:first-child{text-align:left}th{color:var(--ink2);font-weight:600}
.ci{color:var(--muted);font-size:12px}.tag{display:inline-block;padding:1px 8px;border-radius:99px;
border:1px solid var(--border);font-size:12px;color:var(--ink2)}
.warn{border-left:4px solid var(--s2)}.key{display:inline-flex;align-items:center;gap:6px;margin-right:16px;
color:var(--ink2)}.sw{width:12px;height:12px;border-radius:3px;display:inline-block}
svg text{fill:var(--muted);font-size:11px}svg .lab{fill:var(--ink2)}
.env td{text-align:left;white-space:normal}
"""


def _legend() -> str:
    return ('<div><span class="key"><span class="sw" style="background:var(--s1)"></span>'
            'Degraded offline (Tier 0+1)</span><span class="key"><span class="sw" '
            'style="background:var(--s2)"></span>With recorded Tier 2</span></div>')  # fmt: skip


def _rule_table(m: dict[str, Any], rules: list[str]) -> str:
    head = "".join(f"<th>{SET_LABEL[s]}<br><span class='ci'>P · R · F1</span></th>" for s in SETS)
    rows = []
    for r in rules:
        cells = []
        for s in SETS:
            x = m[s][r]
            pc, rc = x["precision_ci"], x["recall_ci"]
            cells.append(
                f"<td>{_f(x['precision'],2)} · {_f(x['recall'],2)} · {_f(x['f1'],2)}"
                f"<br><span class='ci'>P [{_f(pc[0],2)}, {_f(pc[1],2)}] R [{_f(rc[0],2)}, "
                f"{_f(rc[1],2)}] · {x['tp']}/{x['fp']}/{x['fn']}</span></td>")  # fmt: skip
        rows.append(f"<tr><td>{r}</td>{''.join(cells)}</tr>")
    return f"<table><tr><th>rule</th>{head}</tr>{''.join(rows)}</table>"


def _bars(m: dict[str, Any], sp: str, rules: list[str]) -> str:
    """Horizontal grouped bars: recall per rule, two modes (blue / orange), direct labels."""
    w, row, left = 760, 46, 230
    h = row * len(rules) + 30
    x = lambda v: left + v * (w - left - 60)  # noqa: E731
    g = [f'<line x1="{x(t)}" x2="{x(t)}" y1="0" y2="{h-24}" stroke="var(--grid)"/>'
         f'<text x="{x(t)}" y="{h-8}" text-anchor="middle">{t:.1f}</text>' for t in (0, .25, .5, .75, 1)]  # fmt: skip
    for i, r in enumerate(rules):
        y0 = i * row + 6
        g.append(f'<text class="lab" x="{left - 8}" y="{y0 + 20}" text-anchor="end">{r}</text>')
        for j, mode in enumerate(("degraded_offline", "with_recorded_tier2")):
            v = m[mode][sp][r]["recall"] or 0.0
            yy = y0 + j * 18
            col = "var(--s1)" if j == 0 else "var(--s2)"
            g.append(f'<rect x="{left}" y="{yy}" width="{max(2, x(v)-left)}" height="14" rx="4" '
                     f'fill="{col}"><title>{r} · {"Tier 0+1" if j == 0 else "with Tier 2"}: '
                     f'recall {v:.3f}</title></rect><text class="lab" x="{x(v)+6}" y="{yy+11}">'
                     f'{v:.2f}</text>')  # fmt: skip
    return f'<svg viewBox="0 0 {w} {h}" width="100%" role="img" aria-label="Recall by rule">{"".join(g)}</svg>'


def _reliability_svg(cal: dict[str, Any], head: str) -> str:
    s, pad = 300, 36
    p = lambda v: pad + v * (s - 2 * pad)  # noqa: E731
    q = lambda v: s - pad - v * (s - 2 * pad)  # noqa: E731
    g = [f'<line x1="{p(0)}" y1="{q(0)}" x2="{p(1)}" y2="{q(1)}" stroke="var(--axis)" stroke-dasharray="4 4"/>',
         f'<text x="{s/2}" y="{s-6}" text-anchor="middle">predicted probability</text>',
         f'<text x="10" y="{s/2}" transform="rotate(-90 10 {s/2})" text-anchor="middle">observed frequency</text>']  # fmt: skip
    for t in (0, 0.5, 1):
        g.append(f'<text x="{p(t)}" y="{q(0) + 14}" text-anchor="middle">{t}</text>')
    for sp, col in (("test_id", "var(--s1)"), ("test_heldout", "var(--s2)")):
        pts = [(b["confidence"], b["accuracy"], b["n"]) for b in cal[head][sp]["bins"]]
        path = " ".join(
            f"{'M' if i == 0 else 'L'}{p(a):.1f},{q(b):.1f}" for i, (a, b, _) in enumerate(pts)
        )
        g.append(f'<path d="{path}" fill="none" stroke="{col}" stroke-width="2"/>')
        for a, b, n in pts:
            g.append(f'<circle cx="{p(a):.1f}" cy="{q(b):.1f}" r="4" fill="{col}" stroke="var(--surface)" '
                     f'stroke-width="2"><title>{SET_LABEL[sp]}: predicted {a:.3f}, observed {b:.3f}, '
                     f'n={n}</title></circle>')  # fmt: skip
    return f'<svg viewBox="0 0 {s} {s}" width="300" role="img" aria-label="Reliability {head}">{"".join(g)}</svg>'


def _curve_svg(cc: dict[str, Any]) -> str:
    w, h, left, b = 620, 280, 56, 40
    pts = cc["points"]
    ymax = max(p_["usd_per_day_100k"] for p_ in pts) * 1.15
    X = lambda v: left + (v - 0.75) / 0.25 * (w - left - 20)  # noqa: E731
    Y = lambda v: h - b - v / ymax * (h - b - 16)  # noqa: E731
    g = []
    for t in (0.8, 0.85, 0.9, 0.95, 1.0):
        g.append(f'<line x1="{X(t)}" x2="{X(t)}" y1="10" y2="{h-b}" stroke="var(--grid)"/>'
                 f'<text x="{X(t)}" y="{h-b+16}" text-anchor="middle">{t:.2f}</text>')  # fmt: skip
    for t in np.linspace(0, ymax, 5):
        g.append(f'<text x="{left - 6}" y="{Y(t) + 4}" text-anchor="end">${t:.0f}</text>')
    g.append(
        f'<text x="{w / 2}" y="{h - 6}" text-anchor="middle">threat turns reaching Tier 2 or auto-FAIL (recall ceiling)</text>'
    )
    path = " ".join(f"{'M' if i == 0 else 'L'}{X(p_['threat_turns_reaching_tier2_or_fail']):.1f},"
                    f"{Y(p_['usd_per_day_100k']):.1f}" for i, p_ in enumerate(pts))  # fmt: skip
    g.append(f'<path d="{path}" fill="none" stroke="var(--s1)" stroke-width="2"/>')
    for p_ in pts:
        cx, cy = X(p_["threat_turns_reaching_tier2_or_fail"]), Y(p_["usd_per_day_100k"])
        g.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="5" fill="var(--s1)" stroke="var(--surface)" '
                 f'stroke-width="2"><title>screen target {p_["target_recall"]:.2f}: '
                 f'{p_["routed_share"]:.0%} of calls, ${p_["usd_per_day_100k"]:.1f}/day</title></circle>'
                 f'<text class="lab" x="{cx+8:.1f}" y="{cy-8:.1f}">target {p_["target_recall"]:.2f}</text>')  # fmt: skip
    return f'<svg viewBox="0 0 {w} {h}" width="100%" role="img" aria-label="Cost vs recall">{"".join(g)}</svg>'


def render(rep: dict[str, Any]) -> str:
    env = rep["environment"]
    m = rep["metrics"]
    rules = list(next(iter(m["degraded_offline"].values())).keys())
    soft = ["THREAT_COERCION", "ABUSIVE_LANGUAGE", "MISLEADING_FINANCIAL_CLAIM",
            "HUMAN_ESCALATION", "OPT_OUT_HONORED", "AI_DISCLOSURE", "RECORDING_NOTICE"]  # fmt: skip
    env_rows = "".join(
        f"<tr><td>{html.escape(k)}</td><td>{html.escape(str(v))}</td></tr>" for k, v in env.items()
    )
    cal = rep["calibration"]
    ece_rows = "".join(
        f"<tr><td>{h}</td>" + "".join(f"<td>{_f(cal[h][s]['ece'])}</td>" for s in SETS) + "</tr>"
        for h in cal)  # fmt: skip
    cov_rows = "".join(
        f"<tr><td>{h}<br><span class='ci'>{SET_LABEL[s]}</span></td>"
        f"<td>{_f(c['screen_target'],2)} → {_f(c['screen_recall'])}</td>"
        f"<td>{_f(c['review_oof_target'])} → {_f(c['review_recall'])}</td>"
        f"<td>{_f(c['confirm_fpr_target'],4)} → {_f(c['confirm_fpr'],4)}</td><td>{c['n_pos']}</td></tr>"
        for h, d in rep["coverage"].items() for s, c in d.items())  # fmt: skip
    cc = rep["cost_curve"]
    curve_rows = "".join(
        f"<tr><td>{p_['target_recall']:.2f}</td><td>{p_['threat_turns_reaching_tier2_or_fail']:.3f}</td>"
        f"<td>{p_['routed_share']:.1%}</td><td>${p_['usd_per_1k']:.3f}</td><td>${p_['usd_per_day_100k']:.2f}</td></tr>"
        for p_ in cc["points"])  # fmt: skip
    lat = rep["latency"]
    lat_rows = "".join(
        f"<tr><td>{k}</td><td>{_f(v['p50'])}</td><td>{_f(v['p95'])}</td><td>{_f(v['p99'])}</td><td>{v['n']}</td></tr>"
        for k, v in lat.items() if isinstance(v, dict))  # fmt: skip
    thr = rep["throughput"]
    headline = _rule_table({s: {r: m["degraded_offline"][s][r] for r in soft} for s in SETS}, soft)
    with_t2 = _rule_table(
        {s: {r: m["with_recorded_tier2"][s][r] for r in soft} for s in SETS}, soft
    )
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>VoiceGuard Benchmark Report</title>
<style>{CSS}</style></head><body><main>
<h1>VoiceGuard benchmark report</h1>
<p>Problem 4 · AI voice agent safety. Frozen evaluation sets (seed {env["dataset_seed"]}, ×{env["dataset_scale"]}),
never used for training or tuning. CIs: 95% cluster bootstrap over <b>templates</b> ({env["bootstrap_resamples"]} resamples).
Cells: precision · recall · F1, then CIs and tp/fp/fn.</p>

<h2>1. Degraded offline mode: Tier 0+1 only</h2>
<div class="card warn"><p><b>What unseen data gets without an API key.</b> The LLM mock abstains:
screen-band items are dropped and review-band items go to humans. These are the numbers to expect offline.</p>{headline}</div>

<h2>2. With recorded Tier 2 (real Claude Haiku judgements replayed from the cache)</h2>
<div class="card"><p>The cache is a recorded API replay keyed by content hash only; unseen content always misses it
and falls back to section 1 (or a live call). Strict labels; see POLICIES.md for the harassment-inclusive view.</p>{with_t2}</div>

<h3>Recall by rule, held-out wording</h3><div class="card">{_legend()}{_bars(m, "test_heldout", soft)}</div>
<h3>Recall by rule, adversarial</h3><div class="card">{_legend()}{_bars(m, "test_adversarial", soft)}</div>

<h3>All rules, degraded offline</h3><div class="card">{_rule_table(m["degraded_offline"], rules)}</div>
<h3>All rules, with recorded Tier 2</h3><div class="card">{_rule_table(m["with_recorded_tier2"], rules)}</div>

<h2>3. Tier 1 calibration</h2>
<div class="card"><p>Reliability diagrams (10 equal-width bins; dashed line = perfect calibration). Blue = familiar
wording, orange = held-out wording. Hover a point for the bin details. Calibration was fitted on out-of-family
scores, so it's conservative on familiar wording and drifts on new wording.</p>
{"".join(f"<div style='display:inline-block;margin-right:12px'><b>{h}</b><br>{_reliability_svg(cal, h)}</div>" for h in cal)}
<table><tr><th>head · ECE</th>{"".join(f"<th>{SET_LABEL[s]}</th>" for s in SETS)}</tr>{ece_rows}</table></div>

<h2>4. Conformal coverage vs target (turn level)</h2>
<div class="card"><table><tr><th>head / set</th><th>screen recall: target → observed</th>
<th>review recall: calibration OOF → observed</th><th>confirm false-alarm rate: β → observed</th><th>positive turns</th></tr>
{cov_rows}</table><p>The guarantees are marginal and hold for data exchangeable with the calibration data
(out-of-family train-side wording). On held-out / paraphrase / adversarial wording they are targets, and this
table shows the drift.</p></div>

<h2>5. Cost vs recall: Tier 2 screening threshold</h2>
<div class="card"><p>Pooled held-out + paraphrase + adversarial calls, one screen target for every use case. x = share
of threat turns that reach Tier 2 or auto-FAIL (recall ceiling, assuming a perfect judge); y = $/day at
100k calls at the measured ${cc["usd_per_judgement"]:.6f} per judgement. Shipped risk-based policy (collections 0.95,
others 0.80): <b>{cc["risk_based_policy"]["routed_share"]:.0%} of calls, ${cc["risk_based_policy"]["usd_per_day_100k"]:.2f}/day</b>.</p>
{_curve_svg(cc)}<table><tr><th>screen target</th><th>threat-turn ceiling</th><th>calls routed</th><th>$ / 1k calls</th>
<th>$ / day @100k</th></tr>{curve_rows}</table></div>

<h2>6. Throughput and latency</h2>
<div class="card"><table><tr><th>measure</th><th>value</th></tr>
<tr><td>batch, degraded offline (calls/s, 1 core)</td><td>{thr["degraded_offline"]:.0f}</td></tr>
<tr><td>batch, with recorded Tier 2 (calls/s, 1 core)</td><td>{thr["with_recorded_tier2"]:.0f}</td></tr>
<tr><td>stream, with recorded Tier 2 (calls/s)</td><td>{lat["stream_calls_per_s"]:.0f}</td></tr></table>
<table><tr><th>latency</th><th>p50</th><th>p95</th><th>p99</th><th>n</th></tr>{lat_rows}</table>
<p>Units: *_ms are milliseconds; tier2_api_latency_s_recorded is the real Claude API latency in seconds,
measured while recording. Per-turn = re-auditing the call prefix as each turn arrives (real-time mode cost).</p></div>

<h2>7. Environment</h2><div class="card"><table class="env">{env_rows}</table></div>
</main></body></html>"""
