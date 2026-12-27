"""Tests for library_health.markers_db."""

import sqlite3
import unicodedata

import pytest

from media_preview_generator.library_health import markers_db
from media_preview_generator.library_health.markers_db import (
    MarkersDbError,
    kept_items,
    markers_db_path,
    nothing_found,
    older_answers,
)
from media_preview_generator.library_health.models import Feature
from media_preview_generator.marker_types import FileIdentity, MarkerType, Source
from media_preview_generator.markers.credits.detector_due import CREDITS_TEXT_VERSION
from media_preview_generator.markers.decide_model import DecisionStatus, TypeDecision
from media_preview_generator.markers.decision_rules import Rule
from media_preview_generator.markers.settings import load_global
from media_preview_generator.markers.store import MarkerStore


def _add(conn, file_id, path, decisions):
    conn.execute(
        "INSERT INTO files (id, canonical_path, size, mtime_ns, updated_at) VALUES (?, ?, 1, 1, 'now')",
        (file_id, path),
    )
    for kind, status in decisions:
        conn.execute(
            "INSERT INTO decisions (file_id, type, status, reason, settings_fingerprint, decided_at) "
            "VALUES (?, ?, ?, '', 'fp', 'now')",
            (file_id, kind, status),
        )


def test_nothing_found_reads_real_schema(tmp_path):
    db = str(tmp_path / "markers.db")
    store = MarkerStore(db)
    store.close()
    conn = sqlite3.connect(db)
    _add(conn, 1, "/a.mkv", [("intro", "no_evidence"), ("credits", "decided")])
    _add(conn, 2, "/b.mkv", [("credits", "needs_review")])
    conn.commit()
    conn.close()

    assert nothing_found(db) == {"/a.mkv": {Feature.INTRO}, "/b.mkv": {Feature.CREDITS}}


def test_nothing_found_comes_back_as_one_row_however_many_files(tmp_path, monkeypatch):
    """Each row costs a turn of the GIL while jobs run."""
    db = str(tmp_path / "markers.db")
    MarkerStore(db).close()
    conn = sqlite3.connect(db)
    paths = ['/a "quoted".mkv', "/back\\slash.mkv", "/emoji \U0001f3ac.mkv"]
    for number, path in enumerate(paths, 1):
        _add(conn, number, path, [("intro", "no_evidence"), ("credits", "needs_review")])
    conn.commit()
    conn.close()
    rows = []
    real = markers_db.open_readonly

    def counting(db_path):
        opened = real(db_path)
        opened.row_factory = lambda _cursor, row: rows.append(row) or row
        return opened

    monkeypatch.setattr(markers_db, "open_readonly", counting)

    assert nothing_found(db) == {path: {Feature.INTRO, Feature.CREDITS} for path in paths}
    assert len(rows) == 1


def test_missing_file_returns_empty(tmp_path):
    assert nothing_found(str(tmp_path / "nope.db")) == {}


def test_a_damaged_file_is_an_error_not_an_empty_answer(tmp_path):
    bad = tmp_path / "markers.db"
    bad.write_bytes(b"not a database at all" * 100)
    with pytest.raises(MarkersDbError, match="not a database"):
        nothing_found(str(bad))


def test_markers_db_path_uses_config_dir(monkeypatch):
    monkeypatch.setenv("CONFIG_DIR", "/cfg")
    assert markers_db_path() == "/cfg/markers.db"


def test_path_with_url_special_characters_is_read(tmp_path):
    folder = tmp_path / "a#b?c%d"
    folder.mkdir()
    db = str(folder / "markers.db")
    MarkerStore(db).close()
    conn = sqlite3.connect(db)
    _add(conn, 1, "/a.mkv", [("intro", "no_evidence")])
    conn.commit()
    conn.close()

    assert nothing_found(db) == {"/a.mkv": {Feature.INTRO}}


def test_decomposed_accent_on_disk_is_keyed_composed(tmp_path):
    # Linux keeps a file name's bytes as written (often NFD); Plex reports the same path NFC.
    db = str(tmp_path / "markers.db")
    MarkerStore(db).close()
    conn = sqlite3.connect(db)
    _add(conn, 1, unicodedata.normalize("NFD", "/tv/El Engaño.mkv"), [("intro", "no_evidence")])
    conn.commit()
    conn.close()

    assert nothing_found(db) == {unicodedata.normalize("NFC", "/tv/El Engaño.mkv"): {Feature.INTRO}}


def test_older_answers_without_a_database_are_empty(tmp_path):
    assert older_answers(str(tmp_path / "nope.db"), load_global({})) == {}


def test_older_answers_of_a_damaged_file_are_an_error(tmp_path):
    bad = tmp_path / "markers.db"
    bad.write_bytes(b"not a database at all" * 100)

    with pytest.raises(MarkersDbError, match="Couldn't read the Intro & Credits results"):
        older_answers(str(bad), load_global({}))


def test_older_answers_are_keyed_by_feature_and_composed_path(tmp_path):
    path = tmp_path / unicodedata.normalize("NFD", "Engaño.mkv")
    path.write_bytes(b"x")
    store = MarkerStore(str(tmp_path / "markers.db"))
    rec = store.upsert_file(FileIdentity(str(path), 1, 1), duration_ms=1_500_000, season_key=None, is_movie=True)
    store.replace_evidence(rec.id, Source.CREDITS_TEXT, [], version=CREDITS_TEXT_VERSION - 1)
    store.close()

    found = older_answers(store.db_path, load_global({}))

    assert found == {
        Feature.CREDITS: frozenset({unicodedata.normalize("NFC", str(path))}),
        Feature.INTRO: frozenset(),
    }


def test_kept_items_are_one_servers_item_ids_by_feature(tmp_path):
    store = MarkerStore(str(tmp_path / "markers.db"))
    store.set_item_publish_state("s1", "7", [], "written", kept_types=[MarkerType.INTRO, MarkerType.RECAP])
    store.set_item_publish_state("s1", "8", [], "written", kept_types=[MarkerType.INTRO, MarkerType.CREDITS])
    store.set_item_publish_state("s2", "9", [], "written", kept_types=[MarkerType.CREDITS])
    store.close()

    assert kept_items(store.db_path, "s1") == {Feature.INTRO: {"7", "8"}, Feature.CREDITS: {"8"}}


def test_a_type_left_undecided_for_the_servers_own_marker_is_a_kept_item(tmp_path):
    """Such a type is only a decision: nothing of ours was held back from a publish, so no kept type is stored."""
    store = MarkerStore(str(tmp_path / "markers.db"))
    disabled = DecisionStatus.DISABLED
    decisions = {
        "7": {MarkerType.CREDITS: (disabled, Rule.KEPT_OWN), MarkerType.INTRO: (DecisionStatus.NO_EVIDENCE, None)},
        "8": {MarkerType.CREDITS: (disabled, None)},
    }
    for item_id, by_type in decisions.items():
        rec = store.upsert_file(FileIdentity(f"/m/{item_id}.mkv", 1, 1), duration_ms=1, season_key=None, is_movie=True)
        store.save_decisions(
            rec.id,
            {t: TypeDecision(t, status, (), None, "why", rule=rule) for t, (status, rule) in by_type.items()},
            settings_fingerprint="fp",
        )
        store.set_publish_state(rec.id, "s1", item_id=item_id, markers=[], status="written")
    store.close()

    assert kept_items(store.db_path, "s1") == {Feature.CREDITS: {"7"}}
    assert kept_items(store.db_path, "s2") == {}


def test_kept_items_without_a_database_are_empty_and_a_damaged_one_is_an_error(tmp_path):
    bad = tmp_path / "markers.db"

    assert kept_items(str(bad), "s1") == {}
    bad.write_bytes(b"not a database at all" * 100)
    with pytest.raises(MarkersDbError):
        kept_items(str(bad), "s1")
