"""Sampling the sections truth set from fake Plex and app databases, and the contact sheet's frames."""

from __future__ import annotations

import sqlite3
from collections import Counter

import pytest

from tools.markers_eval import sections_sample as ss

DUR_MS = 6_000_000


def plex_db(files: dict[str, list[tuple[int, int, str]]]) -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    db.executescript(
        """
        CREATE TABLE tags (id INTEGER PRIMARY KEY, tag_type INTEGER);
        CREATE TABLE metadata_items (id INTEGER PRIMARY KEY, metadata_type INTEGER);
        CREATE TABLE media_items (id INTEGER PRIMARY KEY, metadata_item_id INTEGER, duration INTEGER);
        CREATE TABLE media_parts (id INTEGER PRIMARY KEY, media_item_id INTEGER, file TEXT);
        CREATE TABLE taggings (id INTEGER PRIMARY KEY, metadata_item_id INTEGER, tag_id INTEGER, text TEXT,
                               time_offset INTEGER, end_time_offset INTEGER, extra_data TEXT);
        INSERT INTO tags VALUES (1, 12), (2, 1);
        """
    )
    for n, (path, markers) in enumerate(files.items(), 1):
        db.execute("INSERT INTO metadata_items VALUES (?, 1)", (n,))
        db.execute("INSERT INTO media_items VALUES (?, ?, ?)", (n, n, DUR_MS))
        db.execute("INSERT INTO media_parts VALUES (?, ?, ?)", (n, n, path))
        for start, end, extra in markers:
            db.execute(
                "INSERT INTO taggings (metadata_item_id, tag_id, text, time_offset, end_time_offset, extra_data)"
                " VALUES (?, 1, 'credits', ?, ?, ?)",
                (n, start, end, extra),
            )
    return db


def app_db(files: dict[str, int], movies: set[str]) -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    db.executescript(
        """
        CREATE TABLE files (id INTEGER PRIMARY KEY, canonical_path TEXT, duration_ms INTEGER, is_movie INTEGER,
                            missing_since TEXT);
        CREATE TABLE markers (file_id INTEGER, type TEXT, start_ms INTEGER, end_ms INTEGER, decided_by TEXT);
        """
    )
    for n, (path, start) in enumerate(files.items(), 1):
        db.execute("INSERT INTO files VALUES (?, ?, ?, ?, NULL)", (n, path, DUR_MS, path in movies))
        db.execute("INSERT INTO markers VALUES (?, 'credits', ?, ?, '[\"credits_text\"]')", (n, start, DUR_MS))
    return db


@pytest.fixture
def rows() -> list[ss.SampleRow]:
    final = '{"pv:final":"1"}'
    plex: dict[str, list[tuple[int, int, str]]] = {}
    app: dict[str, int] = {}
    for n in range(30):
        # Plex starts 100 s before the app, with a long first section.
        plex[f"/m/long{n}.mkv"] = [(5_000_000, 5_100_000, ""), (5_200_000, DUR_MS, final)]
        app[f"/m/long{n}.mkv"] = 5_150_000
    for n in range(30):
        plex[f"/m/agree{n}.mkv"] = [(5_000_000, DUR_MS, final)]
        app[f"/m/agree{n}.mkv"] = 5_004_000
    for n in range(10):
        plex[f"/tv/Accused (2020)/e{n}.mkv"] = [(2_000_000, 2_300_000, final)]
        app[f"/tv/Accused (2020)/e{n}.mkv"] = 2_200_000
    for n in range(10):
        plex[f"/tv/Other/e{n}.mkv"] = [(2_000_000, 2_300_000, final)]
        app[f"/tv/Other/e{n}.mkv"] = 2_200_000
    movies = {p for p in app if p.startswith("/m/")}
    return ss.read_rows(plex_db(plex), app_db(app, movies))


def test_sample_is_seeded_and_split_evenly(rows):
    sizes = {"plex_earlier_long": 10, "agree": 7, "episodes_disagree": 5}
    first = ss.sample_files(rows, seed=449, sizes=sizes)
    again = ss.sample_files(rows, seed=449, sizes=sizes)
    other = ss.sample_files(rows, seed=1, sizes=sizes)
    assert [p.row.path for p in first] == [p.row.path for p in again]
    assert [p.row.path for p in first] != [p.row.path for p in other]
    assert Counter(p.group for p in first) == sizes
    for group in sizes:
        halves = Counter(p.half for p in first if p.group == group)
        assert abs(halves["dev"] - halves["held"]) <= 1
    assert len({p.row.path for p in first}) == len(first)


def test_groups_are_half_films_when_both_kinds_qualify(rows):
    picks = ss.sample_files(rows, seed=449, sizes={"plex_earlier_long": 11})
    assert Counter(p.row.is_movie for p in picks) == {True: 6, False: 5}


def test_a_short_kind_leaves_its_share_to_the_other(rows):
    # 30 films and 20 episodes qualify: the episodes' missing 5 go to films.
    picks = ss.sample_files(rows, seed=449, sizes={"plex_earlier_long": 50})
    assert Counter(p.row.is_movie for p in picks) == {True: 30, False: 20}


def test_episodes_disagree_draws_the_regression_series_first(rows):
    picks = ss.sample_files(rows, seed=449, sizes={"episodes_disagree": 10})
    assert all("Accused (2020)" in p.row.path for p in picks)


def test_rows_read_open_ended_sections(rows):
    row = next(r for r in rows if r.path == "/m/long0.mkv")
    assert row.plex == ((5_000_000, 5_100_000), (5_200_000, None))
    assert row.is_movie


def test_sample_round_trips_through_the_tsv(rows, tmp_path):
    picks = ss.sample_files(rows, seed=449, sizes={"plex_earlier_long": 3})
    out = tmp_path / "sample.tsv"
    ss.write_sample(picks, out)
    read = ss.read_sample(out)
    assert [r[4] for r in read] == [p.row.path for p in picks]
    assert read[0][1] == list(picks[0].row.plex)


def test_sheet_shows_every_section_and_the_gaps():
    shots = ss.shots_for([(100.0, 150.0), (200.0, 300.0)], app_s=290.0)
    labels = [label for label, _ in shots]
    assert labels == [
        "Plex 1 +3s", "Plex 1 mid", "Plex 1 end-3s", "gap after 1",
        "Plex 2 +3s", "Plex 2 mid", "Plex 2 end-3s", "app -20s", "app +5s",
    ]  # fmt: skip
    assert dict(shots)["gap after 1"] == 175.0


def test_strip_spans_both_starts_with_margins_at_two_seconds_or_more():
    times = ss.strip_times(5000.0, 5020.0, 6000.0)
    assert times[0] == 4970.0 and times[-1] <= 5050.0
    assert all(b - a >= 2.0 - 1e-9 for a, b in zip(times, times[1:], strict=False))


def test_strip_stays_inside_the_file_and_under_30_frames():
    times = ss.strip_times(5000.0, 5900.0, 5940.0)
    assert len(times) <= 30 and times[-1] <= 5939.0
