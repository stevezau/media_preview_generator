"""The app's side of a node's link, as little of it as an install needs: it pairs one code and has no work.

``macos-worker-node.yml`` runs it with the Mac's own python3, so it uses only the standard library and the contract:

    PYTHONPATH=. python3 tests/nodes/stand_in_app.py --port 8999 --code K7QF-29XM

It prints one line per request it accepts: ``paired <name>``, ``next``, ``answer``, ``bye``, and ``enabled true`` or
``enabled false`` when the node switches itself.
"""

from __future__ import annotations

import argparse
import json
import secrets
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer

from media_preview_generator.nodes.link import wire

NODE_ID = "stand-in-node"


class StandInApp(ThreadingHTTPServer):
    """The server: the code it accepts, and the key it gives whoever sends it."""

    daemon_threads = True

    def __init__(self, address: tuple[str, int], code: str, *, hold_s: float = wire.HOLD_S) -> None:
        super().__init__(address, _Handler)
        self.code = wire.clean_code(code)
        self.key = secrets.token_urlsafe(32)
        self.hold_s = hold_s
        self.enabled = True

    def server_bind(self) -> None:
        # HTTPServer's own also looks up this machine's name, which can take a Mac over 30 seconds.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = "127.0.0.1", self.server_address[1]


class _Handler(BaseHTTPRequestHandler):
    server: StandInApp

    def log_message(self, format: str, *args: object) -> None:
        pass

    def _send(self, status: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _refuse(self, kind: str, message: str) -> None:
        self._send(wire.KIND_STATUS[kind], wire.error_body(kind, message))

    def _json(self, raw: bytes) -> dict:
        try:
            body = json.loads(raw)
        except ValueError:
            return {}
        return body if isinstance(body, dict) else {}

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path == wire.ROUTE_PAIR:
            body = self._json(raw)
            if wire.clean_code(body.get("code")) != self.server.code:
                self._refuse(wire.KIND_CODE, "This code isn't valid.")
                return
            print(f"paired {body.get('name')}", flush=True)
            self._send(200, {"node_id": NODE_ID, "key": self.server.key})
            return
        sent = self.headers.get("Authorization", "")
        known = secrets.compare_digest(sent.encode(), f"Bearer {self.server.key}".encode())
        if not known or self.headers.get(wire.NODE_HEADER) != NODE_ID:
            self._refuse(wire.KIND_AUTH, "The node's key isn't right.")
        elif self.path == wire.ROUTE_NEXT:
            print("next", flush=True)
            time.sleep(self.server.hold_s)
            self._send(200, {"messages": [], "enabled": self.server.enabled})
        elif self.path == wire.ROUTE_ENABLED:
            self.server.enabled = self._json(raw).get("enabled") is True
            print(f"enabled {json.dumps(self.server.enabled)}", flush=True)
            self._send(200, {"enabled": self.server.enabled})
        elif self.path.startswith(f"{wire.ROUTE_ANSWER}/"):
            print("answer", flush=True)
            self._send(200, {})
        elif self.path == wire.ROUTE_BYE:
            print("bye", flush=True)
            self._send(200, {})
        else:
            self._send(404, {})


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--code", required=True)
    parser.add_argument("--hold", type=float, default=wire.HOLD_S, help="seconds to hold a node's request for work")
    args = parser.parse_args()
    StandInApp(("127.0.0.1", args.port), args.code, hold_s=args.hold).serve_forever()


if __name__ == "__main__":
    main()
