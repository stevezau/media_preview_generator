"""The number of episodes a file's name gives reaches the decision and the credit text reader."""

from __future__ import annotations

import os
from unittest.mock import MagicMock

import pytest

from media_preview_generator.markers import pipeline
from media_preview_generator.markers.credits import detector
from media_preview_generator.markers.credits.detector import CreditsTextResult
from media_preview_generator.markers.models import FileIdentity, MarkerType
from media_preview_generator.servers.base import ServerType
from tests.markers.pipeline_helpers import DUR, _ctx, _registry

DOUBLE = "Show - S01E04-E05 - Two.mkv"
SINGLE = "Show - S01E04 - One.mkv"
MOVIE = "Movie (2020) - Part S01E04-E05.mkv"


@pytest.mark.parametrize(
    ("name", "is_movie", "parts"),
    [(DOUBLE, False, 2), (SINGLE, False, 1), (MOVIE, True, 1)],
    ids=["double-episode", "single-episode", "movie"],
)
def test_the_decision_gets_the_episode_count_from_the_files_name(store, tmp_path, monkeypatch, name, is_movie, parts):
    folder = tmp_path / "media" / "tv" / "Show" / "Season 01"
    folder.mkdir(parents=True)
    path = str(folder / name)
    with open(path, "wb") as f:
        f.write(b"x" * 100)
    seen = []
    monkeypatch.setattr(pipeline, "decide", lambda candidates, dctx, locked, **_kw: seen.append(dctx) or {})
    stat = os.stat(path)
    rec = store.upsert_file(
        FileIdentity(path, stat.st_size, stat.st_mtime_ns),
        duration_ms=DUR,
        season_key=None if is_movie else str(folder),
        is_movie=is_movie,
    )

    pipeline._decide(_ctx(store, _registry(path, ServerType.PLEX)), rec, frozenset({MarkerType.CREDITS}))

    assert {dctx.episode_parts for dctx in seen} == {parts}


@pytest.mark.parametrize(
    ("name", "is_episode", "edges"),
    [(DOUBLE, True, [(665.0, 735.0)]), (SINGLE, True, []), (DOUBLE, False, [])],
    ids=["double-episode", "single-episode", "movie"],
)
def test_find_credits_reads_the_end_of_each_episode_but_the_last(monkeypatch, name, is_episode, edges):
    seen = {}
    monkeypatch.setattr(detector.frames, "container_start_s", lambda *a, **k: 0.0)
    monkeypatch.setattr(detector.frames, "keyframe_thinning", lambda *a, **k: MagicMock())
    monkeypatch.setattr(detector, "_the_roll", lambda path, read: CreditsTextResult(None, None, (), (), ()))
    monkeypatch.setattr(
        detector, "_with_server_sections", lambda path, found, **kw: seen.update(edges=kw["edges_s"]) or found
    )

    detector.find_credits(
        f"/media/{name}", duration_ms=1_400_000, is_episode=is_episode, ffmpeg="ffmpeg",
        detect_boxes=lambda planes: [], gpu=None, gpu_device_path=None, read_text=lambda planes: [],
    )  # fmt: skip

    assert seen["edges"] == edges
