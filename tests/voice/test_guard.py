"""Voice activity operations refuse an unproven Plex identity, version or database pair."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from xml.etree.ElementTree import Element, SubElement

import pytest

from media_preview_generator.markers.publishers.base import Capability, CapabilityReport, PublishError
from media_preview_generator.markers.publishers.plex_db import (
    LocalPlexDb,
    plex_blobs_db_path,
    plex_db_path,
)
from media_preview_generator.servers.base import ServerType
from media_preview_generator.voice import plex_db
from media_preview_generator.voice.guard import GuardedVoiceDb, create_voice_db, voice_capability
from tests.voice.conftest import FILE, FIXTURES, make_blob

READY = CapabilityReport(Capability.READY, "")


@pytest.fixture
def guarded(tmp_path):
    folder = tmp_path / "Plex Media Server"
    for path, scripts in (
        (plex_db_path(str(folder)), ["markers/plex_schema_1_43.sql", "voice/plex_voice_schema_1_43_6.sql"]),
        (plex_blobs_db_path(str(folder)), ["voice/plex_blobs_schema_1_43_6.sql"]),
    ):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(path) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            for script in scripts:
                conn.executescript((FIXTURES / script).read_text())
        conn.close()
    with sqlite3.connect(plex_db_path(str(folder))) as conn:
        conn.execute("INSERT INTO metadata_items (id, metadata_type, title) VALUES (1, 1, 'Film')")
        conn.execute("INSERT INTO media_items (id, metadata_item_id, duration) VALUES (1, 1, 10000)")
        conn.execute("INSERT INTO media_parts (id, media_item_id, file, hash) VALUES (1, 1, ?, 'h')", (FILE,))
    conn.close()
    (folder / "Preferences.xml").write_text('<Preferences ProcessedMachineIdentifier="plex-a"/>')
    cfg = SimpleNamespace(type=ServerType.PLEX, markers={}, output={"plex_config_folder": str(folder)}, name="Plex A")
    server = MagicMock()
    server._connect.return_value.query.return_value = Element(
        "MediaContainer", machineIdentifier="plex-a", version="1.43.6.11212-abc123"
    )
    return create_voice_db(cfg, server), cfg, server


def _ready(monkeypatch, db):
    monkeypatch.setattr(db, "file_checks", MagicMock(return_value=READY))


def _write(db):
    parts, _ = plex_db.read_parts(db, [FILE], deadline=1e12)
    return plex_db.write_part(db, 1, make_blob(seconds=10, speech=(1,)), deadline=1e12, expected=parts[0])


def test_identity_mismatch_refused(guarded, monkeypatch):
    db, _, server = guarded
    _ready(monkeypatch, db)
    server._connect.return_value.query.return_value = Element(
        "MediaContainer", machineIdentifier="plex-b", version="1.43.6.11212-abc123"
    )
    with pytest.raises(PublishError, match="belongs to the connected Plex") as caught:
        plex_db.read_parts(db, [FILE], deadline=1e12)
    assert caught.value.state is Capability.MISCONFIGURED
    assert db.capability(deadline=1e12).state is Capability.MISCONFIGURED


def test_old_plex_refused_with_voice_wording(guarded, monkeypatch):
    db, _, server = guarded
    _ready(monkeypatch, db)
    server._connect.return_value.query.return_value = Element(
        "MediaContainer", machineIdentifier="plex-a", version="1.43.3.10000-abc"
    )
    with pytest.raises(PublishError) as caught:
        plex_db.read_parts(db, [FILE], deadline=1e12)
    assert str(caught.value) == "Voice activity needs Plex 1.43.4 or newer. Update Plex."
    assert caught.value.state is Capability.UNSUPPORTED_SCHEMA


def test_blobs_file_not_ready_blocks_write(guarded, monkeypatch):
    db, _, _ = guarded

    def checks(self, *, deadline):
        if self._path().endswith(".blobs.db"):
            return CapabilityReport(Capability.UNREACHABLE, "Plex doesn't have its database open")
        return READY

    monkeypatch.setattr(LocalPlexDb, "file_checks", checks)
    assert db.file_checks(deadline=1e12).state is Capability.UNREACHABLE
    with pytest.raises(PublishError, match="doesn't have its database open") as caught:
        _write(db)
    assert caught.value.state is Capability.UNREACHABLE
    with sqlite3.connect(db.blobs._path()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM blobs").fetchone()[0] == 0
    conn.close()


def test_file_checks_use_voice_wording(guarded):
    db, _, _ = guarded
    report = db.file_checks(deadline=1e12)
    assert not report.ready
    assert "arkers" not in report.message


def test_non_wal_refused(guarded, monkeypatch):
    db, _, _ = guarded
    _ready(monkeypatch, db)
    with sqlite3.connect(db.blobs._path()) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
    conn.close()
    with pytest.raises(PublishError, match="Voice activity writes require") as caught:
        with db._blobs_database(read_only=False, deadline=1e12):
            pass
    assert caught.value.state is Capability.NEEDS_LOCAL_DB


def test_non_wal_library_refused(guarded, monkeypatch):
    db, _, _ = guarded
    _ready(monkeypatch, db)
    with sqlite3.connect(db._path()) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
    conn.close()
    with pytest.raises(PublishError, match="Voice activity writes require"):
        with db._database(read_only=False, deadline=1e12):
            pass


def test_capability_checks_both_schemas(guarded, monkeypatch):
    db, _, _ = guarded
    _ready(monkeypatch, db)
    assert db.capability(deadline=1e12).ready
    with sqlite3.connect(db.blobs._path()) as conn:
        conn.execute("CREATE TRIGGER b AFTER INSERT ON blobs BEGIN SELECT 1; END")
    conn.close()
    report = db.capability(deadline=1e12)
    assert report.state is Capability.UNSUPPORTED_SCHEMA and "trigger on blobs" in report.message


def _plex_shows(server, *, flag, part_id="1"):
    root = Element("MediaContainer")
    media = SubElement(SubElement(root, "Video"), "Media", hasVoiceActivity=flag)
    SubElement(media, "Part", id=part_id, file=FILE)
    server._connect.return_value.query.return_value = root


def test_verify_parts_shown_and_not_shown(guarded, monkeypatch):
    db, _, server = guarded
    _ready(monkeypatch, db)
    monkeypatch.setattr(db, "_identity", MagicMock())
    part = plex_db.VoicePart(1, 1, 1, 1, FILE, "h", None, None, 10000, None, (), None, None)
    _plex_shows(server, flag="1")
    db.verify_parts([part])
    _plex_shows(server, flag="0")
    with pytest.raises(PublishError, match="doesn't show it") as caught:
        db.verify_parts([part])
    assert caught.value.state is Capability.UNREACHABLE
    _plex_shows(server, flag="1", part_id="2")
    with pytest.raises(PublishError, match="doesn't show it"):
        db.verify_parts([part])
    server._connect.return_value.query.side_effect = ConnectionError("token=secret")
    with pytest.raises(PublishError, match="didn't answer") as caught:
        db.verify_parts([part])
    assert "secret" not in str(caught.value)


@pytest.mark.parametrize("server_type", [ServerType.EMBY, ServerType.JELLYFIN])
def test_emby_and_jellyfin_refused(guarded, server_type):
    _, cfg, server = guarded
    cfg.type = server_type
    with pytest.raises(PublishError, match="requires a Plex server") as caught:
        create_voice_db(cfg, server)
    assert caught.value.state is Capability.MISCONFIGURED
    assert voice_capability(server, cfg).state is Capability.MISCONFIGURED


def test_missing_folder_refused(guarded):
    _, cfg, server = guarded
    cfg.output = {}
    with pytest.raises(PublishError, match="config folder"):
        GuardedVoiceDb(cfg, server)


def test_a_node_switched_on_never_falls_back_to_the_local_folder(guarded):
    _, cfg, server = guarded
    cfg.markers = {"plex": {"agent": {"enabled": True}}}
    with pytest.raises(PublishError, match="Plex database node"):
        create_voice_db(cfg, server)
