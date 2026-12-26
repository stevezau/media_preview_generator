"""CI: something else on the node's port (``tray_proof.ps1``), writing down every request and its Authorization."""

from __future__ import annotations

import sys
from http.server import BaseHTTPRequestHandler, HTTPServer


def main() -> None:
    port, record = int(sys.argv[1]), sys.argv[2]

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            with open(record, "a", encoding="utf-8") as out:
                out.write(f"{self.path} authorization={self.headers.get('Authorization')}\n")
            body = b'{"ok": true, "name": "not the node", "running": []}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    HTTPServer(("127.0.0.1", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
