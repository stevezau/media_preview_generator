"""Voice activity operations refuse an unproven Plex identity, version or database pair."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from xml.etree.ElementTree import Element, SubElement

import pytest

from media_preview_generator.markers.publishers.base import Capability, CapabilityReport, PublishError
from media_preview_generator.markers.publishers.plex_db import LocalPlexDb
from media_preview_generator.markers.publishers.plex_remote import RemotePlexDb
from media_preview_generator.servers.base import ServerType
from media_preview_generator.voice import plex_db
from media_preview_generator.voice.guard import GuardedVoiceDb, RemoteVoiceDb, create_voice_db, voice_capability
from tests.voice.conftest import FILE, build_plex_folder, execute, make_blob, query

READY = CapabilityReport(Capability.READY, "")


@pytest.fixture
def guarded(tmp_path):
    folder = build_plex_folder(tmp_path / "Plex Media Server")
    cfg = SimpleNamespace(type=ServerType.PLEX, markers={}, output={"plex_config_folder": str(folder)}, name="Plex A")
    server = MagicMock()
    server.connect.return_value.query.return_value = Element(
        "MediaContainer", machineIdentifier="plex-a", version="1.43.6.11212-abc123"
    )
    return create_voice_db(cfg, server), cfg, server


def _ready(monkeypatch, db):
    monkeypatch.setattr(db, "file_checks", MagicMock(return_value=READY))


def _write(db):
    parts = plex_db.read_parts(db, [FILE], deadline=1e12)
    return plex_db.write_part(db, 1, make_blob(seconds=10, speech=(1,)), deadline=1e12, expected=parts[0])


def test_identity_mismatch_refused(guarded, monkeypatch):
    db, _, server = guarded
    _ready(monkeypatch, db)
    server.connect.return_value.query.return_value = Element(
        "MediaContainer", machineIdentifier="plex-b", version="1.43.6.11212-abc123"
    )
    with pytest.raises(PublishError, match="belongs to the connected Plex") as caught:
        plex_db.read_parts(db, [FILE], deadline=1e12)
    assert caught.value.state is Capability.MISCONFIGURED
    assert db.capability(deadline=1e12).state is Capability.MISCONFIGURED


def test_a_write_proves_again_which_plex_the_files_belong_to(guarded, monkeypatch):
    db, _, server = guarded
    _ready(monkeypatch, db)
    parts = plex_db.read_parts(db, [FILE], deadline=1e12)
    # Re-pointed seconds after the read proved the identity: a read would still trust that proof, a write must not.
    server.connect.return_value.query.return_value = Element(
        "MediaContainer", machineIdentifier="plex-b", version="1.43.6.11212-abc123"
    )
    with pytest.raises(PublishError, match="belongs to the connected Plex") as caught:
        plex_db.write_part(db, 1, make_blob(seconds=10, speech=(1,)), deadline=1e12, expected=parts[0])
    assert caught.value.state is Capability.MISCONFIGURED
    assert query(Path(db.blobs._path()), "SELECT COUNT(*) FROM blobs") == [(0,)]
    assert query(Path(db._path()), "SELECT extra_data FROM media_parts") == [(None,)]


def test_old_plex_refused_with_voice_wording(guarded, monkeypatch):
    db, _, server = guarded
    _ready(monkeypatch, db)
    server.connect.return_value.query.return_value = Element(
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


def test_a_stopped_plex_is_named_without_another_features_wording(guarded):
    db, _, _ = guarded
    report = db.file_checks(deadline=1e12)
    assert not report.ready
    assert report.message.endswith("Plex's database is only written while Plex is running.")


def _out_of_wal(db, which):
    path = Path(db.blobs._path() if which == "blobs" else db._path())
    execute(path, "PRAGMA journal_mode=DELETE")


def _contents(db):
    return (
        query(Path(db._path()), "SELECT extra_data FROM media_parts"),
        query(Path(db.blobs._path()), "SELECT COUNT(*) FROM blobs"),
    )


@pytest.mark.parametrize("which", ["library", "blobs"])
def test_a_database_out_of_wal_mode_is_never_written(guarded, monkeypatch, which):
    db, _, _ = guarded
    _ready(monkeypatch, db)
    parts = plex_db.read_parts(db, [FILE], deadline=1e12)
    _out_of_wal(db, which)
    before = _contents(db)
    with pytest.raises(PublishError, match="Voice activity writes require") as caught:
        plex_db.write_part(db, 1, make_blob(seconds=10, speech=(1,)), deadline=1e12, expected=parts[0])
    assert caught.value.state is Capability.NEEDS_LOCAL_DB
    assert _contents(db) == before


@pytest.mark.parametrize("which", ["library", "blobs"])
def test_write_connections_refuse_a_database_out_of_wal_mode(guarded, monkeypatch, which):
    db, _, _ = guarded
    _ready(monkeypatch, db)
    _out_of_wal(db, which)
    with pytest.raises(PublishError, match="Voice activity writes require") as caught:
        with db._write_connections(deadline=1e12):
            pytest.fail("a database out of WAL mode was opened for writing")
    assert caught.value.state is Capability.NEEDS_LOCAL_DB


def test_a_schema_proof_another_thread_clears_is_read_only_once(guarded, monkeypatch):
    db, _, _ = guarded
    reads = iter([time.monotonic(), None])  # cleared right after the first look
    monkeypatch.setattr(
        type(db), "_schema_proven_at", property(lambda _: next(reads), lambda _, value: None), raising=False
    )

    db.check_schema_for_read(MagicMock())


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
    server.connect.return_value.query.return_value = root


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
    server.connect.return_value.query.side_effect = ConnectionError("token=secret")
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
    assert isinstance(create_voice_db(cfg, server), RemoteVoiceDb)
    # Refused as a node that is gone is: nothing reaches a database, and the local folder is never opened.
    report = voice_capability(server, cfg)
    assert report.state is Capability.AGENT_UNAVAILABLE and "no Plex database node" in report.message


class _Session:
    """A ``requests.Session`` for a node that is down, or one that answers from a script."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.posted: list[dict] = []

    def post(self, url, json=None, **_kwargs):
        self.posted.append({"url": url, "json": json})
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    get = post


def _remote(session, *, capabilities=(), version=None):
    server = MagicMock()
    server.connect.return_value.query.return_value = Element(
        "MediaContainer", machineIdentifier="plex-a", version="1.43.6.11212-abc123"
    )
    remote = RemotePlexDb("http://node:9494", "k" * 32, session=session)
    remote._client.capabilities = list(capabilities)
    remote._client.version = version or ""
    return RemoteVoiceDb(server, remote, server_name="Plex A"), session


def test_remote_old_node_says_update_to_1_3_0():
    ping = MagicMock(side_effect=lambda **_: None)
    db, session = _remote(_Session(), version="1.2.3")
    db._remote._client.ping = ping
    report = db.file_checks(deadline=time.monotonic() + 5)
    assert report.state is Capability.PLUGIN_OUTDATED
    assert "voice activity needs version 1.3.0 or newer. Update the node." in report.message
    with pytest.raises(PublishError, match="voice activity needs version 1.3.0 or newer") as caught:
        db.read_parts([FILE], deadline=time.monotonic() + 5)
    assert caught.value.state is Capability.PLUGIN_OUTDATED
    assert session.posted == []


def test_remote_unreachable_is_waiting():
    import requests

    db, _ = _remote(_Session(*[requests.ConnectionError("refused")] * 3), capabilities=["voice_v1"])
    assert db.file_checks(deadline=time.monotonic() + 5).state is Capability.UNREACHABLE
    # The node answered earlier in the job, so the next request goes straight to its route.
    db._remote._client.capabilities = ["voice_v1"]
    db._remote._client.version = "1.3.0"
    with pytest.raises(PublishError, match="Voice activity waits until it answers again; nothing is lost") as caught:
        db.blob_part_ids(deadline=time.monotonic() + 5)
    assert caught.value.state is Capability.UNREACHABLE
    assert "Loudness" not in str(caught.value)
