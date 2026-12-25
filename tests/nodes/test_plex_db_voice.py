"""Voice activity through a Plex database node: the node runs the app's own voice reads and writes on Plex's machine.

Both halves are real: Plex-shaped WAL databases (library and blobs) in a node's Plex folder, the role mounted on a bare
Flask app, and the app's ``RemoteVoiceDb`` reaching it through ``AgentClient`` (in-process, via ``FlaskSession``).
"""

from __future__ import annotations

import base64
import random
import sqlite3
import time
from pathlib import Path
from unittest.mock import MagicMock
from xml.etree.ElementTree import Element

import pytest

from media_preview_generator.loudness.plex_db import SourceChangedError
from media_preview_generator.markers.publishers import plex_db
from media_preview_generator.markers.publishers.base import Capability, DatabaseBusyError
from media_preview_generator.markers.publishers.plex_remote import RemotePlexDb
from media_preview_generator.nodes.server import plex_db as plex_db_role
from media_preview_generator.nodes.server.app import MAX_REQUEST_BODY_BYTES
from media_preview_generator.voice import blob as voice_blob
from media_preview_generator.voice import plex_db as voice_db
from media_preview_generator.voice.guard import RemoteVoiceDb, VoicePlexDb
from tests.markers.test_plex_db_publisher import _mountinfo
from tests.nodes.plex_db_harness import AUTH, NODE_URL, TOKEN, FlaskSession, node_app
from tests.voice.conftest import FILE, FIXTURES, _build, make_blob, query

MACHINE = "plex-a"
VERSION = "1.43.6.11212-abc123"
IDENTITY = {"machine_identifier": MACHINE, "pms_version": VERSION}


def _deadline() -> float:
    import time

    return time.monotonic() + 10


@pytest.fixture(autouse=True)
def plex_holds_the_database(monkeypatch):
    """Stand in for Plex having both databases open through these paths (the role's lock proof)."""
    monkeypatch.setattr(plex_db, "shm_lock_held_elsewhere", lambda _db, **_kw: True)


def _plex_folder(root: Path) -> Path:
    """A Plex config folder with one movie part (id 1): Japanese then English audio, in a library and blobs db."""
    folder = root / "Plex Media Server"
    lib, blobs = Path(plex_db.plex_db_path(str(folder))), Path(plex_db.plex_blobs_db_path(str(folder)))
    _build(lib, FIXTURES / "markers/plex_schema_1_43.sql", FIXTURES / "voice/plex_voice_schema_1_43_6.sql")
    _build(blobs, FIXTURES / "voice/plex_blobs_schema_1_43_6.sql")
    conn = sqlite3.connect(lib)
    conn.execute("INSERT INTO metadata_items (id, metadata_type, title) VALUES (1, 1, 'Film')")
    conn.execute("INSERT INTO media_items (id, metadata_item_id, duration) VALUES (1, 1, 10500)")
    conn.execute(
        "INSERT INTO media_parts (id, media_item_id, file, hash, size, updated_at) VALUES (1, 1, ?, 'abc', 4096, 1000)",
        (FILE,),
    )
    conn.executemany(
        'INSERT INTO media_streams (id, stream_type_id, "index", codec, language, media_part_id, media_item_id) '
        "VALUES (?, ?, ?, ?, ?, 1, 1)",
        [(11, 2, 1, "aac", "ja"), (12, 2, 2, "ac3", "en"), (21, 3, 3, "srt", "en")],
    )
    conn.execute("INSERT INTO accounts (id, name, default_audio_language) VALUES (1, 'owner', 'en')")
    conn.commit()
    conn.close()
    (folder / "Preferences.xml").write_text(f'<Preferences ProcessedMachineIdentifier="{MACHINE}"/>')
    return folder


@pytest.fixture
def folder(tmp_path):
    return _plex_folder(tmp_path / "node")


@pytest.fixture
def node(folder, tmp_path):
    return node_app(str(folder), mountinfo_path=_mountinfo(tmp_path)).test_client()


def _plex() -> MagicMock:
    server = MagicMock()
    server._connect.return_value.query.return_value = Element(
        "MediaContainer", machineIdentifier=MACHINE, version=VERSION
    )
    return server


def _remote(node) -> tuple[RemoteVoiceDb, FlaskSession]:
    session = FlaskSession(node)
    return RemoteVoiceDb(_plex(), RemotePlexDb(NODE_URL, TOKEN, session=session)), session


def _local(folder: Path, tmp_path: Path) -> VoicePlexDb:
    return VoicePlexDb(
        str(folder), label="local", identity=lambda: (MACHINE, VERSION), mountinfo_path=_mountinfo(tmp_path)
    )


def _post(node, operation: str, body: dict):
    return node.post(f"/v1/voice/{operation}", json={**IDENTITY, "deadline_s": 5, **body}, headers=AUTH)


def test_each_operation_round_trip(node, folder, tmp_path):
    db, session = _remote(node)
    assert db.file_checks(deadline=_deadline()).state is Capability.READY
    assert db.capability(deadline=_deadline()).state is Capability.READY

    parts, in_plex = db.read_parts([FILE, "/other.mkv"], deadline=_deadline())
    local_parts, _ = voice_db.read_parts(_local(folder, tmp_path), [FILE], deadline=_deadline())
    assert in_plex is True and parts == local_parts
    assert [track.language for track in parts[0].tracks] == ["ja", "en"]
    assert db.read_parts(["/other.mkv"], deadline=_deadline()) == ([], False)

    assert db.blob_part_ids(deadline=_deadline()) == frozenset()
    blob = make_blob()
    assert db.write_part(1, blob, deadline=_deadline(), expected=parts[0]) is True
    assert db.blob_part_ids(deadline=_deadline()) == frozenset({1})
    assert query(Path(plex_db.plex_blobs_db_path(str(folder))), "SELECT blob FROM blobs") == [(blob,)]
    # A second write finds the part done and changes nothing.
    done, _ = db.read_parts([FILE], deadline=_deadline())
    assert db.write_part(1, make_blob(speech=(5,)), deadline=_deadline(), expected=done[0]) is False
    assert query(Path(plex_db.plex_blobs_db_path(str(folder))), "SELECT blob FROM blobs") == [(blob,)]
    assert {
        "/v1/voice/file_checks",
        "/v1/voice/check",
        "/v1/voice/parts",
        "/v1/voice/blob_ids",
        "/v1/voice/write",
    } <= set(session.paths)


def test_unknown_operation_400(node):
    answer = _post(node, "delete", {})
    assert answer.status_code == 400 and "Unknown voice activity operation" in answer.get_json()["error"]["message"]


def test_a_changed_source_is_refused_with_its_own_type(node, folder):
    db, _ = _remote(node)
    parts, _ = db.read_parts([FILE], deadline=_deadline())
    conn = sqlite3.connect(plex_db.plex_db_path(str(folder)))
    conn.execute("UPDATE media_parts SET hash = 'replaced' WHERE id = 1")
    conn.commit()
    conn.close()
    # The type survives the trip: the job retries a changed source later instead of failing the file.
    with pytest.raises(SourceChangedError):
        db.write_part(1, make_blob(), deadline=_deadline(), expected=parts[0])
    assert query(Path(plex_db.plex_blobs_db_path(str(folder))), "SELECT count(*) FROM blobs") == [(0,)]


def test_identity_mismatch_refused(node):
    # A request naming another Plex is refused before it reads anything.
    answer = node.post(
        "/v1/voice/parts",
        json={"machine_identifier": "plex-b", "pms_version": VERSION, "plex_paths": [FILE], "deadline_s": 5},
        headers=AUTH,
    )
    assert answer.status_code == 409 and answer.get_json()["error"]["state"] == Capability.MISCONFIGURED.value


def test_a_write_for_another_plex_is_refused(node, folder):
    answer = _post(node, "write", _write_body(node, machine_identifier="plex-b"))
    assert answer.status_code == 409 and answer.get_json()["error"]["state"] == Capability.MISCONFIGURED.value
    assert query(Path(plex_db.plex_blobs_db_path(str(folder))), "SELECT count(*) FROM blobs") == [(0,)]


def _write_body(node, **changes) -> dict:
    db, _ = _remote(node)
    part = db.read_parts([FILE], deadline=_deadline())[0][0]
    body = {
        "part_id": 1,
        "blob_b64": base64.b64encode(make_blob()).decode(),
        "expected": voice_db.part_to_json(part),
        "replace_own": None,
    }
    return {**body, **changes}


def test_oversize_blob_refused(node, folder):
    for size in (voice_db_max() + 1, 4 * voice_db_max()):
        body = _write_body(node, blob_b64=base64.b64encode(b"\0" * size).decode())
        answer = _post(node, "write", body)
        assert answer.status_code in (400, 413), size
    assert query(Path(plex_db.plex_blobs_db_path(str(folder))), "SELECT count(*) FROM blobs") == [(0,)]


def test_the_largest_map_fits_in_a_request():
    """The node promised 1 MiB while the server refused any body over 512 KB."""
    week = random.Random(8).choices((False, True), k=voice_blob.MAX_SECONDS)

    assert len(voice_blob.encode(week)) <= voice_db_max()
    assert 4 * ((voice_db_max() + 2) // 3) < MAX_REQUEST_BODY_BYTES - 64 * 1024


def test_the_refusal_names_the_limit(node):
    body = _write_body(node, blob_b64=base64.b64encode(b"\0" * (voice_db_max() + 4)).decode())

    answer = _post(node, "write", body)

    assert "at most 320 KiB" in answer.get_data(as_text=True)


def voice_db_max() -> int:
    return plex_db_role.VOICE_MAX_BLOB_BYTES


@pytest.mark.parametrize(
    ("operation", "changes"),
    [
        ("parts", {"plex_paths": "x"}),
        ("parts", {"plex_paths": []}),
        ("parts", {"plex_paths": ["/a"] * (plex_db_role.LOUDNESS_MAX_PATHS + 1)}),
        ("parts", {"plex_paths": [1]}),
        ("write", {"part_id": "1"}),
        ("write", {"part_id": True}),
        ("write", {"part_id": 0}),
        ("write", {"blob_b64": 5}),
        ("write", {"blob_b64": "not base64!"}),
        ("write", {"blob_b64": ""}),
        ("write", {"expected": None}),
        ("write", {"expected": {"part_id": 1}}),
        ("write", {"replace_own": 7}),
    ],
)
def test_bad_types_400(node, folder, operation, changes):
    body = _write_body(node, **changes) if operation == "write" else changes
    answer = _post(node, operation, body)
    assert answer.status_code == 400
    assert query(Path(plex_db.plex_blobs_db_path(str(folder))), "SELECT count(*) FROM blobs") == [(0,)]


def test_a_part_that_is_not_a_part_is_refused_by_the_codec():
    good = voice_db.part_to_json(voice_db.VoicePart(1, 1, 1, 1, "/f", None, None, None, None, None, (), None, None))
    assert voice_db.part_from_json(good).part_id == 1
    for broken in ({**good, "part_id": True}, {**good, "tracks": [[1, 2, 3]]}, {**good, "size": "9"}, [], None):
        with pytest.raises(ValueError):
            voice_db.part_from_json(broken)


def test_write_order_same_as_local(node, folder, tmp_path):
    """The node's write leaves exactly what the in-process write leaves: blob, mark and cleared subtitle shifts."""
    other = _plex_folder(tmp_path / "local")
    for path in (folder, other):
        conn = sqlite3.connect(plex_db.plex_db_path(str(path)))
        conn.execute(
            "INSERT INTO media_stream_settings (media_stream_id, account_id, extra_data) VALUES (21, 1, ?)",
            ('{"at:autoOffset":"-500","at:autoOffsetVersion":"4"}',),
        )
        conn.commit()
        conn.close()
    blob = make_blob()
    remote, _ = _remote(node)
    parts, _ = remote.read_parts([FILE], deadline=_deadline())
    assert remote.write_part(1, blob, deadline=_deadline(), expected=parts[0]) is True
    local = _local(other, tmp_path)
    local_parts, _ = voice_db.read_parts(local, [FILE], deadline=_deadline())
    assert voice_db.write_part(local, 1, blob, deadline=_deadline(), expected=local_parts[0]) is True

    def state(path: Path) -> tuple:
        lib, blobs = Path(plex_db.plex_db_path(str(path))), Path(plex_db.plex_blobs_db_path(str(path)))
        return (
            query(lib, "SELECT extra_data FROM media_parts"),
            query(lib, "SELECT media_stream_id, extra_data FROM media_stream_settings ORDER BY media_stream_id"),
            query(blobs, "SELECT blob, linked_type, linked_id, blob_type FROM blobs"),
        )

    assert state(folder) == state(other)
    assert query(Path(plex_db.plex_db_path(str(folder))), "SELECT count(*) FROM media_stream_settings") == [(0,)]


def test_an_old_node_is_never_sent_a_voice_request(node):
    db, session = _remote(node)
    db._remote._client.capabilities = []
    db._remote._client.post = MagicMock()
    db._remote._client.ping = MagicMock()
    db._remote._client.version = "1.2.3"
    assert db.file_checks(deadline=_deadline()).state is Capability.PLUGIN_OUTDATED
    db._remote._client.post.assert_not_called()


def test_a_read_back_problem_reaches_the_app_as_written_but_unconfirmed(node, folder, monkeypatch):
    monkeypatch.setattr(voice_db, "_read_back", lambda *a, **k: "Plex's database doesn't show the mark")
    remote, _ = _remote(node)
    parts, _ = remote.read_parts([FILE], deadline=_deadline())
    with pytest.raises(voice_db.WrittenUnconfirmed, match="doesn't show the mark"):
        remote.write_part(1, make_blob(), deadline=_deadline(), expected=parts[0])
    assert len(query(Path(plex_db.plex_blobs_db_path(str(folder))), "SELECT blob FROM blobs")) == 1


def test_a_busy_slice_leaves_plex_databases_unchanged(node, folder, monkeypatch):
    monkeypatch.setattr(voice_db, "_swap_blob", lambda *a, **k: pytest.fail("blobs.db written while busy"))
    remote, _ = _remote(node)
    parts, _ = remote.read_parts([FILE], deadline=_deadline())
    holder = sqlite3.connect(plex_db.plex_db_path(str(folder)), isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(DatabaseBusyError):
            remote.write_part(1, make_blob(), deadline=time.monotonic() + 1.5, expected=parts[0])
    finally:
        holder.close()
    assert query(Path(plex_db.plex_blobs_db_path(str(folder))), "SELECT blob FROM blobs") == []
