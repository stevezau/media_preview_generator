"""Both images' HEALTHCHECK: ``python3 -m media_preview_generator.nodes.server.healthcheck``.

Asks the web UI, or with ``MODE=node`` (or ``--node``, the Plex database image's) the node's ``/v1/health`` where the
node listens: its settings are read as the node's server reads them, so the two can't disagree.
"""

from __future__ import annotations

import os
import sys
import urllib.request

from ...utils import is_node_mode

TIMEOUT_S = 5.0
# Listening on every interface is asked on loopback. waitress takes :: as IPv6 only, so that one is asked on ::1.
_LOOPBACK = {"0.0.0.0": "127.0.0.1", "::": "::1"}  # nosec B104
# The settings the node's address comes from, each also readable from its FILE__ file.
_ADDRESS_SETTINGS = ("NODE_HOST", "NODE_PORT", "AGENT_PORT", "APP_URL", "NODE_ROLES")


def _node_url() -> str:
    # Local: the web UI's check needs neither Flask nor the node's code.
    from ..protocol import ROUTE_HEALTH
    from .app import FILE_ENV_PREFIX, env_from_files
    from .wsgi import host_port, listen_address

    wanted = {*_ADDRESS_SETTINGS, *(FILE_ENV_PREFIX + name for name in _ADDRESS_SETTINGS)}
    environ = {name: value for name, value in os.environ.items() if name in wanted}
    env_from_files(environ)
    host, port = listen_address(environ)
    return f"http://{host_port(_LOOPBACK.get(host, host), port)}{ROUTE_HEALTH}"


def main(argv: list[str] | None = None) -> None:
    """Ask once; an unreachable or failing server raises, which exits non-zero.

    Args:
        argv: Command-line arguments (default ``sys.argv[1:]``).
    """
    arguments = sys.argv[1:] if argv is None else argv
    if "--node" in arguments or is_node_mode():
        url = _node_url()
    else:
        url = f"http://localhost:{os.environ.get('WEB_PORT') or '8080'}/api/health"
    urllib.request.urlopen(url, timeout=TIMEOUT_S)  # nosec B310 - an http URL built here


if __name__ == "__main__":
    main()
