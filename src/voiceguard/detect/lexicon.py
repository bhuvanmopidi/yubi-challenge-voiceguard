"""Compiled lexicon: named groups of regexes matched against normalised text."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from voiceguard.detect.normalize import normalize, vocabulary_from_patterns


@dataclass(frozen=True)
class PatternSet:
    name: str
    patterns: tuple[re.Pattern[str], ...]
    negations: tuple[re.Pattern[str], ...] = ()

    def search(self, norm_text: str) -> re.Match[str] | None:
        """First match, unless a negation pattern also matches the same text."""
        if any(n.search(norm_text) for n in self.negations):
            return None
        for p in self.patterns:
            m = p.search(norm_text)
            if m:
                return m
        return None


class Lexicon:
    def __init__(self, data: dict[str, Any]):
        self.version: str = data.get("version", "none")
        self.statements = {k: self._compile(k, v) for k, v in data.get("statements", {}).items()}
        self.triggers = {k: self._compile(k, v) for k, v in data.get("triggers", {}).items()}
        self.semantic = {
            k: self._compile(k, v["patterns"], v.get("negations", []))
            for k, v in data.get("semantic_baseline", {}).items()
        }
        sources = [
            p.pattern
            for group in (self.statements, self.triggers, self.semantic)
            for ps in group.values()
            for p in (*ps.patterns, *ps.negations)
        ]
        self.vocab = vocabulary_from_patterns(sources)

    @staticmethod
    def _compile(name: str, patterns: list[str], negations: list[str] | None = None) -> PatternSet:
        return PatternSet(
            name,
            tuple(re.compile(p) for p in patterns),
            tuple(re.compile(n) for n in (negations or [])),
        )

    def norm(self, text: str) -> str:
        return normalize(text, self.vocab)
