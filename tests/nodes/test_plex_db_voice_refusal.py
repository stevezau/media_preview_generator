"""Voice activity is refused by a Plex database node that mustn't be used, and by one beside another Plex.

The node states and their words are ``test_plex_db_node_refusal.py``'s; this covers ``create_voice_db``, and the
switched-on node in a markers block that doesn't load, which voice activity and loudness each refuse themselves.
"""

from __future__ import annotations

import json
import time
from unittest.mock import MagicMock
from xml.etree.ElementTree import Element

import pytest

from media_preview_generator.loudness import guard as loudness_guard
from media_preview_generator.markers.publishers import plex_db
from media_preview_generator.markers.publishers.base import Capability, PublishError
from media_preview_generator.markers.publishers.plex_remote import AGENT_UNREACHABLE, RemotePlexDb
from media_preview_generator.voice import guard as voice_guard
from media_preview_generator.voice.guard import RemoteVoiceDb, create_voice_db, voice_capability
from media_preview_generator.voice.plex_db import VoicePart
from tests.markers.test_plex_db_publisher import _mountinfo
from tests.nodes.plex_db_harness import NODE_URL, TOKEN, FlaskSession, node_app
from tests.nodes.test_plex_db_node_refusal import (
    CELLS,
    MARKERS,
    MESSAGES,
    NODE,
    OTHER_NODE,
    REPOINTED,
    _cfg,
    node,  # noqa: F401 - fixture
)
from tests.voice.conftest import FILE, build_plex_folder, make_blob


def _voice_node_answer() -> MagicMock:
    """What a node new enough for voice activity answers."""
    agent = {"version": "1.3.0", "protocols": [1, 2], "capabilities": ["voice_v1"]}
    answer = MagicMock(status_code=200, headers={})
    answer.iter_content.return_value = [json.dumps({"ok": True, "agent": agent, "result": {}}).encode()]
    return answer


def _server(machine: str = "plex-a") -> MagicMock:
    server = MagicMock()
    server._connect.return_value.query.return_value = Element(
        "MediaContainer", machineIdentifier=machine, version="1.43.6.11212-abc123"
    )
    return server


def _part() -> VoicePart:
    return VoicePart(1, 1, 1, 1, FILE, "abc", None, None, 10500, None, (), None, None)


def _write(db) -> None:
    voice_guard.write_voice_part(db, 1, make_blob(), deadline=time.monotonic() + 5, expected=_part())


@pytest.fixture
def nothing_sent(monkeypatch):
    sent = MagicMock(side_effect=AssertionError("nothing may be sent"))
    monkeypatch.setattr("requests.Session.post", sent)
    monkeypatch.setattr("requests.Session.get", sent)
    return sent


@pytest.mark.parametrize(("enabled", "refused"), CELLS)
def test_voice(node, nothing_sent, tmp_path, enabled, refused):  # noqa: F811
    node(enabled=enabled[0], held=enabled[1])
    cfg, server = _cfg(tmp_path), _server()
    db = create_voice_db(cfg, server)
    assert isinstance(db, RemoteVoiceDb)
    if refused is None:
        assert db._remote._client.refusal() is None
        return
    report = voice_capability(server, cfg)
    assert report.state is (Capability.UNREACHABLE if refused == AGENT_UNREACHABLE else Capability.AGENT_UNAVAILABLE)
    assert report.message.startswith(MESSAGES[refused])
    nothing_sent.assert_not_called()


@pytest.mark.parametrize("why", ["no-node-chosen", "node-removed"])
def test_voice_without_a_node(node, nothing_sent, tmp_path, why):  # noqa: F811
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


def test_voice_node_turned_off_after_the_database_was_opened(node, nothing_sent, tmp_path):  # noqa: F811
    node(enabled=True)
    db = create_voice_db(_cfg(tmp_path), _server())
    node(enabled=False)
    with pytest.raises(PublishError) as caught:
        _write(db)
    assert str(caught.value).startswith("Plex box is turned off on the Nodes page")
    assert caught.value.state is Capability.AGENT_UNAVAILABLE
    nothing_sent.assert_not_called()


@pytest.mark.parametrize(
    "agent",
    [{"enabled": True, "node_id": "n2"}, {"enabled": False, "node_id": "n1"}],
    ids=["another-node", "no-node"],
)
def test_voice_server_repointed_after_the_database_was_opened(node, monkeypatch, tmp_path, agent):  # noqa: F811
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
    ("create", "guarded_class"),
    [
        pytest.param(create_voice_db, (voice_guard, "GuardedVoiceDb"), id="voice"),
        pytest.param(loudness_guard.create_loudness_db, (loudness_guard, "GuardedLoudnessDb"), id="loudness"),
    ],
)
def test_a_node_switched_on_in_settings_that_dont_load_never_opens_the_local_folder(
    node,  # noqa: F811
    monkeypatch,
    tmp_path,
    create,
    guarded_class,
):
    node(enabled=True)
    local = MagicMock()
    monkeypatch.setattr(*guarded_class, local)
    cfg = _cfg(tmp_path)
    # No database write confirmation: the block fails validation and loads as the defaults, with no node.
    cfg.markers = {"enabled": True, "plex": {"agent": {"enabled": True, "node_id": "n1"}}}

    with pytest.raises(PublishError, match="no Plex database node") as caught:
        create(cfg, _server())

    assert caught.value.state is Capability.MISCONFIGURED
    local.assert_not_called()


def test_voice_through_a_node_beside_another_plex_says_so(monkeypatch, tmp_path):
    monkeypatch.setattr(plex_db, "shm_lock_held_elsewhere", lambda _db, **_kw: True)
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
