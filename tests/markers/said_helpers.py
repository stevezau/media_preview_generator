"""Decisions written by hand, with the ids their sentence stands for."""

from dataclasses import replace

from media_preview_generator.markers.decide_model import TypeDecision
from media_preview_generator.markers.store_rows import read_sentence


def said(*args, **kwargs) -> TypeDecision:
    """A :class:`TypeDecision` with the rule and notes a stored row with its reason would be read with."""
    decision = TypeDecision(*args, **kwargs)
    return replace(decision, **read_sentence(decision.reason)._asdict())
