"""A node in each state the app can refuse a Plex database write from, shared by the node refusal tests."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from media_preview_generator.markers.publishers import plex_db
from media_preview_generator.markers.publishers.plex_db import PlexMarkerPublisher
from media_preview_generator.markers.publishers.plex_remote import (
    AGENT_DISABLED,
    AGENT_UNCONFIRMED_NODE,
    AGENT_UNREACHABLE,
    plex_database,
)
from media_preview_generator.markers.settings import load_server
from media_preview_generator.nodes import registry as reg
from media_preview_generator.nodes.registry import PlexDbHold, set_registry
from media_preview_generator.servers.base import ServerConfig, ServerType
from tests.markers.plex_db_fixture import _make_db, _mountinfo
from tests.nodes.plex_db_harness import NODE_URL, TOKEN, FlaskSession, node_app
from tests.nodes.registry_harness import Harness, _record

NODE = {
    "id": "n1",
    "node_uid": "uid-1",
    "name": "Plex box",
    "url": "http://plex-host.lan:9494",
    "key": "node-key",
    "enabled": True,
    "path_mappings": [],
    "added_at": "2026-10-15T00:00:00+00:00",
}


MARKERS = {
    "enabled": True,
    "library_ids": None,
    "plex": {
        "db_write_confirmed_at": "2026-01-01",
        "on_plex_redetect": "restore",
        "agent": {"enabled": True, "node_id": "n1"},
    },
}


@pytest.fixture
def node(tmp_path):
    """Store the node record; ``node(enabled=...)`` sets the one cell under test."""
    from media_preview_generator.web.settings_manager import get_settings_manager, reset_settings_manager

    reset_settings_manager()
    sm = get_settings_manager(str(tmp_path))

    def configure(*, enabled: bool, held: str | None = None) -> None:
        sm.set("nodes", [{**NODE, "enabled": enabled}])
        # The registry's word: a new id it couldn't tie to the server's Plex, or an id no check has heard yet.
        hold = PlexDbHold(MESSAGES[held], waits=held == AGENT_UNREACHABLE) if held else None
        registry.plex_db_hold = lambda node_id: hold

    registry = MagicMock()
    set_registry(registry)
    yield configure
    set_registry(None)
    reset_settings_manager()


# (enabled, the registry's hold) -> the refusal's badge state, or None when the node is used.
CELLS = [
    pytest.param((True, None), None, id="enabled"),
    pytest.param((False, None), AGENT_DISABLED, id="disabled"),
    pytest.param((True, AGENT_UNCONFIRMED_NODE), AGENT_UNCONFIRMED_NODE, id="new-id-unconfirmed"),
    pytest.param((True, AGENT_UNREACHABLE), AGENT_UNREACHABLE, id="id-not-checked-yet"),
]


MESSAGES = {
    AGENT_DISABLED: "Plex box is turned off on the Nodes page",
    AGENT_UNCONFIRMED_NODE: "Plex box reports a new id and this app can't confirm it is the same Plex.",
    AGENT_UNREACHABLE: "Checking Plex box before sending it Plex database work.",
}


def _cfg(tmp_path) -> SimpleNamespace:
    return SimpleNamespace(
        id="p1",
        type=ServerType.PLEX,
        name="Home",
        markers=MARKERS,
        output={"plex_config_folder": str(tmp_path / "plex")},
        server_identity="plex-a",
    )


OTHER_NODE = {
    **NODE,
    "id": "n2",
    "node_uid": "uid-2",
    "name": "Other box",
    "url": "http://other-host.lan:9494",
    "key": "other-key",
}


REPOINTED = "This server's Plex database node was changed in Edit → Connection after this job started"


@pytest.fixture
def held(tmp_path, monkeypatch):
    from media_preview_generator.web.settings_manager import get_settings_manager, reset_settings_manager

    monkeypatch.setattr(plex_db, "shm_lock_held_elsewhere", lambda _db, **_kw: True)
    folder = tmp_path / "Plex Media Server"
    _make_db(folder, journal_mode="wal")
    node_client = node_app(str(folder), node_uid="uid-1", mountinfo_path=_mountinfo(tmp_path)).test_client()
    record = _record(node_uid="uid-1", url=NODE_URL, key=TOKEN, name="Plex box", path_mappings=[])
    reset_settings_manager()
    sm = get_settings_manager(str(tmp_path / "app"))
    sm.set("nodes", [record])
    sm.set("media_servers", [{"id": "plex-1", "type": "plex", "server_identity": "plex-a", "markers": MARKERS}])
    harness = Harness(nodes=[record])
    reg.set_registry(harness.registry)
    config = ServerConfig(
        id="plex-1",
        type=ServerType.PLEX,
        name="Plex",
        enabled=True,
        url="http://plex:32400",
        auth={},
        output={"plex_config_folder": "/nowhere/plex"},
        path_mappings=[],
    )
    settings = load_server(MARKERS, "plex")
    server = MagicMock()
    server.get_server_status.return_value = {"plex_pass": True, "version": "1.43.4"}
    session = FlaskSession(node_client)
    db = plex_database(settings, path_provider=lambda: None, label="Plex", session=session)
    publisher = PlexMarkerPublisher(server, config, settings, db=db, ui_details=False)
    yield harness, config, publisher, session
    reg.set_registry(None)
    harness.registry.stop()
    reset_settings_manager()
