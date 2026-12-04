"""Tier 1 model bake-off (P3). Leave-one-family-out on TRAIN-side families only.

No held-out / paraphrase / adversarial data is used, so the model choice can't leak test data.
Reproduce (extra tools are installed only for this script, not in the product):

    uv run --with scikit-learn==1.9.1 --with fastembed==0.9.1 python scripts/bakeoff.py --bge

Result recorded in docs/TIER1.md (mean average precision over 3 family folds).
"""

import sys

import numpy as np
from scipy.sparse import csr_matrix, hstack
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score

from voiceguard.detect.lexicon import Lexicon
from voiceguard.policy import load_policy_pack
from voiceguard.synth import generate_split
from voiceguard.tier1.classifier import HEADS
from voiceguard.tier1.embed import load_embedder

lex = Lexicon(load_policy_pack().lexicon_data)
rows = [
    (lab["family"], t["speaker"], lex.norm(t["text"]), set(lab["turn_slots"][str(t["turn_id"])]))
    for call, lab in generate_split("train", 3000, 7)
    for t in call["turns"]
]
texts = [r[2] for r in rows]
feats = {"potion8M": load_embedder().encode(texts)}
if "--bge" in sys.argv:
    from fastembed import TextEmbedding

    feats["bge-small"] = np.array(list(TextEmbedding("BAAI/bge-small-en-v1.5").embed(texts)))


def lexicon_scores(head, idx):
    pats = {**lex.semantic, **lex.statements, **lex.triggers}[head]
    return np.array([float(bool(pats.search(rows[i][2]))) for i in idx])


def fit_score(name, idx_tr, idx_te, y_tr):
    lr = LogisticRegression(C=4, class_weight="balanced", max_iter=3000)
    if name.startswith("tfidf") or name == "potion+char":
        vec = TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 5), min_df=2)
        xtr = vec.fit_transform([texts[i] for i in idx_tr])
        xte = vec.transform([texts[i] for i in idx_te])
        if name == "potion+char":
            e = feats["potion8M"]
            xtr = hstack([xtr, csr_matrix(e[idx_tr])]).tocsr()
            xte = hstack([xte, csr_matrix(e[idx_te])]).tocsr()
        return lr.fit(xtr, y_tr).predict_proba(xte)[:, 1]
    return lr.fit(feats[name][idx_tr], y_tr).predict_proba(feats[name][idx_te])[:, 1]


names = ["lexicon", "tfidf-char", *feats, "potion+char"]
fams = sorted({r[0] for r in rows})
print(f"{'head':28s}" + "".join(f"{n:>14s}" for n in names))
means = {n: [] for n in names}
for head, (spk, slots) in HEADS.items():
    idx = np.array([i for i, r in enumerate(rows) if r[1] == spk])
    y = np.array([bool(rows[i][3] & slots) for i in idx])
    fam = np.array([rows[i][0] for i in idx])
    line = f"{head:28s}"
    for n in names:
        aps = []
        for f in fams:
            tr, te = idx[fam != f], idx[fam == f]
            s = lexicon_scores(head, te) if n == "lexicon" else fit_score(n, tr, te, y[fam != f])
            aps.append(average_precision_score(y[fam == f], s))
        means[n].append(np.mean(aps))
        line += f"{np.mean(aps):14.3f}"
    print(line)
print(f"{'MEAN':28s}" + "".join(f"{np.mean(means[n]):14.3f}" for n in names))
