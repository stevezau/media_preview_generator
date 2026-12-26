"""The older-results count holds only files a ``redo_older`` job would read: none for a detector turned off."""

from __future__ import annotations

import os

import pytest

from media_preview_generator.markers import versions
from media_preview_generator.markers.audio.season_files import SEASON_AUDIO_ANSWER_VERSION
from media_preview_generator.markers.credits.detector_due import CREDITS_TEXT_VERSION
from media_preview_generator.markers.models import FileIdentity, Source
from media_preview_generator.markers.settings import load_global
from media_preview_generator.markers.store import MarkerStore
from media_preview_generator.servers.base import ServerType
from tests.markers.fakes import server_config


@pytest.fixture
def db_path(tmp_path):
    """A markers.db with one file read by an older credit text and one by an older season audio."""
    store = MarkerStore(str(tmp_path / "markers.db"))
    for name, source, version in (
        ("credits.mkv", Source.CREDITS_TEXT, CREDITS_TEXT_VERSION - 1),
        ("intro.mkv", Source.SEASON_AUDIO, SEASON_AUDIO_ANSWER_VERSION - 1),
    ):
        path = tmp_path / name
        path.write_bytes(b"x")
        stat = os.stat(path)
        rec = store.upsert_file(
            FileIdentity(str(path), stat.st_size, stat.st_mtime_ns),
            duration_ms=1_500_000,
            season_key=None,
            is_movie=True,
        )
        store.replace_evidence(rec.id, source, [], version=version)
    yield store.db_path
    store.close()


@pytest.mark.parametrize(
    ("markers", "count"),
    [
        ({}, 2),
        ({"sources": [{"id": "credits_text", "enabled": False}]}, 1),
        ({"sources": [{"id": "season_audio", "enabled": False}]}, 1),
        ({"detect": {"intro": True, "credits": False}}, 1),
        ({"detect": {"intro": False, "credits": True}}, 1),
        ({"detect": {"intro": False, "credits": False}}, 0),
    ],
    ids=["all-on", "credit-text-off", "season-audio-off", "no-credits", "no-intros", "neither"],
)
def test_a_detector_turned_off_counts_no_file(tmp_path, db_path, markers, count):
    servers = [server_config("p", ServerType.PLEX, root=str(tmp_path))]

    assert versions.count_files_to_redo(db_path, load_global(markers), servers) == count
    assert versions.count_files_with_older_answers(db_path) == 2


def test_a_file_in_no_library_with_markers_counts_only_as_older(tmp_path, db_path):
    servers = [server_config("p", ServerType.PLEX, root=str(tmp_path / "elsewhere"))]

    assert versions.count_files_to_redo(db_path, load_global({}), servers) == 0
    assert versions.count_files_with_older_answers(db_path) == 2
