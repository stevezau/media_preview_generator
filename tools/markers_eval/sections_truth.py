"""Turn the labelled contact sheets and strips of a sections sample into the sections truth file.

A sheet's labels say which of Plex's sections are credits and whether a scene plays in each gap; a strip's label places
the first credit card. :func:`build_truth` combines them. Anything the labels can't settle goes on the review list
instead of into the truth, to be labelled by hand (``sections-truth`` writes both).
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from .sections_sample import Section, read_sample

# Two of Plex's credits sections closer than this are one section unless a scene was seen between them: the sheet shows
# no gap tile for them.
JOIN_WITHOUT_TILE_MS = 2_000
CONTINUES = frozenset({"credits", "black"})


@dataclass(frozen=True)
class Labels:
    """One file's labels: the sheet's (per Plex section, per gap tile, around the app's start) and the strip's."""

    sections: tuple[str, ...]
    gaps: tuple[str, ...]
    app_after: str
    first_credit: str
    note: str


def parse_hms(text: str) -> float:
    """Seconds for ``h:mm:ss`` (or ``m:ss``)."""
    seconds = 0.0
    for part in text.strip().split(":"):
        seconds = seconds * 60 + float(part)
    return seconds


def _gap_after(sections: Sequence[Section], app_ms: int) -> list[bool]:
    """Per Plex section, whether its sheet has a gap tile after it (``sections_sample.shots_for``'s rule)."""
    out = []
    for n, (_start, end) in enumerate(sections):
        following = sections[n + 1][0] if n + 1 < len(sections) else app_ms
        out.append(end is not None and following > end)
    return out


def build_truth(
    duration_ms: int, sections: Sequence[Section], app_ms: int, labels: Labels
) -> tuple[list[tuple[float, float | None]] | None, str]:
    """One file's credits sections from its labels, or None with why when the labels can't settle them.

    Plex's sections labelled credits (or mixed) are kept, joined across gaps where no scene was seen. The first one
    starts at the strip's first credit card. A credits start outside every kept section, a credits start before the
    strip, a mixed section after the first, or credits at the app's start after the last kept section all need a
    person.

    Args:
        duration_ms: The file's length.
        sections: Plex's sections in ms, the last one possibly open-ended.
        app_ms: Where the app starts the credits.
        labels: The file's labels.

    Returns:
        ``(sections in seconds, "")`` or ``(None, reason)``.
    """
    if len(labels.sections) != len(sections):
        return None, "sheet labels don't match Plex's sections"
    has_gap = _gap_after(sections, app_ms)
    gap_labels = iter(labels.gaps)
    gap_after = [next(gap_labels, "scene") if gap else "" for gap in has_gap]
    starts: list[int] = []
    ends: list[int | None] = []
    joinable = False
    for n, ((start, end), kind) in enumerate(zip(sections, labels.sections, strict=True)):
        if kind == "story":
            joinable = False
            continue
        if kind == "mixed" and starts:
            return None, f"Plex section {n + 1} is mixed"
        if starts and joinable:
            ends[-1] = end
        else:
            starts.append(start)
            ends.append(end)
        joinable = gap_after[n] in CONTINUES or not has_gap[n]
    if labels.first_credit in ("before", "none"):
        return None, f"strip says {labels.first_credit}"
    first_ms = int(parse_hms(labels.first_credit) * 1000)
    if not starts:
        if labels.app_after == "credits" and first_ms <= app_ms:
            return [(first_ms / 1000, None)], ""
        return None, "no section labelled credits"
    holding = next(
        (i for i, (start, end) in enumerate(zip(starts, ends, strict=True))
         if start - 10_000 <= first_ms and (end is None or first_ms < end)),
        None,
    )  # fmt: skip
    if holding is None:
        if first_ms >= starts[0]:
            return None, "the first credit card is outside Plex's credits sections"
        holding = 0
    starts, ends = starts[holding:], ends[holding:]
    starts[0] = first_ms
    if ends[-1] is not None and labels.app_after == "credits" and app_ms > ends[-1]:
        return None, "credits at the app's start after Plex's last credits section"
    out: list[tuple[float, float | None]] = []
    for start, end in zip(starts, ends, strict=True):
        open_ended = end is None or end >= duration_ms - JOIN_WITHOUT_TILE_MS
        out.append((start / 1000, None if open_ended else end / 1000))
    return out, ""


def read_labels(label_dir: Path) -> dict[str, Labels]:
    """Every sheet's and strip's labels in ``label_dir`` (``part-*.jsonl`` and ``strips-*.jsonl``), by sheet number."""
    sheets: dict[str, dict] = {}
    strips: dict[str, dict] = {}
    for path in sorted(label_dir.glob("part-*.jsonl")):
        for line in path.read_text().splitlines():
            if line.strip():
                row = json.loads(line)
                sheets[str(int(row["sheet"]))] = row
    for path in sorted(label_dir.glob("strips-*.jsonl")):
        for line in path.read_text().splitlines():
            if line.strip():
                row = json.loads(line)
                strips[str(int(row["sheet"]))] = row
    return {
        n: Labels(
            tuple(sheet["sections"]),
            tuple(sheet.get("gaps", ())),
            sheet.get("app_after", ""),
            strips[n]["first_credit"],
            f"{sheet.get('note', '')} | {strips[n].get('note', '')}",
        )
        for n, sheet in sheets.items()
        if n in strips
    }


def truth_from_labels(
    sample: Path, labels: Mapping[str, Labels], manual: Mapping[str, dict]
) -> tuple[dict[str, dict], list[str]]:
    """The truth file's entries and the review list (``"NN: reason"``) for a sample.

    Args:
        sample: The sample TSV (its line order numbers the sheets).
        labels: The labels by sheet number.
        manual: Entries settled by hand, by sheet number (``{"sections": [[s, e|null], ...], "note": ...}``): they
            replace whatever the labels give.

    Returns:
        ``(truth by path, review list)``.
    """
    halves = {}
    for line in sample.read_text().splitlines():
        cols = line.split("\t")
        halves[cols[-1]] = (cols[1] if len(cols) >= 8 else "dev", cols[-6] == "1")
    truth: dict[str, dict] = {}
    review: list[str] = []
    for n, (duration_ms, sections, app_ms, _by, path) in enumerate(read_sample(sample), 1):
        key = str(n)
        half, is_movie = halves[path]
        base = {"half": half, "kind": "movie" if is_movie else "episode", "sheet": n}
        if key in manual:
            truth[path] = {**base, "sections": manual[key]["sections"], "note": manual[key].get("note", "by hand")}
            continue
        if key not in labels:
            review.append(f"{n:02d}: not labelled")
            continue
        found, why = build_truth(duration_ms, sections, app_ms, labels[key])
        if found is None:
            review.append(f"{n:02d}: {why}")
            continue
        truth[path] = {**base, "sections": [list(s) for s in found], "note": labels[key].note}
    return truth, review


def cmd_sections_truth(args) -> int:
    """``sections-truth``: write the truth file from a labelled sample, and list what needs labelling by hand."""
    manual_path = Path(args.labels) / "manual.json"
    manual = json.loads(manual_path.read_text()) if manual_path.exists() else {}
    truth, review = truth_from_labels(Path(args.sample), read_labels(Path(args.labels)), manual)
    Path(args.out).write_text(json.dumps(truth, indent=1) + "\n")
    print(f"{len(truth)} files in the truth, {len(review)} to settle by hand")
    for line in review:
        print(line)
    return 0
