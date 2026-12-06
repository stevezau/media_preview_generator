"""Credits judged by section: every credits section of a file against the truth's sections.

The truth is local-only (``$MARKERS_EVAL_EVIDENCE/credits/sections_truth.json``, real paths)::

    {"/media/Film (2014).mkv": {"sections": [[7584.7, 7694.7], [8142.7, null]], "half": "dev", "kind": "movie",
                                "note": "post-credits scene"}}

Times are seconds; a ``null`` end runs to the end of the file; sections are sorted and don't overlap.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .credits import judge_credits

Span = tuple[float, float | None]

HALVES = frozenset({"dev", "held"})
FOUND_OVERLAP_S = 10.0
STORY_TOLERANCE_S = 5.0
_EPS = 1e-6


@dataclass(frozen=True)
class SectionsTruth:
    """One file's truth: its credits sections, the half of the set it belongs to, its kind and a note, and a film's
    original-language title when its server gives one (``original_title``, for the end title card)."""

    sections: tuple[Span, ...]
    half: str
    kind: str
    note: str
    original_title: str = ""


@dataclass(frozen=True)
class SectionsVerdict:
    """One file judged.

    Attributes:
        start: ``judge_credits`` on the first section's start (``useful``, ``wrong`` (early), ``late``, ``missed``).
        found: Truth sections a found span covers.
        missed: Truth sections no found span covers.
        story_sections: Found spans that lie mostly outside every truth section.
        story_s: Seconds of found spans outside every truth section (edge overlaps under the tolerance ignored).
    """

    start: str
    found: int
    missed: int
    story_sections: int
    story_s: float


def _problem(path: str, sections: Sequence[Span]) -> str | None:
    if not sections:
        return f"{path}: no sections"
    previous_end: float | None = 0.0
    for index, (start, end) in enumerate(sections):
        if previous_end is None or start < previous_end:
            return f"{path}: sections are unsorted or overlap at section {index + 1}"
        if end is not None and end <= start:
            return f"{path}: section {index + 1} ends before it starts"
        previous_end = end
    return None


def load_sections_truth(path: str) -> dict[str, SectionsTruth]:
    """Read a sections truth file.

    Args:
        path: The JSON file.

    Returns:
        The truth by media file path.

    Raises:
        ValueError: A file has no sections, unsorted or overlapping ones, or a ``half`` other than dev or held.
    """
    out: dict[str, SectionsTruth] = {}
    for media, entry in json.loads(Path(path).read_text()).items():
        sections = tuple((float(s), None if e is None else float(e)) for s, e in entry["sections"])
        problem = _problem(media, sections)
        if problem:
            raise ValueError(problem)
        if entry["half"] not in HALVES:
            raise ValueError(f"{media}: half must be one of {sorted(HALVES)}, not {entry['half']!r}")
        out[media] = SectionsTruth(
            sections, entry["half"], entry.get("kind", ""), entry.get("note", ""), entry.get("original_title") or ""
        )
    return out


def _closed(spans: Sequence[Span], duration_s: float) -> list[tuple[float, float]]:
    return [(start, duration_s if end is None else end) for start, end in spans]


def _overlap(a: tuple[float, float], b: tuple[float, float]) -> float:
    return max(0.0, min(a[1], b[1]) - max(a[0], b[0]))


def _outside(span: tuple[float, float], truth: list[tuple[float, float]]) -> list[tuple[float, float]]:
    pieces, at = [], span[0]
    for start, end in truth:
        if end <= at or start >= span[1]:
            continue
        if start > at:
            pieces.append((at, start))
        at = max(at, end)
    if at < span[1]:
        pieces.append((at, span[1]))
    return pieces


def _story_s(found: list[tuple[float, float]], truth: list[tuple[float, float]]) -> float:
    total = 0.0
    for span in found:
        for start, end in _outside(span, truth):
            touches_truth = any(abs(start - t_end) < _EPS or abs(end - t_start) < _EPS for t_start, t_end in truth)
            if touches_truth and end - start < STORY_TOLERANCE_S:
                continue
            total += end - start
    return total


def judge_sections(found: Sequence[Span], truth: Sequence[Span], duration_s: float) -> SectionsVerdict:
    """Judge a file's found sections against its truth.

    Args:
        found: The sections an answer holds, sorted (an open end runs to the end of the file).
        truth: The truth's sections, sorted.
        duration_s: The file's length, for open ends.

    Returns:
        The verdict. A truth section is found when a found span overlaps it by at least 10 s or half its length,
        whichever is less. A found span is a story section when under half of it lies inside truth sections.
    """
    found_c, truth_c = _closed(found, duration_s), _closed(truth, duration_s)
    hit = sum(any(_overlap(f, t) >= min(FOUND_OVERLAP_S, (t[1] - t[0]) / 2) for f in found_c) for t in truth_c)
    story = sum(sum(_overlap(f, t) for t in truth_c) * 2 < f[1] - f[0] for f in found_c)
    start = judge_credits(found[0][0] if found else None, truth[0][0])
    return SectionsVerdict(start, hit, len(truth_c) - hit, story, _story_s(found_c, truth_c))


def sections_gate(app: Sequence[SectionsVerdict], plex: Sequence[SectionsVerdict]) -> dict[str, bool]:
    """The held-out gate, with no tolerance: the app does at least what Plex does.

    Args:
        app: The app's verdicts, one per file.
        plex: Plex's verdicts for the same files.

    Returns:
        ``useful_starts`` (app useful starts at least Plex's), ``story_files`` (files with a story section: app at
        most Plex), ``sections_found`` (total found: app at least Plex).
    """
    return {
        "useful_starts": sum(v.start == "useful" for v in app) >= sum(v.start == "useful" for v in plex),
        "story_files": sum(v.story_sections > 0 for v in app) <= sum(v.story_sections > 0 for v in plex),
        "sections_found": sum(v.found for v in app) >= sum(v.found for v in plex),
    }
