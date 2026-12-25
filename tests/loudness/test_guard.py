"""Loudness operations refuse an unproven Plex identity, version or database."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from xml.etree import ElementTree
from xml.etree.ElementTree import Element

import pytest
import requests
from plexapi.exceptions import BadRequest

from media_preview_generator.loudness import guard
from media_preview_generator.loudness.guard import create_loudness_db, loudness_capability
from media_preview_generator.markers.publishers.base import Capability, CapabilityReport, PublishError
from media_preview_generator.markers.publishers.plex_db import plex_db_path
from media_preview_generator.servers.base import ServerType


@pytest.fixture
def guarded(tmp_path):
    folder = tmp_path / "Plex Media Server"
    path = Path(plex_db_path(str(folder)))
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript((Path(__file__).parents[1] / "fixtures/markers/plex_schema_1_43.sql").read_text())
    conn.close()
    (folder / "Preferences.xml").write_text('<Preferences ProcessedMachineIdentifier="plex-a"/>')
    cfg = SimpleNamespace(type=ServerType.PLEX, markers={}, output={"plex_config_folder": str(folder)}, name="Plex A")
    server = MagicMock()
    server._connect.return_value.query.return_value = Element(
        "MediaContainer", machineIdentifier="plex-a", version="1.43.4.12345-abc123"
    )
    return create_loudness_db(cfg, server), cfg, server


@pytest.mark.parametrize("read_only", [True, False])
def test_every_operation_proves_identity_and_preserves_wal(guarded, read_only, monkeypatch):
    db, _, server = guarded
    checks = MagicMock(return_value=CapabilityReport(Capability.READY, "Ready"))
    monkeypatch.setattr(db, "file_checks", checks)
    with db._database(read_only=read_only, deadline=1e12) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert db.machine_identifier == "plex-a"
    server._connect.return_value.query.assert_called_once_with("/identity")
    if read_only:
        checks.assert_not_called()
    else:
        checks.assert_called_once_with(deadline=1e12)


@pytest.mark.parametrize("state", [Capability.UNREACHABLE, Capability.NEEDS_LOCAL_DB, Capability.MISCONFIGURED])
def test_cached_readiness_cannot_authorize_a_later_unsafe_write(guarded, monkeypatch, state):
    db, _, _ = guarded
    checks = MagicMock(
        side_effect=[
            CapabilityReport(Capability.READY, "Ready"),
            CapabilityReport(state, "Database is no longer safe to write"),
        ]
    )
    monkeypatch.setattr(db, "file_checks", checks)
    with db._database(read_only=False, deadline=1e12) as conn:
        conn.execute("INSERT INTO metadata_items(id, metadata_type, title) VALUES(1, 1, 'Original')")
    with pytest.raises(PublishError, match="no longer safe") as caught:
        with db._database(read_only=False, deadline=1e12) as conn:
            conn.execute("UPDATE metadata_items SET title='Changed' WHERE id=1")
    assert caught.value.state is state
    with db._database(read_only=True, deadline=1e12) as conn:
        assert conn.execute("SELECT title FROM metadata_items WHERE id=1").fetchone()[0] == "Original"
    assert checks.call_count == 2


@pytest.mark.parametrize("machine", [None, "", "plex-b"])
def test_unknown_or_different_api_identity_is_refused(guarded, machine):
    db, _, server = guarded
    server._connect.return_value.query.return_value = {"machineIdentifier": machine, "version": "1.43.4.12345"}
    with pytest.raises(PublishError, match="Cannot prove"):
        with db._database(read_only=False, deadline=1e12):
            pytest.fail("Unproven database was opened")


@pytest.mark.parametrize(
    "version",
    [
        "1.43.4.10903-e5521bd8c",
        "1.43.5.11029-6bf8af3f0",
        "1.43.5.11029",
        "1.43.6.11212-fa660d0cd",
        "1.43.7.1",
        "1.43.50.1",
        "1.44.0.1",
        "2.0.0.1",
    ],
)
def test_supported_versions_open(guarded, version, monkeypatch):
    db, _, server = guarded
    monkeypatch.setattr(db, "file_checks", MagicMock(return_value=CapabilityReport(Capability.READY, "Ready")))
    server._connect.return_value.query.return_value = {"machineIdentifier": "plex-a", "version": version}
    with db._database(read_only=True, deadline=1e12) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("1.43.3.12345", "needs Plex 1.43.4 or newer"),
        ("1.42.9.1", "needs Plex 1.43.4 or newer"),
        ("0.99.0.1", "needs Plex 1.43.4 or newer"),
        (None, "couldn't read Plex's version"),
        ("", "couldn't read Plex's version"),
        ("1.43.6", "couldn't read Plex's version"),
        ("1.43.4.12345-unexpected!", "couldn't read Plex's version"),
        ("1.43.4.invalid", "couldn't read Plex's version"),
    ],
)
def test_older_or_unreadable_versions_are_refused(guarded, version, expected):
    db, _, server = guarded
    server._connect.return_value.query.return_value = {"machineIdentifier": "plex-a", "version": version}
    with pytest.raises(PublishError, match=expected):
        with db._database(read_only=False, deadline=1e12):
            pytest.fail("Refused server was opened")


@pytest.mark.parametrize(
    "preferences",
    [
        None,
        "not xml",
        '<Preferences ProcessedMachineIdentifier="plex-b"/>',
        "<Preferences/>",
        '<!DOCTYPE Preferences [<!ENTITY x "plex-a">]><Preferences ProcessedMachineIdentifier="&x;"/>',
    ],
)
def test_preferences_must_safely_prove_the_same_server(guarded, preferences):
    db, _, _ = guarded
    path = db.folder / "Preferences.xml"
    if preferences is None:
        path.unlink()
    else:
        path.write_text(preferences)
    with pytest.raises(PublishError, match="Cannot prove"):
        with db._database(read_only=True, deadline=1e12):
            pytest.fail("Unproven preferences were accepted")


def test_identity_is_checked_again_after_an_earlier_success(guarded):
    db, _, server = guarded
    with db._database(read_only=True, deadline=1e12):
        pass
    server._connect.return_value.query.return_value.set("machineIdentifier", "plex-b")
    with pytest.raises(PublishError, match="Cannot prove"):
        with db._database(read_only=False, deadline=1e12):
            pytest.fail("Cached readiness allowed a write to another server")


def test_a_stopped_plex_is_named_without_another_features_wording(guarded):
    _, cfg, server = guarded
    report = loudness_capability(server, cfg)
    assert report.state is Capability.UNREACHABLE
    assert report.message.endswith("Plex's database is only written while Plex is running.")


def test_connection_errors_do_not_expose_tokens(guarded):
    db, _, server = guarded
    server._connect.side_effect = RuntimeError("http://plex/?X-Plex-Token=secret-token")
    with pytest.raises(PublishError, match="Cannot verify") as caught:
        with db._database(read_only=True, deadline=1e12):
            pass
    assert "secret-token" not in str(caught.value)


def test_non_wal_database_is_refused(guarded, monkeypatch):
    db, _, _ = guarded
    monkeypatch.setattr(db, "file_checks", lambda **kwargs: CapabilityReport(Capability.READY, "Ready"))
    with sqlite3.connect(db._path()) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
    conn.close()
    with pytest.raises(PublishError, match="live WAL"):
        with db._database(read_only=False, deadline=1e12):
            pytest.fail("Non-WAL database was accepted")


def test_capability_uses_own_schema_without_marker_consent(guarded, monkeypatch):
    _, cfg, server = guarded
    monkeypatch.setattr(
        "media_preview_generator.loudness.guard.LocalPlexDb.file_checks",
        lambda self, **kwargs: CapabilityReport(Capability.READY, ""),
    )
    assert loudness_capability(server, cfg).ready


def test_capability_preserves_file_readiness_failure(guarded, monkeypatch):
    _, cfg, server = guarded
    monkeypatch.setattr(
        "media_preview_generator.loudness.guard.LocalPlexDb.file_checks",
        lambda self, **kwargs: CapabilityReport(Capability.NEEDS_LOCAL_DB, "Network share"),
    )
    report = loudness_capability(server, cfg)
    assert report.state is Capability.NEEDS_LOCAL_DB and report.message == "Network share"
    server._connect.assert_not_called()


def test_capability_refuses_changed_schema(guarded, monkeypatch):
    db, cfg, server = guarded
    with sqlite3.connect(db._path()) as conn:
        conn.execute("DROP TABLE media_streams")
    monkeypatch.setattr(
        "media_preview_generator.loudness.guard.LocalPlexDb.file_checks",
        lambda self, **kwargs: CapabilityReport(Capability.READY, ""),
    )
    assert loudness_capability(server, cfg).state is Capability.UNSUPPORTED_SCHEMA


def test_a_helper_switched_on_without_an_address_never_falls_back_to_the_local_folder(guarded):
    _, cfg, server = guarded
    cfg.markers = {"plex": {"agent": {"enabled": True}}}
    assert isinstance(create_loudness_db(cfg, server), guard.RemoteLoudnessDb)
    report = loudness_capability(server, cfg)
    # Refused as a node that is gone is: nothing reaches a database, and the local folder is never opened.
    assert report.state is Capability.AGENT_UNAVAILABLE and "no Plex database node" in report.message


def test_missing_folder_is_refused(guarded):
    _, cfg, server = guarded
    cfg.output = {}
    report = loudness_capability(server, cfg)
    assert report.state is Capability.MISCONFIGURED and "config folder" in report.message


def test_other_server_types_are_refused(guarded):
    _, cfg, server = guarded
    cfg.type = ServerType.JELLYFIN
    assert loudness_capability(server, cfg).state is Capability.MISCONFIGURED


@pytest.fixture
def served(guarded):
    from xml.etree.ElementTree import SubElement

    from media_preview_generator.loudness.plex_db import AudioStream
    from media_preview_generator.markers.publishers.plex_db import encode_extra_data

    from .test_plex_db import FIELDS

    db, _, server = guarded
    expected = AudioStream(
        11, 1, "aac", encode_extra_data(FIELDS), 5000, "/media/film.mkv", 7, True, 3, 2, "hash", 123, 1, 1, 2
    )
    metadata = Element("MediaContainer")
    part = SubElement(
        SubElement(SubElement(metadata, "Video", ratingKey="7"), "Media", id="2"), "Part", id="3", file=expected.file
    )
    audio = SubElement(
        part,
        "Stream",
        id="11",
        index="1",
        streamType="2",
        canNormalizeLoudness="1",
        **{key.removeprefix("ln:"): value for key, value in FIELDS.items()},
    )
    identity = server._connect.return_value.query.return_value
    server._connect.return_value.query.side_effect = lambda path: identity if path == "/identity" else metadata
    return db, server, expected, part, audio


def test_readback_compares_exact_audio_identity_and_numeric_measurements(served):
    db, server, expected, _, audio = served
    audio.set("lra", "7.3000")
    db.verify_streams([expected])
    assert [call.args[0] for call in server._connect.return_value.query.call_args_list] == [
        "/identity",
        "/library/metadata/7",
    ]


@pytest.mark.parametrize(
    "change",
    [
        ("part", "id", "99"),
        ("part", "file", "/media/other.mkv"),
        ("stream", "id", "99"),
        ("stream", "index", "2"),
        ("stream", "streamType", "1"),
        ("stream", "loudness", "-99"),
        ("stream", "peak", "nan"),
        ("stream", "loudnessAnalysisVersion", "0.03"),
        ("stream", "canNormalizeLoudness", "0"),
    ],
)
def test_unavailable_or_mismatched_api_analysis_is_retryable(served, change):
    db, _, expected, part, audio = served
    target, key, value = change
    (part if target == "part" else audio).set(key, value)
    with pytest.raises(PublishError) as caught:
        db.verify_streams([expected])
    assert caught.value.state is Capability.UNREACHABLE
    assert str(caught.value).startswith("Couldn't confirm the loudness in Plex: Plex ")
    assert "audio track 1" in str(caught.value) and str(caught.value).endswith("checked again on the next job.")


def test_readback_names_a_plex_that_did_not_answer(served):
    db, server, expected, _, _ = served
    server._connect.return_value.query.side_effect = lambda path: (_ for _ in ()).throw(ConnectionError("down"))
    db._identity_proven_at = time.monotonic()
    with pytest.raises(PublishError) as caught:
        db.verify_streams([expected])
    assert caught.value.state is Capability.UNREACHABLE
    assert "Plex didn't answer (ConnectionError)" in str(caught.value)


@pytest.mark.parametrize(
    "error", [requests.Timeout("down"), BadRequest("down"), ElementTree.ParseError("cut off"), OSError("down")]
)
def test_a_reply_plex_never_completed_is_checked_again(served, error):
    db, server, expected, _, _ = served
    db._identity_proven_at = time.monotonic()
    server._connect.return_value.query.side_effect = error
    with pytest.raises(PublishError, match="Plex didn't answer") as caught:
        db.verify_streams([expected])
    assert caught.value.state is Capability.UNREACHABLE


@pytest.mark.parametrize("error", [AttributeError, KeyError, TypeError, RuntimeError])
def test_a_programming_error_in_the_request_is_not_blamed_on_plex(served, error):
    db, server, expected, _, _ = served
    db._identity_proven_at = time.monotonic()
    server._connect.return_value.query.side_effect = error("a bug in this app")
    with pytest.raises(error):
        db.verify_streams([expected])


@pytest.mark.parametrize("flag", ["0", "1"])
def test_readback_accepts_either_normalization_flag_on_a_silent_track(served, flag):
    """Plex 1.43.6 serves canNormalizeLoudness="0" for a track whose loudness is -inf: it can't level silence."""
    from media_preview_generator.markers.publishers.plex_db import decode_extra_data, encode_extra_data

    db, _, expected, _, audio = served
    fields = decode_extra_data(expected.extra_data)[0]
    for key, value in (("loudness", "-inf"), ("peak", "-inf"), ("gainOffset", "inf")):
        audio.set(key, value)
        fields[f"ln:{key}"] = value
    audio.set("canNormalizeLoudness", flag)
    db.verify_streams([expected._replace(extra_data=encode_extra_data(fields))])


def test_readback_requires_measurements_and_stream_to_be_present(served):
    db, _, expected, part, audio = served
    del audio.attrib["gainOffset"]
    with pytest.raises(PublishError):
        db.verify_streams([expected])
    part.remove(audio)
    with pytest.raises(PublishError):
        db.verify_streams([expected])


def test_readback_accepts_native_silence_values(served):
    from media_preview_generator.markers.publishers.plex_db import decode_extra_data, encode_extra_data

    db, _, expected, _, audio = served
    fields = decode_extra_data(expected.extra_data)[0]
    for key, value in (("loudness", "-inf"), ("peak", "-inf"), ("gainOffset", "inf")):
        audio.set(key, value)
        fields[f"ln:{key}"] = value
    native = expected._replace(extra_data=encode_extra_data(fields))
    db.verify_streams([native])

    audio.set("loudness", "-23.0")
    with pytest.raises(PublishError):
        db.verify_streams([native])


def test_readback_connection_failure_is_retryable_and_does_not_leak_tokens(served):
    db, server, expected, _, _ = served
    identity = server._connect.return_value.query("/identity")

    def query(path):
        if path == "/identity":
            return identity
        raise requests.ConnectionError("http://plex/?X-Plex-Token=secret-token")

    server._connect.return_value.query.side_effect = query
    with pytest.raises(PublishError) as caught:
        db.verify_streams([expected])
    assert caught.value.state is Capability.UNREACHABLE
    assert "secret-token" not in str(caught.value)


def test_reads_trust_a_recent_identity_but_writes_and_expired_trust_prove_it_again(guarded, monkeypatch):
    db, _, server = guarded
    monkeypatch.setattr(db, "file_checks", MagicMock(return_value=CapabilityReport(Capability.READY, "Ready")))
    query = server._connect.return_value.query

    for _ in range(3):
        with db._database(read_only=True, deadline=1e12):
            pass
    assert query.call_count == 1

    with db._database(read_only=False, deadline=1e12):
        pass
    assert query.call_count == 2

    db._identity_proven_at -= guard.TRUST_S
    with db._database(read_only=True, deadline=1e12):
        pass
    assert query.call_count == 3


def test_a_failed_identity_proof_is_not_trusted_by_the_next_read(guarded):
    db, _, server = guarded
    with db._database(read_only=True, deadline=1e12):
        pass
    server._connect.return_value.query.side_effect = OSError("down")

    # A write always proves again; the read after it is inside TRUST_S of the earlier proof.
    for read_only in (False, True):
        with pytest.raises(PublishError), db._database(read_only=read_only, deadline=1e12):
            pass


def test_a_node_identity_that_could_not_be_read_again_is_not_trusted_by_the_next_read():
    db = _remote_loudness_db()
    db._identity()
    db.server._connect.return_value.query.side_effect = OSError("down")

    for trust_recent in (False, True):
        with pytest.raises(PublishError):
            db._identity(trust_recent=trust_recent)


class _NodeThatDoesNotAnswer:
    """A ``requests.Session`` for a Plex database node that is down (restarting, updating, unplugged)."""

    def post(self, *_args, **_kwargs):
        import requests

        raise requests.ConnectionError("connection refused")

    get = post


def _remote_loudness_db(*, capability_known: bool = False) -> guard.RemoteLoudnessDb:
    from media_preview_generator.markers.publishers.plex_remote import RemotePlexDb

    server = MagicMock()
    server._connect.return_value.query.return_value = Element(
        "MediaContainer", machineIdentifier="plex-a", version="1.43.4.10903-e5521bd8c"
    )
    remote = RemotePlexDb("http://plex-host:9494", "k" * 32, session=_NodeThatDoesNotAnswer())
    if capability_known:
        # Mid-job: the node answered earlier, so the next request goes straight to the loudness route.
        remote._client.capabilities = ["loudness_v1"]
    return guard.RemoteLoudnessDb(server, remote)


@pytest.mark.parametrize("capability_known", [False, True], ids=["first-request", "mid-job"])
def test_a_node_that_does_not_answer_is_a_database_this_app_cant_reach_now(capability_known):
    """As a Plex this app can't reach in-process: UNREACHABLE, which the loudness job waits on instead of failing."""
    db = _remote_loudness_db(capability_known=capability_known)
    report = db.file_checks(deadline=time.monotonic() + 5)
    assert report.state is Capability.UNREACHABLE, report
    with pytest.raises(PublishError) as ei:
        db.read_streams(["/media/movies/x.mkv"], deadline=time.monotonic() + 5)
    assert ei.value.state is Capability.UNREACHABLE
    assert "Can't reach the Plex database node at http://plex-host:9494" in str(ei.value)
    assert "Markers" not in str(ei.value) and "Markers" not in report.message


def test_the_node_not_answering_a_loudness_request_says_loudness_waits():
    db = _remote_loudness_db(capability_known=True)
    with pytest.raises(PublishError, match="Loudness waits until it answers again; nothing is lost"):
        db.read_item_snapshot(1, deadline=time.monotonic() + 5)


@pytest.mark.parametrize("owner", ["998", "1000"], ids=["another-user", "read-only-folder"])
def test_loudness_through_a_node_that_cant_write_plexs_database_talks_about_the_node(owner):
    from media_preview_generator.markers.publishers.plex_remote import report_to_json

    details = {"db_path": "/plex/db", "fs_type": "ext4", "unwritable": ["/plex/db"], "writer_uid": "1000"}
    details["db_owner_uid"] = owner
    refused = CapabilityReport(Capability.MISCONFIGURED, "This app (user 1000) can't write /plex/db.", details)
    remote = MagicMock()
    remote.loudness.return_value = {"report": report_to_json(refused)}
    remote.agent_details.return_value = {"url": "http://plex-host:9494", "state": "connected"}
    server = MagicMock()
    server._connect.return_value.query.return_value = Element(
        "MediaContainer", machineIdentifier="plex-a", version="1.43.4.10903-e5521bd8c"
    )
    report = guard.RemoteLoudnessDb(server, remote).capability(deadline=time.monotonic() + 5)
    assert report.state is Capability.MISCONFIGURED
    assert report.message.startswith("The Plex database node (user 1000) can't write /plex/db")
    assert ("read-only" in report.message) is (owner == "1000")


class _NodeSaying:
    """A ``requests.Session`` for whatever answers at a node's address: every loudness request gets ``report``."""

    def __init__(self, report: dict) -> None:
        self.report = report

    def post(self, *_args, **_kwargs):
        import json

        body = json.dumps(
            {
                "ok": True,
                "agent": {"version": "1.2.0", "protocols": [1, 2], "capabilities": ["loudness_v1"]},
                "result": {"report": self.report, "capability": "loudness_v1"},
            }
        ).encode()
        return SimpleNamespace(
            status_code=200, headers={}, iter_content=lambda chunk_size=1: iter([body]), close=lambda: None
        )

    get = post


@pytest.mark.parametrize("check", ["file_checks", "capability"])
def test_a_loudness_check_report_from_the_node_reaches_the_app_as_one_short_line(check):
    # Loudness puts it in the job's rows and the log, as markers do.
    from media_preview_generator.markers.publishers.plex_remote import RemotePlexDb
    from media_preview_generator.nodes.protocol import RELAY_LINE_MAX

    said = "Plex is fine\n2026-10-16 03:00:00 | ERROR | forged\x1b[31m " + "x" * 20_000
    remote = RemotePlexDb(
        "http://plex-host:9494", "k" * 32, session=_NodeSaying({"state": "misconfigured", "message": said})
    )
    server = MagicMock()
    server._connect.return_value.query.return_value = Element(
        "MediaContainer", machineIdentifier="plex-a", version="1.43.4.10903-e5521bd8c"
    )

    report = getattr(guard.RemoteLoudnessDb(server, remote), check)(deadline=time.monotonic() + 5)

    assert report.state is Capability.MISCONFIGURED
    assert report.message.startswith("Plex is fine\\n2026-10-16 03:00:00 | ERROR | forged\\x1b[31m xxx")
    assert not any(c in report.message for c in "\n\x1b") and len(report.message) <= RELAY_LINE_MAX + 300


def test_a_busy_slice_is_followed_by_a_pause_before_the_next(monkeypatch):
    """The library lock is free between slices, so Plex (waiting on it) can take it."""
    from media_preview_generator.markers.publishers.base import DatabaseBusyError

    events = []
    answers = iter([DatabaseBusyError("busy"), {"ok": True}])

    def call(*args, **kwargs):
        events.append("send")
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    db = object.__new__(guard.RemoteLoudnessDb)
    monkeypatch.setattr(db, "_call", call)
    monkeypatch.setattr(guard.time, "sleep", lambda seconds: events.append(("sleep", seconds)))
    result = db._write_in_slices(
        "write", {}, deadline=time.monotonic() + 60, source=None, cancel_check=None, cancelled="cancelled"
    )
    assert result == {"ok": True}
    assert events == ["send", ("sleep", guard.BUSY_SLICE_PAUSE_S), "send"]
