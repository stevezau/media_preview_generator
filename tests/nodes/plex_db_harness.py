"""Shared setup for the Plex database node's tests: the role on a bare node app, a ``requests``-shaped session that
calls it in-process, the mocked Plex server the app reads its identity from, and the node's standalone entry point."""

from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock
from urllib.parse import urlsplit
from xml.etree.ElementTree import Element

import pytest
import requests
from flask import Flask, jsonify

from media_preview_generator.loudness.guard import RemoteLoudnessDb
from media_preview_generator.markers.fs import PROC_MOUNTINFO
from media_preview_generator.markers.models import Marker, MarkerType
from media_preview_generator.markers.publishers import plex_db, plex_remote
from media_preview_generator.markers.publishers.plex_db import PlexMarkerPublisher
from media_preview_generator.markers.publishers.plex_remote import RemotePlexDb
from media_preview_generator.markers.settings import ServerMarkersSettings
from media_preview_generator.nodes.server import plex_db as plex_db_role
from media_preview_generator.servers.base import ServerConfig, ServerType
from tests.loudness.plex_fixture import BEFORE, FILE, FIX, PLEX_ITEM_TRIGGERS
from tests.markers.plex_db_fixture import _make_db, _mountinfo
from tests.nodes.fake_answers import fake_answer
from tests.nodes.recording import recording

TOKEN = "lab-shared-key-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}", plex_remote.PROTOCOL_HEADER: str(plex_remote.AGENT_PROTOCOL)}
NODE_URL = "http://plex-host.lan:9494"
_ENTRY_POINT = Path(__file__).resolve().parents[2] / "nodes" / "standalone" / "plex_db_node.py"


def plex_server(machine: str = "plex-a", version: str = "1.43.4.12345-abc123") -> MagicMock:
    """The app's connection to a Plex server, answering its identity."""
    server = MagicMock()
    server.query.return_value = Element("MediaContainer", machineIdentifier=machine, version=version)
    return server


def entry_point() -> ModuleType:
    """The Windows and macOS packages' entry point, loaded fresh from its file (``nodes/`` is not a package)."""
    spec = importlib.util.spec_from_file_location("plex_db_node", _ENTRY_POINT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def node_app(config_dir: str, *, key: str = TOKEN, node_uid: str = "", mountinfo_path: str = PROC_MOUNTINFO) -> Flask:
    """A bare node app with the Plex database role on, and a stand-in for the node server's own ``/v1/health``."""
    app = Flask(__name__)

    @app.get("/v1/health")
    def health():
        return jsonify({"ok": True, "agent": plex_db_role.agent_block()})

    plex_db_role.register_plex_db(
        app, plex_config_dir=config_dir, key=key, node_uid=node_uid, mountinfo_path=mountinfo_path
    )
    app.config["TESTING"] = True
    return app


def _answer(response) -> requests.Response:
    """A Flask test response as ``requests`` hands the node's answer to the app."""
    answer = fake_answer(response.status_code, response.get_data(), dict(response.headers))
    response.close()
    return answer


class FlaskSession:
    """A ``requests.Session`` that calls the node in-process, as the app's HTTP client would over the LAN.

    ``paths`` records every request, so a test can prove what was (or wasn't) sent; ``bodies`` the last body sent
    to each path.
    """

    def __init__(self, client) -> None:
        self._client = client
        self.stopped = False
        self.paths: list[str] = []
        self.bodies: dict[str, dict] = {}

    def _check(self, url: str) -> str:
        if self.stopped:
            raise requests.ConnectionError("connection refused")
        path = urlsplit(url).path
        self.paths.append(path)
        return path

    def post(self, url, json=None, headers=None, timeout=None, **_kwargs):
        path = self._check(url)
        self.bodies[path] = json
        return _answer(self._client.post(path, json=json, headers=headers))

    def get(self, url, headers=None, timeout=None, **_kwargs):
        return _answer(self._client.get(self._check(url), headers=headers))


MACHINE = "plex-a"

VERSION = "1.43.4.12345-abc123"


@pytest.fixture
def folder(tmp_path, monkeypatch):
    """The node's view of Plex's config folder: a 1.43 WAL database with one episode, and Plex's Preferences.xml."""
    folder = tmp_path / "node" / "Plex Media Server"
    path = Path(plex_db.plex_db_path(str(folder)))
    path.parent.mkdir(parents=True)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript("BEGIN;\n" + (FIX / "plex_schema_1_43.sql").read_text() + PLEX_ITEM_TRIGGERS + "\nCOMMIT;")
    conn.execute("INSERT INTO metadata_items (id, metadata_type, title) VALUES (1, 4, 'Ep')")
    conn.execute("INSERT INTO media_items (id, metadata_item_id, duration) VALUES (1, 1, 424000)")
    conn.execute("INSERT INTO media_parts (id, media_item_id, file) VALUES (1, 1, ?)", (FILE,))
    conn.executemany(
        'INSERT INTO media_streams (id, stream_type_id, "index", codec, extra_data, media_part_id, media_item_id) '
        "VALUES (?, ?, ?, ?, ?, 1, 1)",
        [(10, 1, 0, "h264", None), (11, 2, 1, "aac", BEFORE), (12, 2, 2, "aac", None)],
    )
    conn.commit()
    conn.close()
    (folder / "Preferences.xml").write_text(f'<Preferences ProcessedMachineIdentifier="{MACHINE}"/>')
    # The node's own CONFIG_DIR: where it keeps the undo record.
    node_config = tmp_path / "node-config"
    node_config.mkdir()
    monkeypatch.setenv("CONFIG_DIR", str(node_config))
    return folder


@pytest.fixture
def node(folder, tmp_path):
    return node_app(str(folder), mountinfo_path=_mountinfo(tmp_path)).test_client()


def _plex(machine: str = MACHINE, version: str = VERSION) -> MagicMock:
    server = MagicMock()
    server.query.return_value = Element("MediaContainer", machineIdentifier=machine, version=version)
    return server


def _remote(node, server=None) -> tuple[RemoteLoudnessDb, FlaskSession]:
    session = FlaskSession(node)
    return RemoteLoudnessDb(server or plex_server(), RemotePlexDb(NODE_URL, TOKEN, session=session)), session


def _extra(folder: Path, table: str, row_id: int) -> str | None:
    conn = sqlite3.connect(plex_db.plex_db_path(str(folder)))
    try:
        return conn.execute(f"SELECT extra_data FROM {table} WHERE id = ?", (row_id,)).fetchone()[0]
    finally:
        conn.close()


T = MarkerType

DUR = 1_320_000

INTRO = Marker(T.INTRO, 11_000, 37_000, ("chapters",))


@pytest.fixture
def plex_config(tmp_path):
    """A Plex config folder with a 1.43 database in it, as the agent's container would see it."""
    folder = tmp_path / "Plex Media Server"
    _make_db(folder, journal_mode="wal")
    return folder


def _db_file(plex_config: Path) -> Path:
    return Path(plex_db.plex_db_path(str(plex_config)))


def _served(plex_config: Path, item: int = 7) -> list[tuple]:
    """What Plex would serve for the item: its marker rows, in stored times."""
    conn = sqlite3.connect(_db_file(plex_config))
    try:
        return conn.execute(
            "SELECT t.text, t.time_offset, t.end_time_offset FROM taggings t JOIN tags g ON g.id = t.tag_id "
            "WHERE t.metadata_item_id=? AND g.tag_type=12 AND g.tag='' ORDER BY t.text, t.time_offset",
            (item,),
        ).fetchall()
    finally:
        conn.close()


def _write_body(*, rating_key: int, wanted: list[Marker], prior=(), keep_plex=False, kept_types=()) -> dict:
    from media_preview_generator.markers.publishers.plex_db import Part, WriteRequest

    request = WriteRequest(
        rating_key=rating_key,
        parts=[Part(1, 1, "/data/tv/S01E01.mkv", None, None)],
        wanted=list(wanted),
        prior=list(prior),
        duration_ms=DUR,
        own_prior=[],
        calling_part_ids=(1,),
        kept_types=frozenset(kept_types),
        keep_plex=keep_plex,
    )
    return {"deadline_s": 5.0, "write": plex_remote.write_request_to_json(request)}


def _publisher_through(session, *, keep_plex=False, identity=None, item_record=None) -> PlexMarkerPublisher:
    """The app's Plex publisher with no access to the database at all — only the agent."""
    config = ServerConfig(
        id="plex-1",
        type=ServerType.PLEX,
        name="Plex",
        enabled=True,
        url="http://plex:32400",
        auth={},
        # Deliberately a folder that doesn't exist here: this app cannot see Plex's database.
        output={"plex_config_folder": "/nowhere/plex"},
        path_mappings=[],
        server_identity=identity,
    )
    settings = ServerMarkersSettings(
        True,
        None,
        "2026-09-13T00:00:00+00:00",
        "keep_plex" if keep_plex else "restore",
        agent_enabled=True,
        agent_url="http://plex-host.lan:9494",
        agent_token=TOKEN,
    )
    server = MagicMock()
    server.get_server_status.return_value = {"plex_pass": True, "version": "1.43.4"}
    server.get_marker_detection_prefs.return_value = {"intro": "never", "credits": "never"}
    publisher = PlexMarkerPublisher(
        server,
        config,
        settings,
        db=RemotePlexDb(settings.agent_url, settings.agent_token, session=session),
        item_record=item_record,
    )
    return recording(publisher)
