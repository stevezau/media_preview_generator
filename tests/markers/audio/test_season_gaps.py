"""Season audio while something it reads goes missing: a sibling's record moved during the run, and a disk of the
previous season that can't be read."""

from __future__ import annotations

from pathlib import Path

import pytest

from media_preview_generator.markers import pipeline, pipeline_context
from media_preview_generator.markers.audio import season, season_files, season_openings
from tests.markers.audio.helpers import Audio
from tests.markers.audio.season_helpers import (
    SIX,
    _at_the_start,
    _context,
    _fingerprint,
    _points,
)


def test_a_sibling_whose_row_moved_during_the_run_is_judged_as_having_no_intro(store, episodes):
    paths = episodes(*SIX)
    points = _points(_at_the_start(1, 2, 3))
    _fingerprint(store, paths, points)
    ctx = _context(store, paths[0])
    rec = store.get_file(paths[0])
    span = (0, 18_000)
    with ctx._running(paths[0]):  # what a run keeps between its checks
        assert any(
            runs for _episode, runs in season_openings.shared_runs(ctx, rec, span)
        )  # the siblings' runs are kept now
        for path in paths[1:]:
            assert store.move_file(store.get_file(path).id, path, path + ".moved") is not None

        shared = season_openings.shared_runs(ctx, rec, span, as_their_intro=True)

    assert shared and all(runs == [] for _episode, runs in shared)


def test_a_previous_season_that_cant_be_read_stops_the_run_instead_of_storing_no_match(store, tmp_path, monkeypatch):
    show = tmp_path / "media" / "tv" / "Show (2011) {tvdb-1}"
    for name in ("Season 01/Show (2011) - S01E01.mkv", "Season 02/Show (2011) - S02E01.mkv"):
        (show / name).parent.mkdir(parents=True, exist_ok=True)
        (show / name).write_bytes(b"x" * 100)
    path = str(show / "Season 02" / "Show (2011) - S02E01.mkv")
    real = season_files.folder_videos

    def stale(folder, unreadable=None):
        if Path(folder).name == "Season 01":
            assert unreadable is not None, "listed without saying it can't be read"
            unreadable.add(folder)
            return ()
        return real(folder, unreadable)

    monkeypatch.setattr(season_files, "folder_videos", stale)
    with Audio(points=_points({1: None})):
        ctx = _context(store, path)
        rec = store.upsert_file(
            pipeline.FileIdentity(path, 100, Path(path).stat().st_mtime_ns),
            duration_ms=1_321_472,
            season_key=str(show / "Season 02"),
            is_movie=False,
        )
        with pytest.raises(pipeline_context.DetectorUnavailableError, match="Season 01 can't be read"):
            season.detect_season_audio(rec, ctx=ctx)
