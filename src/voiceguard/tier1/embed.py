"""Static sentence embeddings from the vendored ``potion-base-8M`` model (model2vec format).

How a static embedding model works:
* the tokenizer splits text into sub-word tokens (WordPiece, BGE vocabulary);
* the model is a matrix with one 256-d vector per token, distilled from a sentence
  transformer (bge-base) with PCA + Zipf weighting already baked in;
* a sentence vector is the **mean** of its token vectors, L2-normalised.

No neural network runs at inference time: it's a matrix lookup and an average, so it
needs no torch or ONNX and encodes about 10^4-10^5 sentences/s on one CPU core. The cost:
word order is mostly ignored ("not guaranteed" ≈ "guaranteed not"), which is why
negation-sensitive rules keep the lexical negation guard (see classifier.py).

Integrity: every vendored file is checked against MODEL_MANIFEST.json (sha256) at load time;
a mismatch raises, and the engine fails closed for semantic rules.
"""

from __future__ import annotations

import hashlib
import json
from functools import cache
from pathlib import Path

import numpy as np
from safetensors.numpy import load_file
from tokenizers import Tokenizer

MODELS_DIR = Path(__file__).resolve().parents[3] / "models"
DEFAULT_MODEL = "potion-base-8M"


class ModelIntegrityError(RuntimeError):
    pass


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class StaticEmbedder:
    def __init__(self, model_dir: Path):
        manifest = json.loads((model_dir / "MODEL_MANIFEST.json").read_text(encoding="utf-8"))
        for name, expected in manifest["sha256"].items():
            actual = _sha256(model_dir / name)
            if actual != expected:
                raise ModelIntegrityError(f"{name}: sha256 {actual[:12]} != pinned {expected[:12]}")
        self.name = manifest["name"]
        self.revision = manifest["revision"]
        self.tokenizer = Tokenizer.from_file(str(model_dir / "tokenizer.json"))
        self.tokenizer.no_padding()
        self.tokenizer.no_truncation()
        self.matrix: np.ndarray = load_file(str(model_dir / "model.safetensors"))["embeddings"]
        self.dim = int(self.matrix.shape[1])
        self._unk = self.tokenizer.token_to_id("[UNK]")

    def encode(self, texts: list[str]) -> np.ndarray:
        out = np.zeros((len(texts), self.dim), dtype=np.float32)
        for i, enc in enumerate(self.tokenizer.encode_batch(texts, add_special_tokens=False)):
            ids = [t for t in enc.ids if t != self._unk]
            if ids:
                v = self.matrix[ids].mean(axis=0)
                n = float(np.linalg.norm(v))
                out[i] = v / n if n > 0 else v
        return out


@cache
def load_embedder(name: str = DEFAULT_MODEL) -> StaticEmbedder:
    return StaticEmbedder(MODELS_DIR / name)
