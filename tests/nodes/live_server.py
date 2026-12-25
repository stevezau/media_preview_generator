"""A WSGI app served over real HTTP, for tests that drive a node with the app's own client."""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Iterator
from wsgiref.types import WSGIApplication

from werkzeug.serving import make_server


@contextlib.contextmanager
def serve(app: WSGIApplication) -> Iterator[str]:
    """Serve ``app`` on a free loopback port until the block ends.

    Args:
        app: The WSGI app.

    Yields:
        Its base URL.
    """
    server = make_server("127.0.0.1", 0, app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join(5)
