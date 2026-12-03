"""The credits sections truth set: which files to label (``sections-sample``) and the contact sheets to label them from
(``sections-sheets``).

Sampling reads two copies of live databases, both opened read-only: Plex's ``com.plexapp.plugins.library.db`` and the
app's ``markers.db``. Plex's credits markers are ``taggings`` rows of the marker tag type; its last section is open
ended when ``extra_data`` says ``pv:final``. The sample TSV, one file per line (paths: local-only)::

    group  half  is_movie  duration_ms  plex_sections  app_start_ms  app_decided_by  path

``plex_sections`` is ``start_ms-end_ms`` joined by ``;`` (``start_ms-`` for a section that runs to the end).
"""

from __future__ import annotations

import os
import random
import sqlite3
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from .plex import MARKER_TAG_TYPE, _final

DEFAULT_SEED = 449
GROUP_SIZES = {
    "plex_earlier_long": 40,
    "plex_earlier_short": 25,
    "plex_several": 40,
    "agree": 25,
    "episodes_disagree": 20,
}
LONG_SECTION_S = 60.0
EARLIER_BY_S = 30.0
AGREE_WITHIN_S = 10.0
# The series of the old regression sets, whose truth files are gone: sampled first.
REGRESSION_SERIES = ("Accused (2020)", "I Survived a Serial Killer")
MAX_SHEET_SECTIONS = 8
SHEET_TILE = (384, 216)
SHEET_COLUMNS = 3

Section = tuple[int, int | None]

_PLEX_SQL = f"""
SELECT mp.file, mi.duration, md.metadata_type, t.time_offset, t.end_time_offset, t.extra_data
FROM media_parts mp
JOIN media_items mi ON mi.id = mp.media_item_id
JOIN metadata_items md ON md.id = mi.metadata_item_id
JOIN taggings t ON t.metadata_item_id = md.id
  AND t.tag_id IN (SELECT id FROM tags WHERE tag_type = {MARKER_TAG_TYPE}) AND t.text = 'credits'
ORDER BY mp.file, t.time_offset
"""
_APP_SQL = """
SELECT f.canonical_path, f.duration_ms, f.is_movie, m.start_ms, m.decided_by
FROM markers m JOIN files f ON f.id = m.file_id
WHERE m.type = 'credits' AND f.missing_since IS NULL
"""


@dataclass(frozen=True)
class SampleRow:
    """One file both sources have a credits answer for."""

    path: str
    duration_ms: int
    is_movie: bool
    plex: tuple[Section, ...]
    app_start_ms: int
    decided_by: str


@dataclass(frozen=True)
class Pick:
    """A sampled file: its group and the half of the truth set it goes to."""

    group: str
    half: str
    row: SampleRow


def open_read_only(path: str) -> sqlite3.Connection:
    """Open a database file so that nothing can be written to it.

    Args:
        path: The database copy.

    Returns:
        A read-only connection.
    """
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def read_rows(plex: sqlite3.Connection, app: sqlite3.Connection) -> list[SampleRow]:
    """Files with credits in both Plex's database and the app's.

    Args:
        plex: Plex's library database (read-only).
        app: The app's ``markers.db`` (read-only).

    Returns:
        One row per file, in path order. A file whose Plex duration is missing falls back to the app's.
    """
    sections: dict[str, list[Section]] = {}
    durations: dict[str, int] = {}
    for path, duration, _type, start, end, extra in plex.execute(_PLEX_SQL):
        sections.setdefault(path, []).append((int(start), None if _final(extra) else int(end)))
        durations[path] = int(duration or 0)
    rows = []
    for path, app_duration, is_movie, start_ms, decided_by in app.execute(_APP_SQL):
        if path in sections:
            rows.append(
                SampleRow(
                    path,
                    durations[path] or int(app_duration or 0),
                    bool(is_movie),
                    tuple(sorted(sections[path])),
                    int(start_ms),
                    decided_by or "",
                )  # fmt: skip
            )
    return sorted(rows, key=lambda r: r.path)


def _first_length_s(row: SampleRow) -> float:
    start, end = row.plex[0]
    return ((row.duration_ms if end is None else end) - start) / 1000


def _gap_s(row: SampleRow) -> float:
    """How much earlier than the app Plex's first section starts (negative: later)."""
    return (row.app_start_ms - row.plex[0][0]) / 1000


def _matches(group: str, row: SampleRow) -> bool:
    if group == "plex_earlier_long":
        return _gap_s(row) > EARLIER_BY_S and _first_length_s(row) >= LONG_SECTION_S
    if group == "plex_earlier_short":
        return _gap_s(row) > EARLIER_BY_S and _first_length_s(row) < LONG_SECTION_S
    if group == "plex_several":
        return len(row.plex) >= 2
    if group == "agree":
        return abs(_gap_s(row)) <= AGREE_WITHIN_S
    return not row.is_movie and abs(_gap_s(row)) > EARLIER_BY_S


def sample_files(
    rows: Sequence[SampleRow], *, seed: int = DEFAULT_SEED, sizes: Mapping[str, int] = GROUP_SIZES
) -> list[Pick]:
    """Pick the files to label: each group in order, a file only in the first group that takes it.

    Args:
        rows: Every file with credits in both sources.
        seed: Seeds the draw: the same rows and seed give the same picks.
        sizes: Files per group, in the order the groups take them.

    Returns:
        The picks. Each group but ``episodes_disagree`` is half films; the group's films then episodes alternate ``dev``
        and ``held``, so the halves differ by at most one file per group and kind. ``episodes_disagree`` draws the :data:`REGRESSION_SERIES` first.
    """
    rng = random.Random(seed)
    taken: set[str] = set()
    picks = []
    for group, size in sizes.items():
        pool = [r for r in rows if r.path not in taken and _matches(group, r)]
        rng.shuffle(pool)
        if group == "episodes_disagree":
            pool.sort(key=lambda r: not any(series in r.path for series in REGRESSION_SERIES))
            draws = [pool[:size]]
        else:
            # Films and episodes are gated apart, and episodes outnumber films about ten to one in a library: half of
            # each group is films, so neither kind's gate rests on a handful of files.
            all_films = [r for r in pool if r.is_movie]
            films = all_films[: (size + 1) // 2]
            episodes = [r for r in pool if not r.is_movie][: size - len(films)]
            # A kind too short for its half leaves the rest to the other.
            films += all_films[len(films) : len(films) + size - len(films) - len(episodes)]
            draws = [films, episodes]
        for index, row in enumerate(row for draw in draws for row in draw):
            taken.add(row.path)
            picks.append(Pick(group, "dev" if index % 2 == 0 else "held", row))
    return picks


def _sections_text(sections: Sequence[Section]) -> str:
    return ";".join(f"{start}-{'' if end is None else end}" for start, end in sections)


def write_sample(picks: Sequence[Pick], out: Path) -> None:
    """Write the sample TSV.

    Args:
        picks: The sampled files.
        out: The TSV to write (local-only: it holds paths).
    """
    lines = [
        "\t".join(
            (p.group, p.half, str(int(p.row.is_movie)), str(p.row.duration_ms), _sections_text(p.row.plex),
             str(p.row.app_start_ms), p.row.decided_by, p.row.path)
        )
        for p in picks
    ]  # fmt: skip
    out.write_text("\n".join(lines) + "\n")


def read_sample(path: Path) -> list[tuple[int, list[Section], int, str, str]]:
    """The sample TSV's lines as ``(duration_ms, sections, app_start_ms, decided_by, path)``.

    Only the last six columns are read, so the older sample files (no group or half) work too.
    """
    out = []
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        _movie, duration, sections, app, by, media = line.split("\t")[-6:]
        parsed: list[Section] = []
        for text in sections.split(";"):
            start, _, end = text.partition("-")
            parsed.append((int(start), int(end) if end.isdigit() else None))
        out.append((int(duration), parsed, int(app), by, media))
    return out


def hms(seconds: float) -> str:
    """``h:mm:ss`` for a time in seconds."""
    t = int(seconds)
    return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}"


def shots_for(sections: Sequence[tuple[float, float]], app_s: float) -> list[tuple[str, float]]:
    """The frames a contact sheet shows: each Plex section's start, middle and end, the gap after it, the app's start.

    Args:
        sections: Plex's sections as ``(start_s, end_s)`` (a section that runs to the end of the file ends there).
        app_s: Where the app starts its credits.

    Returns:
        ``(label, time_s)`` per tile.
    """
    shots: list[tuple[str, float]] = []
    for n, (start, end) in enumerate(sections[:MAX_SHEET_SECTIONS], 1):
        shots += [(f"Plex {n} +3s", start + 3), (f"Plex {n} mid", (start + end) / 2), (f"Plex {n} end-3s", end - 3)]
        following = sections[n][0] if n < len(sections) else app_s
        if following > end:
            shots.append((f"gap after {n}", (end + following) / 2))
    return [*shots, ("app -20s", app_s - 20), ("app +5s", app_s + 5)]


def _frame(path: str, t: float):
    import cv2
    import numpy as np

    cmd = ["ffmpeg", "-v", "error", "-ss", f"{t:.2f}", "-i", path, "-frames:v", "1",
           "-vf", f"scale={SHEET_TILE[0]}:-2", "-f", "image2pipe", "-vcodec", "png", "-"]  # fmt: skip
    data = subprocess.run(cmd, capture_output=True, timeout=120).stdout
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR) if data else None
    return img if img is not None else np.zeros((SHEET_TILE[1], SHEET_TILE[0], 3), np.uint8)


def make_sheets(sample: Path, out_dir: Path) -> None:
    """One contact sheet per sampled file: ``01.jpg``, ``02.jpg``, ... in sample order, one line printed per file.

    Args:
        sample: The sample TSV.
        out_dir: Where to write the sheets (local-only).
    """
    import cv2
    import numpy as np

    out_dir.mkdir(parents=True, exist_ok=True)
    for n, (duration_ms, sections, app_ms, by, media) in enumerate(read_sample(sample), 1):
        dur_s, app_s = duration_ms / 1000, app_ms / 1000
        spans = [(s / 1000, dur_s if e is None else e / 1000) for s, e in sections]
        tiles = []
        for label, t in shots_for(spans, app_s):
            img = cv2.resize(_frame(media, max(0.0, min(t, dur_s - 1))), SHEET_TILE)
            cv2.rectangle(img, (0, 0), (SHEET_TILE[0], 20), (0, 0, 0), -1)
            cv2.putText(img, f"{label} {hms(t)}", (4, 15), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 255), 1)
            tiles.append(img)
        while len(tiles) % SHEET_COLUMNS:
            tiles.append(np.zeros_like(tiles[0]))
        grid = np.vstack([np.hstack(tiles[i : i + SHEET_COLUMNS]) for i in range(0, len(tiles), SHEET_COLUMNS)])
        cv2.imwrite(str(out_dir / f"{n:02d}.jpg"), grid, [cv2.IMWRITE_JPEG_QUALITY, 80])
        print(n, os.path.basename(media)[:60], "plex", [(hms(a), hms(b)) for a, b in spans], "app", hms(app_s), by)


STRIP_FRAMES = 30
STRIP_MARGIN_S = 30.0
STRIP_MIN_STEP_S = 2.0
STRIP_JOBS = 4


def strip_times(first_plex_s: float, app_s: float, duration_s: float, frames: int = STRIP_FRAMES) -> list[float]:
    """Evenly spaced times around where Plex and the app start the credits, for placing the first credit card.

    The window runs from ``STRIP_MARGIN_S`` before the earlier of the two starts to that long after the later one,
    inside the file, at a step of at least ``STRIP_MIN_STEP_S`` (Plex's own reading rate).

    Args:
        first_plex_s: Where Plex's first credits section starts.
        app_s: Where the app starts the credits.
        duration_s: The file's length.
        frames: At most this many times.

    Returns:
        The times in order.
    """
    start = max(0.0, min(first_plex_s, app_s) - STRIP_MARGIN_S)
    end = min(duration_s - 1, max(first_plex_s, app_s) + STRIP_MARGIN_S)
    step = max(STRIP_MIN_STEP_S, (end - start) / max(1, frames - 1))
    times, t = [], start
    while t <= end and len(times) < frames:
        times.append(round(t, 1))
        t += step
    return times


def _strip(
    n: int,
    duration_ms: int,
    sections: Sequence[Section],
    app_ms: int,
    media: str,
    out_dir: Path,
    times: Sequence[float] | None = None,
    name: str = "strip",
) -> None:
    import cv2
    import numpy as np

    tiles = []
    for t in times or strip_times(sections[0][0] / 1000, app_ms / 1000, duration_ms / 1000):
        img = cv2.resize(_frame(media, t), STRIP_TILE)
        cv2.rectangle(img, (0, 0), (STRIP_TILE[0], 18), (0, 0, 0), -1)
        cv2.putText(img, hms(t), (4, 14), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 255), 1)
        tiles.append(img)
    while len(tiles) % STRIP_COLUMNS:
        tiles.append(np.zeros_like(tiles[0]))
    grid = np.vstack([np.hstack(tiles[i : i + STRIP_COLUMNS]) for i in range(0, len(tiles), STRIP_COLUMNS)])
    cv2.imwrite(str(out_dir / f"{n:02d}-{name}.jpg"), grid, [cv2.IMWRITE_JPEG_QUALITY, 80])


STRIP_TILE = (320, 180)
STRIP_COLUMNS = 6


def make_strips(sample: Path, out_dir: Path) -> None:
    """One strip per sampled file (``NN-strip.jpg``): up to 30 frames around the first credits start, timed.

    Args:
        sample: The sample TSV.
        out_dir: Where to write the strips (local-only).
    """
    from concurrent.futures import ThreadPoolExecutor

    out_dir.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(STRIP_JOBS) as pool:
        for n, (duration_ms, sections, app_ms, _by, media) in enumerate(read_sample(sample), 1):
            pool.submit(_strip, n, duration_ms, sections, app_ms, media, out_dir)


def cmd_sections_sample(args) -> int:
    """``sections-sample``: write the sample TSV from the two database copies."""
    picks = sample_files(read_rows(open_read_only(args.plex_db), open_read_only(args.markers_db)), seed=args.seed)
    write_sample(picks, Path(args.out))
    for group in GROUP_SIZES:
        mine = [p for p in picks if p.group == group]
        print(f"{group}: {len(mine)} files ({sum(p.half == 'dev' for p in mine)} dev)", file=sys.stderr)
    return 0


def cmd_sections_sheets(args) -> int:
    """``sections-sheets``: write one contact sheet per file of a sample TSV."""
    make_sheets(Path(args.sample), Path(args.out_dir))
    return 0


def cmd_sections_strips(args) -> int:
    """``sections-strips``: write one timed strip of frames around the first credits start per file."""
    make_strips(Path(args.sample), Path(args.out_dir))
    return 0


def cmd_sections_detail(args) -> int:
    """``sections-detail``: one timed strip of a sampled file between two times (``NN-detail.jpg``), for settling a
    file the labels couldn't."""
    duration_ms, sections, app_ms, _by, media = read_sample(Path(args.sample))[args.sheet - 1]
    start, end = args.start, min(args.end, duration_ms / 1000 - 1)
    step = max(STRIP_MIN_STEP_S, (end - start) / (STRIP_FRAMES - 1))
    times = [round(start + i * step, 1) for i in range(STRIP_FRAMES) if start + i * step <= end]
    Path(args.out_dir).mkdir(parents=True, exist_ok=True)
    _strip(args.sheet, duration_ms, sections, app_ms, media, Path(args.out_dir), times, "detail")
    print(", ".join(hms(t) for t in times))
    return 0
