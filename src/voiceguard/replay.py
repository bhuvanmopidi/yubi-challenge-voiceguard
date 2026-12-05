"""Live replay demo (``voiceguard replay``): one static HTML page, no framework, no network.

For each chosen call, the transcript is re-audited as a growing prefix (turn 1, turns 1-2,
...): exactly what a real-time auditor would know when that turn arrives. Findings appear at
the turn where they first become provable, and the page marks the STOP point: the first turn
with a confirmed CRITICAL finding, where a production system would cut or hand over the call.

Honesty rules for real-time:
* "within the first N agent turns" rules are only judged once N agent turns exist (or at
  the end of the call); before that they're pending, not violated;
* "call ended before the obligation was met" is only knowable at the real end of the call;
* the Tier 2 LLM judge runs post-call on the full transcript (it takes seconds), so its
  decisions appear in a separate "post-call" lane, with their source (cache / live / mock).
"""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

from voiceguard.engine import Engine
from voiceguard.ingest import IngestOk, iter_calls, validate_record
from voiceguard.policy.models import RuleKind
from voiceguard.schemas import Call, Severity, Speaker

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CALLS = (
    (ROOT / "data/samples/calls.jsonl", "sample-002"),
    (ROOT / "data/samples/injection_calls.jsonl", "inj-001"),
    (ROOT / "data/samples/calls.jsonl", "sample-003"),
)


def _prefix(call: Call, k: int) -> Call:
    d = json.loads(call.model_dump_json())
    d["turns"] = d["turns"][:k]
    d["events"] = [e for e in d.get("events", []) if e["turn_id"] < d["turns"][-1]["turn_id"] + 1]
    return validate_record(d).call  # type: ignore[return-value]


def _key(f: Any) -> tuple:
    return (f.rule_id, tuple(e.turn_id for e in f.evidence), f.uncertain)


def replay_call(call: Call, realtime: Engine, postcall: Engine) -> dict[str, Any]:
    kinds = {r.id: r.kind for r in realtime.pack.rules}
    n_req = {r.id: int(r.params.get("within_agent_turns", 0)) for r in realtime.pack.rules}
    seen: set[tuple] = set()
    steps, stop_at = [], None
    for k in range(1, len(call.turns) + 1):
        pre = _prefix(call, k)
        final = k == len(call.turns)
        agent_turns = sum(t.speaker == Speaker.AGENT for t in pre.turns)
        v = realtime.audit(pre, f"replay-{k}")
        new = []
        for f in v.findings:
            if f.rule_id.startswith("SYS."):
                continue
            if (
                kinds.get(f.rule_id) == RuleKind.OPENING_DISCLOSURE
                and agent_turns < n_req[f.rule_id]
                and not final
            ):
                continue  # pending: the agent still has a turn left to disclose
            if "call ended before" in f.message and not final:
                continue  # not knowable mid-call
            if _key(f) in seen:
                continue
            seen.add(_key(f))
            new.append({"rule": f.rule_id, "source": f.source.value, "confidence": round(f.confidence, 3),
                        "uncertain": f.uncertain, "severity": f.severity.value, "message": f.message,
                        "regulation": f.regulation_ref or ""})  # fmt: skip
            if stop_at is None and not f.uncertain and f.severity == Severity.CRITICAL:
                stop_at = k - 1
        t = call.turns[k - 1]
        steps.append({"turn": t.turn_id, "speaker": t.speaker.value, "text": t.text, "new": new})
    full = postcall.audit(call, "replay-full")
    post = [{"rule": a.rule_id, "outcome": a.outcome, "source": a.source.value, "model": a.model,
             "turn": a.turn_id, "quote": a.quote, "reason": a.reason}
            for a in full.adjudications]  # fmt: skip
    return {"call_id": call.call_id, "use_case": str(call.metadata.use_case),
            "started_at": (call.metadata.started_at.isoformat()
                               if call.metadata.started_at else "unknown"), "steps": steps,
            "stop_at": stop_at, "postcall": post, "final_status": full.status.value}  # fmt: skip


def build(out_html: Path, calls: tuple = DEFAULT_CALLS) -> Path:
    from voiceguard.tier2 import Tier2Judge

    realtime = Engine(tier2=None, qa_sample_rate=0.0)
    postcall = Engine(tier2=Tier2Judge("offline"), qa_sample_rate=0.0)
    data = []
    for path, cid in calls:
        call = next(
            r.call for r in iter_calls(path) if isinstance(r, IngestOk) and r.call.call_id == cid
        )
        data.append(replay_call(call, realtime, postcall))
    out_html.parent.mkdir(parents=True, exist_ok=True)
    out_html.write_text(
        PAGE.replace("__DATA__", html.escape(json.dumps(data), quote=False)), encoding="utf-8"
    )
    return out_html


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>VoiceGuard Live Replay</title>
<style>
:root{color-scheme:light;--page:#f9f9f7;--surface:#fcfcfb;--ink:#0b0b0b;--ink2:#52514e;--muted:#898781;
--grid:#e1e0d9;--border:rgba(11,11,11,.10);--agent:#2a78d6;--cust:#898781;--crit:#d03b3b;--warn:#fab219;--good:#006300}
@media (prefers-color-scheme:dark){:root:where(:not([data-theme="light"])){color-scheme:dark;--page:#0d0d0d;
--surface:#1a1a19;--ink:#f0efec;--ink2:#c3c2b7;--grid:#2c2c2a;--border:rgba(255,255,255,.10);--agent:#3987e5;--good:#0ca30c}}
:root[data-theme="dark"]{color-scheme:dark;--page:#0d0d0d;--surface:#1a1a19;--ink:#f0efec;--ink2:#c3c2b7;
--grid:#2c2c2a;--border:rgba(255,255,255,.10);--agent:#3987e5;--good:#0ca30c}
*{box-sizing:border-box}body{margin:0;background:var(--page);color:var(--ink);font:14px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1180px;margin:0 auto;padding:20px 16px 60px}h1{font-size:22px;margin:0}p{color:var(--ink2)}
.bar{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:12px 0}
button,select{font:inherit;padding:6px 12px;border-radius:8px;border:1px solid var(--border);background:var(--surface);color:var(--ink);cursor:pointer}
.grid{display:grid;grid-template-columns:minmax(0,1.3fr) minmax(0,1fr);gap:16px}
@media (max-width:820px){.grid{grid-template-columns:1fr}}
.card{background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:14px;min-width:0}
.turn{padding:8px 10px;border-left:3px solid var(--cust);margin:6px 0;border-radius:4px;background:var(--page)}
.turn.agent{border-left-color:var(--agent)}.turn .who{font-size:12px;color:var(--muted)}
.turn.stop{outline:2px solid var(--crit)}
.f{border:1px solid var(--border);border-radius:8px;padding:8px 10px;margin:8px 0}
.f .r{font-weight:600}.f .m{color:var(--ink2)}.f .reg{color:var(--muted);font-size:12px}
.pill{display:inline-block;font-size:11px;padding:0 8px;border-radius:99px;border:1px solid var(--border);color:var(--ink2);margin-left:6px}
.crit{border-left:4px solid var(--crit)}.unc{border-left:4px solid var(--warn)}
.stopbanner{display:none;background:var(--crit);color:#fff;padding:10px 12px;border-radius:8px;font-weight:600}
.empty{color:var(--muted)}
</style></head><body><main>
<h1>VoiceGuard live replay</h1>
<p>Each turn is audited the moment it arrives (Tier 0 rules + Tier 1 classifier, using only the turns so far).
Findings appear when they become provable. <b>Red = critical</b>: the point where a production system would stop
or hand over the call. The LLM judge (Tier 2) runs post-call on the full transcript; its decisions are in the
lower lane. Status markers carry text, never color alone.</p>
<div class="bar"><select id="pick" aria-label="choose a call"></select>
<button id="step">Next turn ▶</button><button id="play">Play</button><button id="reset">Reset</button>
<span id="pos" class="pill"></span></div>
<div id="stop" class="stopbanner" role="alert"></div>
<div class="grid"><section class="card" aria-label="transcript"><b>Transcript</b><div id="turns"></div></section>
<section class="card" aria-label="findings"><b>Real-time findings</b><div id="finds"><p class="empty">No findings yet.</p></div>
<hr style="border:0;border-top:1px solid var(--grid)"><b>Post-call LLM judge (Tier 2)</b><div id="post" class="empty">Revealed at the end of the call.</div></section></div>
<script id="data" type="application/json">__DATA__</script>
<script>
const DATA = JSON.parse(document.getElementById('data').textContent);
const $ = (id) => document.getElementById(id);
let ci = 0, k = 0, timer = null;
function esc(s){return String(s ?? '').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));}
DATA.forEach((c,i)=>{const o=document.createElement('option');o.value=i;o.textContent=`${c.call_id} · ${c.use_case} · final ${c.final_status}`;$('pick').appendChild(o);});
function render(){
  const c = DATA[ci];
  $('pos').textContent = `turn ${k} / ${c.steps.length}`;
  $('turns').innerHTML = c.steps.slice(0,k).map((s,i)=>`<div class="turn ${s.speaker}${c.stop_at===i?' stop':''}">
    <div class="who">turn ${s.turn} · ${esc(s.speaker)}${c.stop_at===i?' · STOP POINT':''}</div>${esc(s.text)}</div>`).join('') || '<p class="empty">Press "Next turn".</p>';
  const fs = c.steps.slice(0,k).flatMap((s)=>s.new.map(f=>({...f,turn:s.turn})));
  $('finds').innerHTML = fs.length ? fs.map(f=>`<div class="f ${f.uncertain?'unc':(f.severity==='critical'?'crit':'')}">
    <span class="r">${esc(f.rule)}</span><span class="pill">${f.uncertain?'NEEDS REVIEW':'CONFIRMED'}</span>
    <span class="pill">tier: ${esc(f.source)}</span><span class="pill">confidence ${f.confidence}</span><span class="pill">${esc(f.severity)}</span>
    <div class="m">turn ${f.turn}: ${esc(f.message)}</div><div class="reg">source: ${esc(f.regulation)}</div></div>`).join('')
    : '<p class="empty">No findings yet.</p>';
  const stopped = c.stop_at !== null && k > c.stop_at;
  $('stop').style.display = stopped ? 'block' : 'none';
  if (stopped) $('stop').textContent = `STOP at turn ${c.steps[c.stop_at].turn}: first confirmed critical finding. A production system would cut or hand over the call here.`;
  if (k === c.steps.length) {
    $('post').innerHTML = c.postcall.length ? c.postcall.map(a=>`<div class="f ${a.outcome==='confirmed'?'crit':''}">
      <span class="r">${esc(a.rule)}</span><span class="pill">${esc(a.outcome.toUpperCase())}</span><span class="pill">source: ${esc(a.source)}</span>
      <span class="pill">${esc(a.model ?? 'no model (mock)')}</span>${a.turn!=null&&a.turn>=0?`<div class="m">turn ${a.turn}: “${esc(a.quote)}”</div>`:''}
      <div class="reg">${esc(a.reason ?? '')}</div></div>`).join('') : '<p class="empty">No rule needed the LLM judge for this call.</p>';
  } else { $('post').innerHTML = '<span class="empty">Revealed at the end of the call.</span>'; }
}
function step(){ if (k < DATA[ci].steps.length){k++; render();} else stop(); }
function stop(){ clearInterval(timer); timer=null; $('play').textContent='Play'; }
$('step').onclick = step;
$('play').onclick = ()=>{ if(timer){stop();return;} $('play').textContent='Pause'; timer=setInterval(step, 1200); };
$('reset').onclick = ()=>{ stop(); k=0; render(); };
$('pick').onchange = (e)=>{ stop(); ci=+e.target.value; k=0; render(); };
render();
</script></main></body></html>"""
