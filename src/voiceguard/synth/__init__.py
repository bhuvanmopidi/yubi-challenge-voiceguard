"""Synthetic call generator with ground-truth labels, for evaluation only.

The audit pipeline never imports this package. Labels are written to separate files.
"""

from voiceguard.synth.dataset import SPLITS, generate_call, generate_split, write_dataset

__all__ = ["SPLITS", "generate_call", "generate_split", "write_dataset"]
