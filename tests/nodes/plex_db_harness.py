"""Shared setup for the Plex database node's tests: the role on a bare node app, a ``requests``-shaped session that
calls it in-process, the mocked Plex server the app reads its identity from, and the node's standalone entry point."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock
from urllib.parse import urlsplit
from xml.etree.ElementTree import Element

import requests
from flask import Flask, jsonify

from media_preview_generator.markers.publishers import plex_remote
from media_preview_generator.nodes.server import plex_db as plex_db_role

TOKEN = "lab-shared-key-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}", plex_remote.PROTOCOL_HEADER: str(plex_remote.AGENT_PROTOCOL)}
NODE_URL = "http://plex-host.lan:9494"
_ENTRY_POINT = Path(__file__).resolve().parents[2] / "nodes" / "standalone" / "plex_db_node.py"


def plex_server(machine: str = "plex-a", version: str = "1.43.4.12345-abc123") -> MagicMock:
    """The app's connection to a Plex server, answering its identity."""
    server = MagicMock()
    server._connect.return_value.query.return_value = Element(
        "MediaContainer", machineIdentifier=machine, version=version
    )
    return server


def entry_point() -> ModuleType:
    """The Windows and macOS packages' entry point, loaded fresh from its file (``nodes/`` is not a package)."""
    spec = importlib.util.spec_from_file_location("plex_db_node", _ENTRY_POINT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def node_app(
    config_dir: str, *, key: str = TOKEN, node_uid: str = "", mountinfo_path: str = "/proc/self/mountinfo"
) -> Flask:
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


class _FlaskResponse:
    """A ``requests``-shaped view of a Flask test response."""

    def __init__(self, response) -> None:
        self.status_code = response.status_code
        self.headers = response.headers
        self._response = response

    def json(self):
        return self._response.get_json()

    def iter_content(self, chunk_size=1):
        data = self._response.get_data()
        for start in range(0, len(data), chunk_size):
            yield data[start : start + chunk_size]

    def close(self) -> None:
        self._response.close()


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
        return _FlaskResponse(self._client.post(path, json=json, headers=headers))

    def get(self, url, headers=None, timeout=None, **_kwargs):
        return _FlaskResponse(self._client.get(self._check(url), headers=headers))
