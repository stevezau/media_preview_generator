"""Drive a running app from a test: signed API calls, a wait and its SocketIO events.

The calls use ``requests``, not ``page.request``: Playwright's Python to Node pipe stalls under parallel load and fails
calls at its fixed 30 s timeout, and these calls need no browser state. SocketIO events are read with a
``python-socketio`` client for the same reason: the server sends the same events to every client.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TypeVar

import requests
import socketio

from .app_harness import login_cookie

TOKEN = "e2e-test-token"
# Room for a busy host, where 8 test workers each run an app.
API_TIMEOUT = 60

_Read = TypeVar("_Read")


def api(method: str, app_url: str, path: str, **kwargs) -> requests.Response:
    """Call ``path`` on the app with its access token; ``kwargs`` go to ``requests.request``."""
    headers = {"X-Auth-Token": TOKEN, **kwargs.pop("headers", {})}
    kwargs.setdefault("timeout", API_TIMEOUT)
    return requests.request(method, f"{app_url}{path}", headers=headers, **kwargs)


def wait_for(read: Callable[[], _Read], timeout: float = 10.0, interval: float = 0.1) -> _Read:
    """Call ``read`` until it returns something truthy, or ``timeout`` seconds pass; return what it last returned.

    For waits on the app or its files. A wait on the browser goes through ``expect`` or ``_helpers.wait_until``,
    which keep Playwright's route handlers running.
    """
    deadline = time.monotonic() + timeout
    while not (value := read()) and time.monotonic() < deadline:
        time.sleep(interval)
    return value


@contextmanager
def socket_events(app_url: str, *names: str) -> Iterator[list[tuple[str, dict]]]:
    """Record the app's SocketIO events called ``names`` as ``(name, data)`` while the ``with`` block runs."""
    cookie = login_cookie(app_url, TOKEN)
    events: list[tuple[str, dict]] = []
    client = socketio.Client(reconnection=False)
    for name in names:
        client.on(name, lambda data, name=name: events.append((name, data)), namespace="/jobs")
    client.connect(
        app_url,
        namespaces=["/jobs"],
        transports=["polling"],
        wait_timeout=10,
        # The /jobs namespace admits a signed-in session, not the token header.
        headers={"Cookie": f"{cookie['name']}={cookie['value']}"},
    )
    try:
        yield events
    finally:
        client.disconnect()
