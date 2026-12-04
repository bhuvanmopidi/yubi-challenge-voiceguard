"""Tier 0 audit engine: monitors per rule kind + fail-closed verdict aggregation."""

from voiceguard.engine.engine import Engine, aggregate_status

__all__ = ["Engine", "aggregate_status"]
