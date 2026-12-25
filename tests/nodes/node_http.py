"""A node app served over real HTTP on this machine, and a session that reaches it directly."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import requests
from werkzeug.serving import make_server

from media_preview_generator.nodes.server import info


def stub_node_host(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Give a node app under test a temp folder of its own and an FFmpeg it needn't look for.

    Its other environment variables are unset by the ``clean_node_env`` fixture.
    """
    monkeypatch.setenv("NODE_TEMP_DIR", str(tmp_path / "node-tmp"))
    monkeypatch.setattr(info, "_ffmpeg", lambda: {"path": "/usr/bin/ffmpeg", "version": "ffmpeg version 7.1"})


@contextmanager
def serve_app(app: Any) -> Iterator[str]:
    """Serve a WSGI app on 127.0.0.1 for the block; yields its address. Closing the app is the caller's job."""
    server = make_server("127.0.0.1", 0, app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join(5)


def direct_session() -> requests.Session:
    """A session no proxy from the environment sits between: the tests' servers are on 127.0.0.1."""
    session = requests.Session()
    session.trust_env = False
    return session
