"""Turn the labelled contact sheets and strips of a sections sample into the sections truth file.

A strip labels every frame around the first credits start (``C`` credits, ``S`` story, ``B`` black), so the sections
inside its window come from the frames themselves. After the window, the sheet's labels say which of Plex's sections
are credits and whether a scene plays in each gap. :func:`build_truth` combines the two. Anything the labels can't
settle goes on the review list instead of into the truth, to be labelled by hand (``sections-truth`` writes both).
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from .sections_sample import Section, read_sample, strip_times

# Story frames between credit frames lasting at least this long are a scene: the credits split there. Shorter story
# stretches are names over footage coming and going.
SCENE_S = 20.0
CONTINUES = frozenset({"credits", "black"})
Span = tuple[float, float | None]


@dataclass(frozen=True)
class Labels:
    """One file's labels: the sheet's (per Plex section, per gap tile) and the strip's letters (one per frame)."""

    sections: tuple[str, ...]
    gaps: tuple[str, ...]
    tiles: str
    note: str


def window_sections(times: Sequence[float], tiles: str, scene_s: float = SCENE_S) -> list[Span]:
    """The credits sections inside a strip's window, from its frame letters.

    A section starts on a ``C`` frame and runs to the frame after its last ``C``; black frames never split one; story
    frames split it when they last ``scene_s`` or more (measured from the first story frame to the next credit frame).
    A section still running at the last frame ends None (it carries on past the window).

    Args:
        times: The frames' times, in order.
        tiles: One letter per frame.
        scene_s: The shortest story stretch that splits the credits.

    Returns:
        The sections in order.
    """
    out: list[list[float | None]] = []
    open_at: float | None = None
    story_from: float | None = None
    for n, (t, letter) in enumerate(zip(times, tiles, strict=True)):
        if letter == "C":
            if open_at is None or (story_from is not None and t - story_from >= scene_s):
                out.append([t, None])
            open_at = t
            story_from = None
            following = times[n + 1] if n + 1 < len(times) else None
            out[-1][1] = following
        elif letter == "S" and open_at is not None and story_from is None:
            story_from = t
    if out and tiles.rstrip("B").endswith("C"):
        out[-1][1] = None
    return [(float(start), end) for start, end in out if start is not None]


def _gap_after(sections: Sequence[Section], app_ms: int) -> list[bool]:
    """Per Plex section, whether its sheet has a gap tile after it (``sections_sample.shots_for``'s rule)."""
    out = []
    for n, (_start, end) in enumerate(sections):
        following = sections[n + 1][0] if n + 1 < len(sections) else app_ms
        out.append(end is not None and following > end)
    return out


def plex_credits_after(
    sections: Sequence[Section], app_ms: int, labels: Labels, after_ms: int
) -> list[tuple[int, int | None]] | None:
    """Plex's sections labelled credits that end after ``after_ms``, joined across gaps without a scene; None when a
    mixed section is among them (the frames inside it need a person)."""
    if len(labels.sections) != len(sections):
        return None
    has_gap = _gap_after(sections, app_ms)
    gap_labels = iter(labels.gaps)
    gap_after = [next(gap_labels, "scene") if gap else "" for gap in has_gap]
    out: list[tuple[int, int | None]] = []
    joinable = False
    for n, ((start, end), kind) in enumerate(zip(sections, labels.sections, strict=True)):
        if kind == "story" or (end is not None and end <= after_ms):
            joinable = False
            continue
        if kind == "mixed" and start > after_ms:
            return None
        if out and joinable:
            out[-1] = (out[-1][0], end)
        else:
            out.append((start, end))
        joinable = gap_after[n] in CONTINUES or not has_gap[n]
    return out


def build_truth(
    duration_ms: int, sections: Sequence[Section], app_ms: int, labels: Labels
) -> tuple[list[Span] | None, str]:
    """One file's credits sections from its labels, or None with why when the labels can't settle them.

    Inside the strip's window the frames decide (:func:`window_sections`). A section still running at the window's end
    carries on through the Plex section it is in; Plex's credits sections after the window follow, split where the
    sheet saw a scene.

    Args:
        duration_ms: The file's length.
        sections: Plex's sections in ms, the last one possibly open-ended.
        app_ms: Where the app starts the credits.
        labels: The file's labels.

    Returns:
        ``(sections in seconds, "")`` or ``(None, reason)``.
    """
    times = strip_times(sections[0][0] / 1000, app_ms / 1000, duration_ms / 1000)
    if len(times) != len(labels.tiles):
        return None, f"strip has {len(times)} frames, labels {len(labels.tiles)}"
    if labels.tiles.startswith("C"):
        return None, "credits on the strip's first frame: they start before it"
    inside = window_sections(times, labels.tiles)
    window_end_ms = int(times[-1] * 1000)
    later = plex_credits_after(sections, app_ms, labels, window_end_ms)
    if later is None:
        return None, "a mixed Plex section after the strip"
    if not inside:
        return None, "no credits on the strip"
    out: list[Span] = list(inside[:-1])
    last_start, last_end = inside[-1]
    if last_end is None:
        # Carries on past the window: through the Plex credits section holding the window's end, if any.
        holding = next((p for p in later if p[0] <= window_end_ms + 2_000), None)
        if holding is not None:
            later.remove(holding)
            last_end = None if holding[1] is None else holding[1] / 1000
        elif any(start > window_end_ms for start, _end in later):
            return None, "credits run past the strip into a gap before Plex's next section"
    out.append((last_start, last_end))
    out += [(start / 1000, None if end is None else end / 1000) for start, end in later if start > window_end_ms]
    if out[-1][1] is not None and out[-1][1] * 1000 >= duration_ms - 2_000:
        out[-1] = (out[-1][0], None)
    return out, ""


def read_labels(label_dir: Path) -> dict[str, Labels]:
    """Every sheet's and strip's labels in ``label_dir`` (``part-*.jsonl`` and ``strips-*.jsonl``), by sheet number."""
    sheets: dict[str, dict] = {}
    strips: dict[str, dict] = {}
    for pattern, into in (("part-*.jsonl", sheets), ("strips-*.jsonl", strips)):
        for path in sorted(label_dir.glob(pattern)):
            for line in path.read_text().splitlines():
                if line.strip():
                    row = json.loads(line)
                    into[str(int(row["sheet"]))] = row
    return {
        n: Labels(
            tuple(sheet["sections"]),
            tuple(sheet.get("gaps", ())),
            strips[n]["tiles"].strip().upper(),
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
