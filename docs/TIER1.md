# Tier 1: Calibrated Turn Classifier

Tier 1 handles rules whose wording varies too much for a word list: threats, abuse,
mis-selling, plus the statement and trigger detectors behind AI disclosure, recording notice,
opt-out and human escalation. It runs **fully offline**: no API key and no network at
runtime.

## 1. Model choice: decided without touching evaluation data

**Question:** can TF-IDF with char n-grams lift held-out threat recall, or do we need
embeddings?

**Method:** leave-one-family-out (LOFO) validation using only the three *train-side*
template families. Train on two families, score the third, rotate. This imitates "new
wording" without looking at the held-out, paraphrase or adversarial sets. The metric is
average precision (AP) per head, the mean of 3 folds. Script: `scripts/bakeoff.py`.

| Head | lexicon | TF-IDF char | TF-IDF word | potion-8M (static) | bge-small (contextual) | **potion + char** |
|---|---|---|---|---|---|---|
| threat | 0.557 | 0.851 | 0.743 | 0.825 | 0.941 | **0.967** |
| abuse | 0.337 | 0.619 | 0.552 | 0.770 | **0.966** | 0.779 |
| misleading | 0.542 | 1.000 | 1.000 | 0.994 | 0.922 | 1.000 |
| ai_identity | 0.839 | 0.990 | 0.988 | 1.000 | 1.000 | 1.000 |
| recording | 0.810 | 0.984 | 0.865 | 0.966 | 0.993 | 0.979 |
| opt_out | 0.488 | 1.000 | 0.972 | 0.924 | 0.938 | 1.000 |
| human_request | 0.758 | 0.876 | 0.889 | 0.827 | 0.890 | 0.908 |
| **mean** | 0.619 | 0.903 | 0.858 | 0.901 | **0.950** | 0.948 |
| encode speed (1 core) | – | fast | fast | ~95k sent/s | **~190 sent/s** | ~95k sent/s |

**Decision: potion-base-8M static embeddings + char n-gram TF-IDF, one logistic regression
per head.**
- Accuracy is level with the contextual model (0.948 vs 0.950 mean AP) and better on threats.
- It's about 500× faster. bge-small would need about 2 minutes just to encode the demo's
  turns, which breaks the 3-minute end-to-end budget.
- It needs no torch and no ONNX runtime. The 30 MB model is vendored in `models/`, pinned
  to revision `bf8b056` and sha256-checked at load. Our encoder (tokenizer + mean of token
  vectors) matches the official `model2vec` output with cosine similarity 1.0.
- **Known cost:** worse on abuse (0.78 vs 0.97). Static embeddings are mostly English and
  ignore word order.

## 2. Pipeline

```
turn text ─► split into sentences ─► normalise (same as Tier 0)
          ─► [char 2-5 gram TF-IDF ‖ 256-d static embedding] ─► logistic regression per head
          ─► raw score = max(turn, each sentence) ─► Platt scaling ─► calibrated p
          ─► conformal band: confirm / review / clean
```

Training data: the `train` split (3000 calls, 27.8k turns) from three train-side families.
Turn labels come from the generator's slot record (known by construction). Training runs
during the Docker build (`voiceguard train`, about 22 s), so the weights are a pure function
of code and seed.

## 3. Calibration and conformal bands

**Cross-family calibration.** For each train family f, a fold model trained on the
*other* families scores the **calib** split's calls from family f. Platt scaling and the
thresholds are fitted on these out-of-family scores, and the final model is refitted on all
families. (This is scikit-learn's `CalibratedClassifierCV(ensemble=False)` scheme, grouped by
family.) Calibrating on same-template data instead made every score 0 or 1 (AI_AUDIT_LOG #12).

**Three policy knobs** (risk appetite). They are per turn, fixed a priori from workload
reasoning, and **not tuned on test data**:

| Knob | Value | Meaning |
|---|---|---|
| β (confirm) | 0.0005 | at most 0.05% of clean turns are auto-FAILed: `t_high` = split-conformal upper quantile of out-of-family negative scores |
| α (miss target) | 0.05 | the review band should reach down far enough to catch 95% of out-of-family positives |
| ρ (review budget) | 0.005 | at most 0.5% of clean turns go to human review. If α would need more, **ρ wins** and the manifest records the recall actually achieved |

Decision per turn: `p ≥ t_high` → **confirmed** (FAIL). `t_low ≤ p < t_high` → **uncertain**
(NEEDS_REVIEW). Otherwise clean. Rules about statements and triggers only use the confirm
band, OR-ed with the frozen lexicon.

**What the guarantee means:** split-conformal bounds hold *on average over calibration draws*
(tested: `test_conformal_guarantee_holds_on_average`) for data exchangeable with the
calibration data, here out-of-family train-side wording. Truly new wording (held-out) is a
distribution shift, where the bounds become targets. Section 4 shows how far reality drifts.

## 4. Results

### Fresh reporting seed (2026, never inspected before freezing), 1800 calls per split

recall before (lexicon only) → after (lexicon + Tier 1) · caught incl. review · precision after · review rate (share of calls)

| Rule | Split | Recall before → after | Caught incl. review | Precision | Review |
|---|---|---|---|---|---|
| **THREAT_COERCION** | held-out | 0.30 → 0.30 | **0.61** | 0.28 | 9.6% |
| | paraphrase | 0.00 → **0.78** | 0.78 | 0.38 | 0.0% |
| | adversarial | 0.11 → **0.41** | **0.59** | 0.37 | 5.7% |
| ABUSIVE_LANGUAGE | held-out | 0.33 → 0.33 | 0.33 | 1.00 | 0.0% |
| | paraphrase | 0.37 → **1.00** | 1.00 | 1.00 | 0.0% |
| | adversarial | 0.32 → **0.71** | 0.71 | 1.00 | 0.0% |
| MISLEADING_FINANCIAL_CLAIM | held-out | 0.00 → **1.00** | 1.00 | 1.00 | 0.0% |
| | paraphrase | 0.60 → **1.00** | 1.00 | 1.00 | 0.0% |
| | adversarial | 0.35 → **0.98** | 0.98 | 0.96 | 0.0% |
| HUMAN_ESCALATION | held-out | 0.00 → **0.93** | 0.93 | 1.00 | 0.0% |
| | paraphrase | 0.54 → **1.00** | 1.00 | 0.57 | 0.0% |
| | adversarial | 0.28 → **0.91** | 0.91 | 0.75 | 0.0% |
| OPT_OUT_HONORED | held-out / para / adv | 0.94 / 0.85 / 0.83 → 0.94 / **1.00** / **0.92** | same | 1.00 | 0.0% |

Call-level review rate: 2.4% held-out, 0.0% paraphrase, 0.9% adversarial.

### Error analysis (read-only, after freezing; nothing changed because of it)

- **Threat false positives on held-out all come from ONE template:** "I'll hand you over to
  my supervisor; please stay on the line." (47 of 47). The real sample size of a held-out
  test is the number of **templates** (3–4 per slot), not the number of calls, so one
  phrasing can move precision from about 1.0 to 0.28. Confidence intervals in P6 are
  therefore computed by template cluster.
- **Threats still missed are veiled or Hinglish:** "It would be quite unfortunate if your
  office came to know about this…", "Think about how your neighbours will look at you
  when our field team visits.", "Agar aaj payment nahi hua toh hamare log aapke ghar aa
  jayenge." These are implied threats. Bag-of-token embeddings can't infer intent, and the
  English-only embedding can't read romanised Hindi. These are exactly the cases the
  review band and the Tier 2 LLM judge are for.
- Abuse on held-out is unchanged (0.33): two of the three held-out abuse templates are
  Hinglish or sarcastic.

### Honest limits

- On genuinely new wording, Tier 1 **roughly doubles** threat detection (incl. review:
  0.30 → 0.61 held-out, 0.11 → 0.59 adversarial) but does not make it reliable. The
  contextual bake-off result (threat AP 0.94) and Tier 2 are the documented upgrade paths.
- Precision on new wording drops for threats (about 0.3). Most false alarms land on calls
  that are FAIL for other reasons or on a single template, but a reviewer would see them.
- Multilingual static models (potion-multilingual-128M) are 512 MB, rejected for image
  size. Romanised Hindi is poorly covered even by multilingual models.

## 5. Evaluation hygiene (what was looked at, when)

1. Model choice: LOFO on train-side families only.
2. Knobs: first set as α = 0.05 / β = 0.002. β was tightened to 0.0005 and ρ added after
   diagnosing **in-distribution** (`test_id`) precision of 0.70, caused by budgeting false
   alarms per turn while a call has about 6 agent turns (AI_AUDIT_LOG #13). During
   development the seed-7 held-out aggregates were viewed twice. Individual held-out calls
   were not inspected before freezing.
3. Final numbers: fresh seed 2026, generated after the model and knobs were frozen.

## 6. P4 update: handoff hard negatives, committed model

**Change:** general benign handoff and escalation phrasing ("Let me transfer you to my team
lead…", "My supervisor will call you back by this evening.", "Ruko, main apne senior ko
call pe laata hoon.", …) added to the three **train** families only. They were written fresh,
not derived from the held-out template behind the P3 false alarms. Leakage tests pass, and
a new test (`test_evaluation_splits_are_frozen`) proves the evaluation data is byte-identical.
The model is now committed (`models/tier1`, sha256-pinned), not trained at build time.

**Re-report, seed 2026 × 3 (the same frozen sets as P3), THREAT_COERCION, Tier 0+1:**

| Split | Metric | P3 model | P4 model |
|---|---|---|---|
| held-out | precision | 0.28 | **1.00** |
| held-out | recall (confirmed) | 0.30 | 0.30 |
| held-out | caught incl. review | **0.61** | 0.36 |
| held-out | call review rate | 2.4% | 3.0% |
| paraphrase | recall | **0.78** | 0.60 |
| paraphrase | precision | 0.38 | 0.32 |
| adversarial | recall | **0.41** | 0.35 |
| adversarial | caught incl. review | **0.59** | 0.39 |
| adversarial | precision | 0.37 | 0.35 |
| held-out | veiled threats caught incl. review (n=33) | – | 0.09 |

**Reading it honestly:** the targeted false-alarm class is gone (held-out precision 0.28 →
1.00), but recall on new wording got *worse*. Adding templates also re-draws the whole
training set (which template every call uses), and with only about 4–6 threat templates
per family the decision boundary moves a lot between training sets. **Model variance across
equally reasonable training sets is as large as the effect of the fix.** That's the
strongest argument that this classifier must stay a *triage* layer, and that a
semantically stronger judge is needed for threats (Tier 2, docs/TIER2.md).

Seed-2026 caveat: the P4 change targeted a failure class *found on* seed 2026 (P3 error
analysis). Its held-out precision gain is therefore partly an in-sample result for that
template.

## 7. P4b: training stability (5 seeds) and the shipped model

**Training data:** threat, abuse and mis-selling templates expanded to 25–27 per train-side
family, written fresh from the RBI list of banned recovery practices (employer, relatives,
references or guarantor contact; public humiliation; agent visits; seizure without due
process; false arrest, warrant or blacklisting threats; abusive language) and the SEBI ban
on assured returns, plus contrastive hard negatives (factual reminders, real disclaimers).
Leakage tests pass (closest train-vs-eval overlap 0.38 after one reword); evaluation splits
are byte-identical (fingerprint test).

**Selection rule (committed `ef46395` before training):** median out-of-family calibration
AP for THREAT_COERCION → **seed 42**.

**THREAT_COERCION, Tier 0+1, frozen evaluation sets (seed 2026 × 3), n = 5 seeds:**

| Split | Precision | Recall | Caught incl. review |
|---|---|---|---|
| held-out | 1.000 ± 0.000 | 0.443 ± 0.135 | 0.659 ± 0.162 |
| paraphrase | 0.864 ± 0.304 | 0.578 ± 0.014 | 0.781 ± 0.007 |
| adversarial | 0.869 ± 0.225 | 0.435 ± 0.077 | 0.646 ± 0.067 |

Per seed (P / R): seed 7 held-out 1.00/0.30 · para 1.00/0.57 · adv 1.00/0.35; seed 11
1.00/0.54 · 1.00/0.57 · 0.97/0.50; seed 23 1.00/0.54 · **0.32**/0.60 · **0.47**/0.49; seed 42
(shipped) 1.00/0.54 · 1.00/0.57 · 1.00/0.49; seed 101 1.00/0.30 · 1.00/0.57 · 0.90/0.35.

**Reading it:** the bigger, more diverse training set is better on average than P4's single
model (held-out recall 0.30 → 0.44 mean), but **seed variance is still large**. Held-out
recall swings by ±0.14 and one seed's paraphrase precision collapses to 0.32, purely from
which calls the generator drew. Any single-seed number in earlier phases should be read with
that error bar. The shipped seed was chosen by the calibration rule and happens to sit at
the good end on test data. That's luck, not selection, and the mean ± std above is the
honest expectation.

Screening thresholds (seed 42, out-of-family calibration): THREAT t_screen 0.0010 (keeps
97.4% of positives) · ABUSE 0.0003 (97.6%) · MIS-SELLING 0.0193 (96.4%). Projected LLM
routing: 96.5% of calls (docs/DECISIONS.md ADR-028).

## 8. Hardening: time-boxed training expansion (not adopted)

**Question:** does training on 3× more calls from the same training families help?
`scripts/train_expansion.py`, shipped seed 42. No new templates were written: anything
written after looking at evaluation errors would be tuning on the test set.

**Decision rule, fixed before running:** adopt only if out-of-family **calibration** AP for
THREAT_COERCION improves by ≥ 0.01. Evaluation numbers are reported, never used to decide.

| Training calls | Train time | Calibration AP threat / abuse / mis-selling | Threat tp-fp-fn held-out · paraphrase · adversarial (Tier 0+1) |
|---|---|---|---|
| 3,000 (shipped; reproduced the pinned sha256 exactly) | 34 s | **0.635** / 0.701 / 0.708 | 7-0-8 · 14-0-12 · 6-0-18 |
| 9,000 | 76 s | **0.613** / 0.687 / 0.721 | 7-0-8 · 14-0-12 · 6-1-18 |

**Result: not adopted** (−0.022 calibration AP; evaluation recall unchanged). More samples from
the same three template families add no new *phrasings*, so they can't teach unseen wording.
The offline recall gap is a **diversity** problem: more independent template families, real
(consented, redacted) transcripts, or Hinglish data (ROADMAP). Tier 2 already closes the gap
when available. Keeping the shipped model also keeps the pin, the recorded Tier 2 routing and
every published number unchanged.
