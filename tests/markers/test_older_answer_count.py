"""The older-results count holds only files a ``redo_older`` job would read: none for a detector turned off."""

from __future__ import annotations

import os
import sqlite3

import pytest

from media_preview_generator.marker_types import SEASON_AUDIO_SOURCES, Candidate, FileIdentity, MarkerType, Source
from media_preview_generator.markers import versions
from media_preview_generator.markers.audio.season_files import SEASON_AUDIO_ANSWER_VERSION
from media_preview_generator.markers.credits.detector_due import CREDITS_TEXT_VERSION, WINDOW_VERSION_STEP
from media_preview_generator.markers.decide_chapters import chapter_over_story
from media_preview_generator.markers.decide_model import DecisionStatus, TypeDecision
from media_preview_generator.markers.decision_rules import Rule
from media_preview_generator.markers.outcomes import kept_own_reason
from media_preview_generator.markers.settings import load_global
from media_preview_generator.markers.store import MarkerStore
from media_preview_generator.markers.store_rows import EvidenceRow
from media_preview_generator.servers.base import ServerType
from tests.markers.fakes import server_config
from tests.markers.store_seeds import OLDER_CREDITS_VERSION


@pytest.fixture
def db_path(tmp_path):
    """A markers.db with one file read by an older credit text and one by an older season audio."""
    store = MarkerStore(str(tmp_path / "markers.db"))
    for name, source, version in (
        ("credits.mkv", Source.CREDITS_TEXT, OLDER_CREDITS_VERSION),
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


def _lock(db_path, file_id, mtype):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO markers (file_id, type, start_ms, end_ms, decided_by, locked, updated_at) "
        "VALUES (?, ?, 1, 2, '[]', 1, 'now')",
        (file_id, mtype.value),
    )
    conn.commit()
    conn.close()


def test_a_locked_type_is_left_out(tmp_path, db_path):
    store = MarkerStore(db_path)
    rec = _file(store, tmp_path, "credits.mkv")
    _lock(db_path, rec.id, MarkerType.CREDITS)
    store.close()

    found = versions.older_answer_paths(db_path, load_global({}))

    assert _named(tmp_path, found) == {MarkerType.CREDITS: set(), MarkerType.INTRO: {"intro.mkv"}}


def test_a_file_missing_from_disk_is_left_out(tmp_path, db_path):
    store = MarkerStore(db_path)
    store.mark_missing(_file(store, tmp_path, "intro.mkv"))
    store.close()

    found = versions.older_answer_paths(db_path, load_global({}))

    assert _named(tmp_path, found) == {MarkerType.CREDITS: {"credits.mkv"}, MarkerType.INTRO: set()}


def test_a_file_kept_as_the_servers_own_marker_is_counted_by_the_page_and_the_bell(tmp_path, db_path):
    """A stored kept-own decision says nothing about the next run: a server set back to restore is read again, and can
    be decided. Library Health leaves it off the row of a server that is set to keep its own (``kept_items``)."""
    servers = [server_config("p", ServerType.PLEX, root=str(tmp_path))]
    store = MarkerStore(db_path)
    rec = _file(store, tmp_path, "intro.mkv")
    reason = kept_own_reason(["Plex"])
    decision = TypeDecision(MarkerType.INTRO, DecisionStatus.DISABLED, (), None, reason, rule=Rule.KEPT_OWN)
    store.save_decisions(rec.id, {MarkerType.INTRO: decision}, settings_fingerprint="fp")
    store.close()

    found = versions.older_answer_paths(db_path, load_global({}))

    assert _named(tmp_path, found) == {MarkerType.CREDITS: {"credits.mkv"}, MarkerType.INTRO: {"intro.mkv"}}
    assert versions.count_files_to_redo(db_path, load_global({}), servers) == 2
    assert versions.count_files_with_older_answers(db_path) == 2


def test_no_database_or_a_broken_one_gives_none(tmp_path):
    broken = tmp_path / "broken.db"
    broken.write_bytes(b"not a database at all" * 100)

    assert versions.older_answer_paths(str(tmp_path / "nope.db"), load_global({})) is None
    assert versions.older_answer_paths(str(broken), load_global({})) is None


def test_a_database_from_before_the_rule_columns_is_read(tmp_path, db_path):
    """The check can run after an upgrade before anything has opened markers.db to add the columns."""
    conn = sqlite3.connect(db_path)
    for column in ("rule", "notes", "shortening_servers"):
        conn.execute(f"ALTER TABLE decisions DROP COLUMN {column}")
    conn.commit()
    conn.close()

    found = versions.older_answer_paths(db_path, load_global({}))

    assert _named(tmp_path, found) == {MarkerType.CREDITS: {"credits.mkv"}, MarkerType.INTRO: {"intro.mkv"}}


def _mixed_versions(tmp_path):
    """A markers.db of files read at every kind of version, some locked, missing or with a server's own answer.

    Returns:
        Its path, and per marker type the paths ``AnswerVersion.is_older`` picks row by row.
    """
    answers = {source: answer for answer in versions.answer_versions() for source in answer.sources}
    stored = {
        Source.CREDITS_TEXT: [
            code + window * WINDOW_VERSION_STEP
            for code in (OLDER_CREDITS_VERSION, CREDITS_TEXT_VERSION, CREDITS_TEXT_VERSION + 1)
            for window in (0, 3)
        ],
        **{source: [SEASON_AUDIO_ANSWER_VERSION + offset for offset in (-1, 0, 1)] for source in SEASON_AUDIO_SOURCES},
    }
    odd_names = ['a "quoted" name', "back\\slash", "emoji \U0001f3ac", "Enga\u00f1o \u5b57"]
    store = MarkerStore(str(tmp_path / "mixed.db"))
    expected = {MarkerType.INTRO: set(), MarkerType.CREDITS: set()}
    number = 0
    for source, source_versions in stored.items():
        (mtype,) = answers[source].types
        for version in source_versions:
            for state in ("plain", "locked", "other-type-locked", "missing"):
                path = str(tmp_path / f"{number} {odd_names[number % len(odd_names)]}.mkv")
                number += 1
                rec = store.upsert_file(FileIdentity(path, 1, 1), duration_ms=1000, season_key=None, is_movie=True)
                store.replace_evidence(rec.id, source, [], version=version)
                if state == "missing":
                    store.mark_missing(rec)
                elif state != "plain":
                    other = MarkerType.INTRO if mtype is MarkerType.CREDITS else MarkerType.CREDITS
                    _lock(store.db_path, rec.id, mtype if state == "locked" else other)
                if answers[source].is_older(version) and state in ("plain", "other-type-locked"):
                    expected[mtype].add(path)
    store.close()
    return store.db_path, expected


def test_a_database_from_before_steps_were_saved_is_read(tmp_path, db_path):
    """Nothing has opened markers.db since the upgrade: the detector's runs have no column for the steps yet."""
    conn = sqlite3.connect(db_path)
    conn.execute("ALTER TABLE detector_runs DROP COLUMN steps")
    conn.commit()
    conn.close()

    assert versions.count_files_with_older_answers(db_path) == 2


def test_the_query_picks_the_rows_is_older_picks(tmp_path):
    path, expected = _mixed_versions(tmp_path)

    assert all(expected.values())
    assert versions.older_answer_paths(path, load_global({})) == expected
    assert versions.count_files_with_older_answers(path) == len(set().union(*expected.values()))


def test_the_files_come_back_in_a_few_rows_however_many_they_are(tmp_path, monkeypatch):
    """Each row costs a turn of the GIL, which made this take a minute while jobs ran."""
    store = MarkerStore(str(tmp_path / "many.db"))
    paths = {str(tmp_path / f"{number}.mkv") for number in range(100)}
    for path in paths:
        rec = store.upsert_file(FileIdentity(path, 1, 1), duration_ms=1000, season_key=None, is_movie=True)
        store.replace_evidence(rec.id, Source.CREDITS_TEXT, [], version=OLDER_CREDITS_VERSION)
    store.close()
    rows = []
    real = versions.open_readonly

    def counting(db):
        conn = real(db)
        conn.row_factory = lambda _cursor, row: rows.append(row) or row
        return conn

    monkeypatch.setattr(versions, "open_readonly", counting)

    older = versions.older_answer_paths(store.db_path, load_global({}))

    assert older == {MarkerType.INTRO: set(), MarkerType.CREDITS: paths}
    assert len([row for row in rows if str(row[-1]).startswith("[")]) == 1  # the others name a table's columns


def test_the_query_and_the_store_agree_on_what_found_nothing(tmp_path):
    """The count asks in SQL what a redo asks each stored row."""
    store = MarkerStore(str(tmp_path / "found.db"))
    answers = {
        "nothing": [],
        "story": [chapter_over_story(900_000, 1_000_000)],
        "to-the-end": [Candidate(MarkerType.CREDITS, 900_000, None, Source.CREDITS_TEXT, credit_roll=True)],
        "with-an-end": [Candidate(MarkerType.CREDITS, 900_000, 950_000, Source.CREDITS_TEXT)],
    }
    asked = {}
    for name, found in answers.items():
        rec = store.upsert_file(FileIdentity(name, 1, 1), duration_ms=1_000_000, season_key=None, is_movie=True)
        store.replace_evidence(rec.id, Source.CREDITS_TEXT, found, version=1)
        (row,) = store.evidence_rows(rec.id)
        asked[rec.id] = row.found_nothing
    store.close()

    conn = sqlite3.connect(store.db_path)
    in_sql = dict(conn.execute(f"SELECT file_id, {EvidenceRow.FOUND_NOTHING_SQL} FROM evidence e"))
    conn.close()
    assert in_sql == asked and list(asked.values()) == [True, True, False, False]
