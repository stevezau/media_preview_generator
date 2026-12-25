"""One request limit for a node's own routes, the same one its server enforces."""

from __future__ import annotations

from media_preview_generator.nodes import protocol
from media_preview_generator.nodes.server import app as node_app
from media_preview_generator.nodes.server import wsgi


def test_the_server_and_the_app_share_one_body_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("NODE_TEMP_DIR", str(tmp_path / "tmp"))
    app = node_app.create_node_app(config_dir=str(tmp_path), roles=[protocol.ROLE_WORKER], ops={}, key="k" * 32)
    try:
        assert app.config["MAX_CONTENT_LENGTH"] == wsgi.MAX_REQUEST_BODY_BYTES
    finally:
        app.extensions[node_app.EXTENSION].close(1.0)
