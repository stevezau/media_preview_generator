"""A stand-in node (the status routes over real HTTP) and a stand-in for what the tray asks of Windows."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

KEY = "k" * 32
STATUS = {
    "name": "PlexPC",
    "version": "1.4.0",
    "roles": ["plex_db"],
    "stopping": False,
    "running": [],
    "app": None,
    "asked_s": 75.0,
}


class StandInNode:
    def __init__(self) -> None:
        self.status: object = dict(STATUS)
        self.code: int | None = None
        self.seen: list[tuple[str, str | None]] = []
        self.health: object = {"ok": True, "node": {"id": "n"}, "stopping": False}
        self.port = 0
        self.clients: list[int] = []


@contextmanager
def stand_in_node() -> Iterator[StandInNode]:
    node = StandInNode()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            authorization = self.headers.get("Authorization")
            node.seen.append((self.path, authorization))
            node.clients.append(self.client_address[1])
            if self.path == "/v1/health":
                code, body = 200, node.health
            elif self.path != "/v1/status":
                code, body = 404, {}
            elif authorization != f"Bearer {KEY}":
                code, body = 401, {}
            else:
                code, body = node.code or 200, node.status
            raw = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    node.port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield node
    finally:
        server.shutdown()
        server.server_close()


class FakeSystem:
    """:class:`media_preview_generator.nodes.desktop.node.System`, recording what was asked."""

    def __init__(self, *, command: str | None = None, task: bool = False, processes: list[int] | None = None) -> None:
        self.command = command
        self.task = task
        self.processes = list(processes or [])
        self.calls: list[tuple] = []
        self.kill_error: OSError | None = None
        self.spawn_error: OSError | None = None
        self.task_refusal = ""
        # None: the node listens whenever it has a process.
        self.peer_is: str | None = None
        self.asked_about: list[tuple[int, int]] = []

    def logon_command(self) -> str | None:
        return self.command

    def has_boot_task(self) -> bool:
        return self.task

    def peer(self, port: int, client_port: int) -> str:
        self.asked_about.append((port, client_port))
        if self.peer_is is not None:
            return self.peer_is
        return "own" if self.processes else "none"

    def own_processes(self) -> list[int]:
        return list(self.processes)

    def kill(self, pid: int) -> None:
        self.calls.append(("kill", pid))
        if self.kill_error:
            raise self.kill_error
        self.processes.remove(pid)

    def spawn(self, command: str) -> None:
        self.calls.append(("spawn", command))
        if self.spawn_error:
            raise self.spawn_error
        self.processes.append(99)

    def run_task(self) -> str:
        self.calls.append(("run_task",))
        return self.task_refusal

    def end_task(self) -> str:
        self.calls.append(("end_task",))
        return self.task_refusal
