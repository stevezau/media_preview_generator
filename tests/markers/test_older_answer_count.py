"""The older-results count holds only files a ``redo_older`` job would read: none for a detector turned off."""

from __future__ import annotations

import os
import sqlite3

import pytest

from media_preview_generator.marker_types import FileIdentity, MarkerType, Source
from media_preview_generator.markers import versions
from media_preview_generator.markers.audio.season_files import SEASON_AUDIO_ANSWER_VERSION
from media_preview_generator.markers.credits.detector_due import CREDITS_TEXT_VERSION
from media_preview_generator.markers.decide_model import DecisionStatus, TypeDecision
from media_preview_generator.markers.decision_rules import Rule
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


def _named(tmp_path, found):
    return {mtype: {os.path.relpath(path, tmp_path) for path in paths} for mtype, paths in found.items()}


@pytest.mark.parametrize(
    ("markers", "expected"),
    [
        ({}, {MarkerType.CREDITS: {"credits.mkv"}, MarkerType.INTRO: {"intro.mkv"}}),
        ({"sources": [{"id": "credits_text", "enabled": False}]}, {MarkerType.INTRO: {"intro.mkv"}}),
        ({"sources": [{"id": "season_audio", "enabled": False}]}, {MarkerType.CREDITS: {"credits.mkv"}}),
        ({"detect": {"intro": False, "credits": False}}, {}),
    ],
    ids=["all-on", "credit-text-off", "season-audio-off", "neither"],
)
def test_older_answers_are_split_by_marker_type(tmp_path, db_path, markers, expected):
    found = versions.older_answer_paths(db_path, load_global(markers))

    assert {mtype: paths for mtype, paths in _named(tmp_path, found).items() if paths} == expected


def _file(store, tmp_path, name):
    return store.get_file(str(tmp_path / name))


def test_a_locked_type_is_left_out(tmp_path, db_path):
    store = MarkerStore(db_path)
    rec = _file(store, tmp_path, "credits.mkv")
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO markers (file_id, type, start_ms, end_ms, decided_by, locked, updated_at) "
        "VALUES (?, 'credits', 1, 2, '[]', 1, 'now')",
        (rec.id,),
    )
    conn.commit()
    conn.close()
    store.close()

    found = versions.older_answer_paths(db_path, load_global({}))

    assert _named(tmp_path, found) == {MarkerType.CREDITS: set(), MarkerType.INTRO: {"intro.mkv"}}


def test_a_file_missing_from_disk_is_left_out(tmp_path, db_path):
    store = MarkerStore(db_path)
    store.mark_missing(_file(store, tmp_path, "intro.mkv"))
    store.close()

    found = versions.older_answer_paths(db_path, load_global({}))

    assert _named(tmp_path, found) == {MarkerType.CREDITS: {"credits.mkv"}, MarkerType.INTRO: set()}


@pytest.mark.parametrize(
    ("rule", "intros"),
    [(Rule.KEPT_OWN, set()), (Rule.DETECTION_OFF, {"intro.mkv"})],
    ids=["kept-own", "detection-off"],
)
def test_a_type_left_to_the_servers_own_marker_is_left_out(tmp_path, db_path, rule, intros):
    servers = [server_config("p", ServerType.PLEX, root=str(tmp_path))]
    store = MarkerStore(db_path)
    rec = _file(store, tmp_path, "intro.mkv")
    decision = TypeDecision(MarkerType.INTRO, DecisionStatus.DISABLED, (), None, rule.phrase, rule=rule)
    store.save_decisions(rec.id, {MarkerType.INTRO: decision}, settings_fingerprint="fp")
    store.close()

    found = versions.older_answer_paths(db_path, load_global({}))

    assert _named(tmp_path, found) == {MarkerType.CREDITS: {"credits.mkv"}, MarkerType.INTRO: intros}
    # The bell counts every older answer, as before.
    assert versions.count_files_to_redo(db_path, load_global({}), servers) == 2
    assert versions.count_files_with_older_answers(db_path) == 2


def test_no_database_or_a_broken_one_gives_none(tmp_path):
    broken = tmp_path / "broken.db"
    broken.write_bytes(b"not a database at all" * 100)

    assert versions.older_answer_paths(str(tmp_path / "nope.db"), load_global({})) is None
    assert versions.older_answer_paths(str(broken), load_global({})) is None
