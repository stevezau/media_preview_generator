"""A worker node's own side of the menu bar icon, with no app and no work: ``GET /v1/status`` and ``POST /v1/pause``.

``nodes/macos/icon/ci_proof.sh`` runs it under launchd with the Mac's own python3, so it uses only the standard library.
The key is the one in ``<CONFIG_DIR>/node.json`` and the port ``NODE_PORT``, as for a real node. It prints one line per
pause it takes: ``paused true`` or ``paused false``.
"""

from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer


class StandInNode(ThreadingHTTPServer):
    """The server: its key and the switch it pretends the app holds."""

    daemon_threads = True

    def __init__(self, address: tuple[str, int], key: str) -> None:
        super().__init__(address, _Handler)
        self.key = key
        self.enabled = True

    def server_bind(self) -> None:
        # HTTPServer's own also looks up this machine's name, which can take a Mac over 30 seconds.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = "127.0.0.1", self.server_address[1]

    def status(self) -> dict:
        return {
            "name": "ci-mac",
            "version": "0.0.0",
            "roles": ["worker"],
            "stopping": False,
            "running": [],
            "app": {"url": "http://127.0.0.1:8999", "state": "connected", "problem": "", "enabled": self.enabled},
            "asked_s": None,
        }


class _Handler(BaseHTTPRequestHandler):
    server: StandInNode

    def log_message(self, format: str, *args: object) -> None:
        pass

    def _send(self, status: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _known(self) -> bool:
        if self.headers.get("Authorization") == f"Bearer {self.server.key}":
            return True
        self._send(401, {})
        return False

    def do_GET(self) -> None:
        if self.path == "/v1/health":
            self._send(200, {})
        elif self._known():
            self._send(200 if self.path == "/v1/status" else 404, self.server.status())

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if not self._known():
            return
        if self.path != "/v1/pause":
            self._send(404, {})
            return
        paused = json.loads(raw)["paused"]
        self.server.enabled = not paused
        print(f"paused {json.dumps(paused)}", flush=True)
        self._send(200, {"enabled": self.server.enabled})


def main() -> None:
    with open(os.path.join(os.environ["CONFIG_DIR"], "node.json"), encoding="utf-8") as handle:
        key = json.load(handle)["key"]
    StandInNode(("127.0.0.1", int(os.environ["NODE_PORT"])), key).serve_forever()


if __name__ == "__main__":
    main()
