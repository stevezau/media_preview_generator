"""Voice activity is refused by a Plex database node that mustn't be used, and by one beside another Plex.

The node states and their words are ``test_plex_db_node_refusal.py``'s; this covers ``create_voice_db``, and the
switched-on node in a markers block that doesn't load, which voice activity and loudness still go through.
"""

from __future__ import annotations

import json
import time
from unittest.mock import MagicMock
from xml.etree.ElementTree import Element

import pytest
import requests

from media_preview_generator.loudness import guard as loudness_guard
from media_preview_generator.plex_db import locks
from media_preview_generator.plex_db.errors import Capability, PublishError
from media_preview_generator.plex_db.remote import AGENT_DISABLED, AGENT_UNREACHABLE, RemotePlexDb
from media_preview_generator.voice import guard as voice_guard
from media_preview_generator.voice.guard import RemoteVoiceDb, create_voice_db, voice_capability
from media_preview_generator.voice.plex_db import VoicePart
from tests.markers.plex_db_fixture import _mountinfo
from tests.nodes import plex_db_refusal_harness
from tests.nodes.fake_answers import fake_answer
from tests.nodes.plex_db_harness import NODE_URL, TOKEN, FlaskSession, node_app
from tests.nodes.plex_db_refusal_harness import CELLS, MARKERS, MESSAGES, NODE, OTHER_NODE, REPOINTED, _cfg
from tests.voice.conftest import FILE, build_plex_folder, make_blob

held = plex_db_refusal_harness.held
node = plex_db_refusal_harness.node


def _voice_node_answer() -> requests.Response:
    """What a node new enough for voice activity answers."""
    agent = {"version": "1.3.0", "protocols": [1, 2], "capabilities": ["voice_v1"]}
    return fake_answer(200, json.dumps({"ok": True, "agent": agent, "result": {}}).encode())


def _server(machine: str = "plex-a") -> MagicMock:
    server = MagicMock()
    server.query.return_value = Element("MediaContainer", machineIdentifier=machine, version="1.43.6.11212-abc123")
    return server


def _part() -> VoicePart:
    return VoicePart(1, 1, 1, 1, FILE, "abc", None, None, 10500, None, (), None, None)


def _write(db) -> None:
    db.write_part(1, make_blob(), deadline=time.monotonic() + 5, expected=_part())


@pytest.fixture
def nothing_sent(monkeypatch):
    sent = MagicMock(side_effect=AssertionError("nothing may be sent"))
    monkeypatch.setattr("requests.Session.post", sent)
    monkeypatch.setattr("requests.Session.get", sent)
    return sent


@pytest.mark.parametrize(("enabled", "refused"), CELLS)
def test_voice(node, nothing_sent, tmp_path, enabled, refused):
    node(enabled=enabled[0], held=enabled[1])
    cfg, server = _cfg(tmp_path), _server()
    db = create_voice_db(cfg, server)
    assert isinstance(db, RemoteVoiceDb)
    if refused is None:
        assert db._remote._client.refusal() is None
        return
    report = voice_capability(server, cfg)
    waits = refused in (AGENT_DISABLED, AGENT_UNREACHABLE)
    assert report.state is (Capability.UNREACHABLE if waits else Capability.AGENT_UNAVAILABLE)
    assert report.message.startswith(MESSAGES[refused])
    nothing_sent.assert_not_called()


@pytest.mark.parametrize("why", ["no-node-chosen", "node-removed"])
def test_voice_without_a_node(node, nothing_sent, tmp_path, why):
    from media_preview_generator.web.settings_manager import get_settings_manager

    node(enabled=True)
    cfg = _cfg(tmp_path)
    if why == "no-node-chosen":
        cfg.markers = {"plex": {"agent": {"enabled": True}}}
    else:
        get_settings_manager().set("nodes", [])
    report = voice_capability(_server(), cfg)
    assert report.state is Capability.AGENT_UNAVAILABLE
    assert report.message.startswith("This server has no Plex database node on the Nodes page.")
    nothing_sent.assert_not_called()


def test_voice_waits_for_a_node_paused_after_the_database_was_opened(node, nothing_sent, tmp_path):
    node(enabled=True)
    db = create_voice_db(_cfg(tmp_path), _server())
    node(enabled=False)
    with pytest.raises(PublishError) as caught:
        _write(db)
    assert str(caught.value).startswith("Plex box is paused on the Nodes page")
    assert caught.value.state is Capability.UNREACHABLE  # the job tries the file again (voice/job.py)
    nothing_sent.assert_not_called()


@pytest.mark.parametrize(
    "agent",
    [{"enabled": True, "node_id": "n2"}, {"enabled": False, "node_id": "n1"}],
    ids=["another-node", "no-node"],
)
def test_voice_server_repointed_after_the_database_was_opened(node, monkeypatch, tmp_path, agent):
    from media_preview_generator.markers.settings import load_server
    from media_preview_generator.web.settings_manager import get_settings_manager

    node(enabled=True)
    sm = get_settings_manager()
    sm.set("nodes", [NODE, OTHER_NODE])

    def save(chosen: dict) -> None:
        markers = {**MARKERS, "plex": {**MARKERS["plex"], "agent": chosen}}
        sm.set("media_servers", [{"id": "p1", "type": "plex", "name": "Home", "enabled": True, "markers": markers}])

    def live_node_id() -> str | None:
        settings = load_server(sm.get("media_servers")[0]["markers"], "plex")
        return settings.agent_node_id if settings.agent_enabled else None

    save(MARKERS["plex"]["agent"])
    sent = MagicMock(return_value=_voice_node_answer())
    monkeypatch.setattr("requests.Session.post", sent)
    monkeypatch.setattr("requests.Session.get", sent)
    db = create_voice_db(_cfg(tmp_path), _server(), live_node_id=live_node_id)
    db.file_checks(deadline=time.monotonic() + 5)
    assert sent.call_args.args[0].startswith(NODE["url"])
    before = sent.call_count

    save(agent)
    with pytest.raises(PublishError) as caught:
        _write(db)
    assert str(caught.value).startswith(REPOINTED)
    assert sent.call_count == before


@pytest.mark.parametrize(
    ("create", "guarded_class", "remote_class"),
    [
        pytest.param(create_voice_db, (voice_guard, "GuardedVoiceDb"), RemoteVoiceDb, id="voice"),
        pytest.param(
            loudness_guard.create_loudness_db,
            (loudness_guard, "GuardedLoudnessDb"),
            loudness_guard.RemoteLoudnessDb,
            id="loudness",
        ),
    ],
)
def test_settings_that_dont_load_keep_their_node_and_never_open_the_local_folder(
    node,
    monkeypatch,
    tmp_path,
    create,
    guarded_class,
    remote_class,
):
    node(enabled=True)
    local = MagicMock()
    monkeypatch.setattr(*guarded_class, local)
    cfg = _cfg(tmp_path)
    # No database write confirmation: the block fails validation and reads as Intro & Credits off, keeping its node.
    cfg.markers = {"enabled": True, "plex": {"agent": {"enabled": True, "node_id": "n1"}}}

    db = create(cfg, _server())

    assert isinstance(db, remote_class)
    local.assert_not_called()


def test_voice_through_a_node_beside_another_plex_says_so(monkeypatch, tmp_path):
    monkeypatch.setattr(locks, "shm_lock_held_elsewhere", lambda _db, **_kw: True)
    folder = build_plex_folder(tmp_path / "Plex Media Server")
    node_client = node_app(str(folder), mountinfo_path=_mountinfo(tmp_path)).test_client()
    remote = RemotePlexDb(NODE_URL, TOKEN, session=FlaskSession(node_client))
    db = RemoteVoiceDb(_server("plex-b"), remote, server_name="Home")
    message = (
        f"The Plex database node at {NODE_URL} is next to a different Plex server than Home. Check the address: voice "
        "activity would have gone into the wrong database."
    )

    report = db.capability(deadline=time.monotonic() + 10)
    assert (report.state, report.message) == (Capability.MISCONFIGURED, message)
    with pytest.raises(PublishError) as caught:
        db.read_parts([FILE], deadline=time.monotonic() + 10)
    assert (caught.value.state, str(caught.value)) == (Capability.MISCONFIGURED, message)
