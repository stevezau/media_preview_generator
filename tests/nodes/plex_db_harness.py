"""The Plex database role on a bare node app, and a ``requests``-shaped session that calls it in-process."""

from __future__ import annotations

from urllib.parse import urlsplit

import requests
from flask import Flask, jsonify

from media_preview_generator.markers.fs import PROC_MOUNTINFO
from media_preview_generator.markers.publishers import plex_remote
from media_preview_generator.nodes.server import plex_db as plex_db_role
from tests.nodes.fake_answers import fake_answer

TOKEN = "lab-shared-key-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}", plex_remote.PROTOCOL_HEADER: str(plex_remote.AGENT_PROTOCOL)}
NODE_URL = "http://plex-host.lan:9494"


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
