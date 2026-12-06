"""``credits-sections``: Plex's, the credits reader's and the app's credits sections on the sections truth set.

Rows: ``plex`` (every Plex credits marker), ``text`` (the reader's sections, or its one answer), ``high`` and
``medium`` (what the pipeline publishes at that level with the reader and Plex's markers). The held-out half is the
gate; the dev half is for tuning and never gates. Details hold file paths and stay local.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol

import numpy as np

from media_preview_generator.markers.credits.detector import CREDITS_TEXT_VERSION
from media_preview_generator.markers.credits.frames import FRAME_H, FRAME_W
from media_preview_generator.markers.decide import episode_parts
from media_preview_generator.markers.models import MarkerType
from media_preview_generator.markers.probe import MediaProbe

from .cache import ProbeCache
from .credits import _name
from .credits_text import (
    CreditsTextCache,
    _decided,
    _detection_on,
    cached_read_text,
    decode_digest,
    on_disk,
    reader_candidates,
)
from .decode_cache import DecodeCache
from .plex import PlexMarker, credits_sections, load_baseline, server_candidates
from .sections import SectionsTruth, SectionsVerdict, Span, judge_sections, load_sections_truth, sections_gate

ROWS = ("plex", "text", "high", "medium")
GATED_ROWS = ("high", "medium")
KINDS = ("movie", "episode")


class SectionsReader(Protocol):
    """What the command needs of ``CreditsTextCache``."""

    def result(
        self,
        path: str,
        *,
        is_episode: bool,
        server_sections: Sequence[tuple[float, float | None]] = (),
        original_title: str | None = None,
    ) -> dict: ...


def _row_summary(verdicts: Sequence[SectionsVerdict]) -> dict[str, Any]:
    start = Counter(v.start for v in verdicts)
    return {
        "files": len(verdicts),
        "useful": start["useful"],
        "early": start["wrong"],
        "late": start["late"],
        "missed": start["missed"],
        "found": sum(v.found for v in verdicts),
        "missed_sections": sum(v.missed for v in verdicts),
        "story_files": sum(v.story_sections > 0 for v in verdicts),
        "story_s": round(sum(v.story_s for v in verdicts), 1),
    }


def _text_spans(result: Mapping[str, Any]) -> tuple[Span, ...]:
    if result.get("sections"):
        return tuple((float(row[0]), None if row[1] is None else float(row[1])) for row in result["sections"])
    start = result["start_s"]
    return () if start is None else ((float(start), result["end_s"]),)


def run_credits_sections(
    truth: Mapping[str, SectionsTruth],
    *,
    half: str,
    cache: SectionsReader,
    baseline: Mapping[str, list[PlexMarker]],
    probe: Callable[[str], MediaProbe],
) -> dict[str, Any]:
    """Judge every row on one half of the truth set.

    Args:
        truth: The sections truth by file path.
        half: ``dev`` or ``held``; only that half's files are read.
        cache: The credits reader (``CreditsTextCache``).
        baseline: Plex's markers by file path.
        probe: A file's duration.

    Returns:
        ``rows`` (``rows[row][kind]``: files, useful, early, late, missed, found, missed_sections, story_files,
        story_s), ``gate`` (``gate[kind][row]`` for high and medium against plex: check name to bool) and ``files``
        (one entry per file with its spans and verdict per row; holds paths, local-only).
    """
    verdicts: dict[str, dict[str, list[SectionsVerdict]]] = {row: {kind: [] for kind in KINDS} for row in ROWS}
    files = []
    for path, entry in truth.items():
        if entry.half != half:
            continue
        kind = "movie" if entry.kind == "movie" else "episode"
        duration_ms = probe(path).duration_ms or 0
        markers = baseline.get(path, [])
        result = cache.result(
            path,
            is_episode=kind == "episode",
            server_sections=credits_sections(markers),
            original_title=entry.original_title or None,
        )
        candidates = reader_candidates(result) + server_candidates(markers, MarkerType.CREDITS)
        spans: dict[str, tuple[Span, ...]] = {"plex": credits_sections(markers), "text": _text_spans(result)}
        reasons: dict[str, str] = {}
        for level in GATED_ROWS:
            parts = 1 if kind == "movie" else episode_parts(path)
            decided, _by, reasons[level] = _decided(candidates, duration_ms, kind == "movie", level, parts)
            spans[level] = decided
        detail: dict[str, Any] = {"file": path, "name": _name(path), "kind": kind, "half": half,
                                  "duration": duration_ms / 1000, "truth": entry.sections,
                                  "note": entry.note}  # fmt: skip
        for row in ROWS:
            verdict = judge_sections(spans[row], entry.sections, duration_ms / 1000)
            verdicts[row][kind].append(verdict)
            detail[row] = {"spans": spans[row], "verdict": verdict.__dict__, "reason": reasons.get(row)}
        files.append(detail)
    return {
        "half": half,
        "rows": {row: {kind: _row_summary(verdicts[row][kind]) for kind in KINDS} for row in ROWS},
        "gate": {
            kind: {row: sections_gate(verdicts[row][kind], verdicts["plex"][kind]) for row in GATED_ROWS}
            for kind in KINDS
        },
        "files": files,
    }


def gate_passed(summary: Mapping[str, Any]) -> bool:
    """Whether every gate check holds, for films and episodes, at High and Medium."""
    return all(all(checks.values()) for kind in summary["gate"].values() for checks in kind.values())


def exit_code(summary: Mapping[str, Any]) -> int:
    """1 when the held-out half fails a gate check; the dev half never gates."""
    return 1 if summary["half"] == "held" and not gate_passed(summary) else 0


def measure_credits_sections(
    *,
    truth_path: str,
    half: str,
    decode: str,
    gpu_device: str,
    cache_root: Path,
    ffmpeg: str,
    ffprobe: str,
    baseline_path: Path,
) -> dict[str, Any]:
    """Read the credits of one half of the truth set with the app's own reader and judge every row.

    Args:
        truth_path: The sections truth file (local-only).
        half: ``dev`` or ``held``.
        decode: ``gpu`` or ``cpu``.
        gpu_device: The GPU worker's device (``cuda:0``).
        cache_root: Where probes and reader answers are cached (never under /data*).
        ffmpeg: ffmpeg binary.
        ffprobe: ffprobe binary.
        baseline_path: Plex's markers.

    Returns:
        :func:`run_credits_sections`'s summary plus the reader's version, and ``gone``: the files no longer on disk
        (left out of every row).
    """
    everything = load_sections_truth(truth_path)
    truth = {path: entry for path, entry in everything.items() if on_disk(path)}
    probes = ProbeCache(cache_root, ffprobe=ffprobe)
    detection = _detection_on(decode, gpu_device)
    try:
        # One blank frame starts the helper and its self-test, so the decode cache knows which backend reads the boxes.
        detection.detect_boxes(np.zeros((1, FRAME_H, FRAME_W), dtype=np.uint8))
        decodes = DecodeCache(cache_root, digest=decode_digest(), backend=detection.backend)
        cache = CreditsTextCache(
            cache_root, ffmpeg=ffmpeg, decode=decode, gpu_device=gpu_device, detect_boxes=detection.detect_boxes,
            backend=detection.backend, probe=probes.probe, decodes=decodes,
            read_text=cached_read_text(detection.read_text, cache_root, detection.backend),
        )  # fmt: skip
        summary = run_credits_sections(
            truth, half=half, cache=cache, baseline=load_baseline(baseline_path), probe=probes.probe
        )
    finally:
        detection.close()
    summary["detector_version"] = CREDITS_TEXT_VERSION
    summary["gone"] = sorted(_name(path) for path in everything if path not in truth and everything[path].half == half)
    return summary
