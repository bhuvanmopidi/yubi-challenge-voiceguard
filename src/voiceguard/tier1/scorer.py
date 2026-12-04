"""Per-call Tier 1 scoring shared by all monitors (features computed once per speaker per call).

Fail-closed: if the classifier was configured but couldn't be loaded, every call to
``band`` raises, so the engine marks dependent rules as ``error`` and the call can't PASS.
"""

from __future__ import annotations

from pathlib import Path

from voiceguard.schemas import Call
from voiceguard.tier1.classifier import HEADS, TurnClassifier, load_classifier


class Tier1Unavailable(RuntimeError):
    pass


class Tier1Scorer:
    def __init__(self, model_dir: str | Path):
        self.model_dir = Path(model_dir)
        self.error: str | None = None
        self.clf: TurnClassifier | None = None
        self.sha256 = "unavailable"
        try:
            self.clf = load_classifier(self.model_dir)
            import json

            manifest = json.loads((self.model_dir / "manifest.json").read_text("utf-8"))
            self.sha256 = manifest["sha256"]
        except Exception as exc:  # noqa: BLE001 - recorded, surfaced as rule errors
            self.error = f"{type(exc).__name__}: {exc}"
        self._call_key: int | None = None
        self._cache: dict[str, dict[int, float]] = {}

    def begin(self, call: Call) -> None:
        self._call_key, self._cache = id(call), {}
        self._call = call

    def _scores(self, head: str) -> dict[int, float]:
        if self.clf is None:
            raise Tier1Unavailable(self.error or "Tier 1 classifier not loaded")
        if head not in self._cache:
            spk = HEADS[head][0]
            same = [h for h, (s, _) in HEADS.items() if s == spk]
            turns = [t for t in self._call.turns if t.speaker.value == spk]
            probs = self.clf.score_many([t.text for t in turns], same)
            for h in same:
                self._cache[h] = {t.turn_id: float(p) for t, p in zip(turns, probs[h], strict=True)}
        return self._cache[head]

    def band(self, head: str, turn_id: int) -> tuple[str, float]:
        """('confirm' | 'review' | 'clean', calibrated probability) for one turn."""
        p = self._scores(head).get(turn_id, 0.0)
        assert self.clf is not None
        return self.clf.heads[head].band(p), p
