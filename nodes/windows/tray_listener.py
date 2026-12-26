"""CI: something else on the node's port (``tray_proof.ps1``), writing down every request and its Authorization.

``mapped`` binds ``::ffff:127.0.0.1`` with ``V6ONLY`` off: the most specific address there is for this machine's own
connections, and one the IPv4 tables don't show.
"""

from __future__ import annotations

import socket
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer


class MappedServer(HTTPServer):
    address_family = socket.AF_INET6

    def server_bind(self) -> None:
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


def main() -> None:
    port, record = int(sys.argv[1]), sys.argv[2]
    mapped = sys.argv[3:] == ["mapped"]

    def note(line: str) -> None:
        with open(record, "a", encoding="utf-8") as out:
            out.write(line + "\n")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            note(f"{self.path} authorization={self.headers.get('Authorization')}")
            body = b'{"ok": true, "name": "not the node", "running": []}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    try:
        if mapped:
            server: HTTPServer = MappedServer(("::ffff:127.0.0.1", port), Handler)
        else:
            server = HTTPServer(("127.0.0.1", port), Handler)
    except OSError as exc:
        note(f"bind refused: {exc}")
        return
    note("bound")
    server.serve_forever()


if __name__ == "__main__":
    main()
