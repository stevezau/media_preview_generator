"""Takes a node's port for ci_proof.sh and prints every request line and header it is sent. Standard library only."""

import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer


class Listener(ThreadingHTTPServer):
    def server_bind(self) -> None:
        # HTTPServer's own also looks up this machine's name, which can take a Mac over 30 seconds.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = "127.0.0.1", self.server_address[1]


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        print(f"{self.requestline}\n{self.headers}", flush=True)
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_POST = do_GET

    def log_message(self, format: str, *args: object) -> None:
        pass


Listener(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
