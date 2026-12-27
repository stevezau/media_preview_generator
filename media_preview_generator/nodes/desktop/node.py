"""The installed node as the icon sees it: its port, key and log, whether it runs, and how to start and stop it.

The node is started either by the user's logon entry (a ``Run`` value) or, with ``-AtStartup``, by a scheduled task.
What touches Windows is behind :class:`System` (``windows.WindowsSystem``), so this runs anywhere.
"""

from __future__ import annotations

import http.client
import json
import ntpath
import os
import re
import time
from collections.abc import Callable, Mapping
from typing import Protocol

from ..protocol import (
    DEFAULT_PORT,
    IDENTITY_FILE,
    NODE_PROTOCOL,
    PROTOCOL_HEADER,
    ROUTE_HEALTH,
    ROUTE_STATUS,
    sendable_key,
)
from .status import Reply, View, describe, describe_health

STARTER_LOGON = "logon"
STARTER_TASK = "task"
STARTER_NONE = "none"

# Whose process holds the other end of a connection to the node's port.
PEER_OWN = "own"  # this install's own node program
PEER_OTHER = "other"
PEER_UNREADABLE = "unreadable"  # a process whose program this user may not read
PEER_NONE = "none"  # nothing answered, or the connection's other end isn't in the table
# The node's own programs. Quit and Restart end only the first: the debug one may be a loudness undo under way.
# Either may hold the port, because the debug one is also for watching the node start by hand.
NODE_PROGRAM = "PlexDbNode.exe"
NODE_PROGRAMS = (NODE_PROGRAM, "PlexDbNode-debug.exe")

# How long after a start no answer still reads as starting, and how long a stop may take.
STARTING_S = 60.0
STOP_WAIT_S = 10.0
ANSWER_WAIT_S = 3.0
_ANSWER_MAX_BYTES = 64 * 1024


class ActionFailed(Exception):
    """A start or stop that didn't happen; the message says why and what to do."""


class System(Protocol):
    def logon_command(self) -> str | None:
        """The command line of the node's logon entry, or None without one."""

    def has_boot_task(self) -> bool: ...

    def peer(self, port: int, client_port: int) -> str:
        """Who holds the other end of this machine's connection from ``client_port`` to ``port``: a ``PEER_`` value."""

    def own_processes(self) -> list[int]:
        """The ids of this user's installed node processes."""

    def kill(self, pid: int) -> None:
        """End one process; OSError when Windows refuses."""

    def spawn(self, command: str) -> None:
        """Start the logon entry's command line on its own; OSError when it can't."""

    def run_task(self) -> str:
        """Start the boot task; "" or why Windows didn't."""

    def end_task(self) -> str:
        """End the boot task; "" or why Windows didn't."""


def node_dir(environ: Mapping[str, str]) -> str:
    """The node's own folder, as ``nodes/standalone/plex_db_node.py`` chooses it on Windows."""
    base = environ.get("LOCALAPPDATA") or os.path.expanduser(os.path.join("~", "AppData", "Local"))
    return os.path.join(base, "MediaPreviewGenerator", "node")


def log_file(folder: str) -> str:
    return os.path.join(folder, "logs", "node.log")


def read_key(folder: str, environ: Mapping[str, str]) -> str:
    """The key the node expects, in the node's own order, or "" when there is none to send."""
    key = environ.get("NODE_KEY", "").strip() or environ.get("AGENT_TOKEN", "").strip()
    if not key:
        try:
            with open(os.path.join(folder, IDENTITY_FILE), encoding="utf-8") as handle:
                key = json.load(handle)["key"].strip()
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            return ""
    return key if sendable_key(key) else ""


def peer_of(
    rows: list[tuple[str, int, str, int, int]],
    port: int,
    client_port: int,
    program_of: Callable[[int], str],
    install_dir: str,
) -> str:
    """Who gets what is sent on the connection from ``127.0.0.1:client_port`` to ``127.0.0.1:port``.

    The key goes only where this says :data:`PEER_OWN`.

    Args:
        rows: The IPv4 connections as ``(local address, local port, remote address, remote port, pid)``. The other
            end's row is the one seen from its side. A socket that took the connection some other way (IPv6 with
            ``V6ONLY`` off) has none here.
        port: The node's port.
        client_port: This end's port.
        program_of: A process's program path, "" when it can't be read.
        install_dir: The folder of this install's node.
    """
    wanted = ("127.0.0.1", port, "127.0.0.1", client_port)
    pid = next((row[4] for row in rows if row[:4] == wanted), 0)
    if not pid:
        return PEER_NONE
    program = program_of(pid)
    if not program:
        return PEER_UNREADABLE
    own = {ntpath.normcase(ntpath.join(install_dir, name)) for name in NODE_PROGRAMS}
    return PEER_OWN if ntpath.normcase(program) in own else PEER_OTHER


def port_of(command: str | None) -> int:
    """The port the logon entry's command line gives the node, else the default."""
    # The installer quotes every argument: "--port" "9494".
    found = re.search(r'--port"?[ =]"?(\d{1,5})', command or "")
    port = int(found.group(1)) if found else 0
    return port if 0 < port < 65536 else DEFAULT_PORT


def connect(port: int) -> http.client.HTTPConnection:
    """A connection to this machine's ``port`` that is never reopened: what is checked is what gets the request.

    ``http.client`` uses no proxy and follows no redirect, so nothing sent on it leaves this machine.

    Raises:
        OSError: Nothing answered.
    """
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=ANSWER_WAIT_S)
    connection.connect()
    connection.auto_open = 0
    return connection


def request(connection: http.client.HTTPConnection, path: str, key: str = "") -> Reply:
    """One GET on an open connection."""
    headers = {PROTOCOL_HEADER: str(NODE_PROTOCOL)}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    try:
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        raw = response.read(_ANSWER_MAX_BYTES)
    except (OSError, http.client.HTTPException):
        return Reply()
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        body = None
    return Reply(response.status, body)


def get(port: int, path: str) -> Reply:
    """One GET without the key, from whatever answers on ``port``."""
    try:
        connection = connect(port)
    except OSError:
        return Reply()
    try:
        return request(connection, path)
    finally:
        connection.close()


class Node:
    def __init__(
        self,
        system: System,
        *,
        folder: str,
        port: int,
        environ: Mapping[str, str],
        ask: Callable[[int, str], Reply] = get,
        open_connection: Callable[[int], http.client.HTTPConnection] = connect,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.system = system
        self.folder = folder
        self.port = port
        self._environ = environ
        self._ask = ask
        self._connect = open_connection
        self._clock = clock
        self._sleep = sleep
        self._starting_until = 0.0
        self.refused = False

    @property
    def log(self) -> str:
        return log_file(self.folder)

    def starter(self) -> str:
        """Which of the two starts the node. The installer removes the logon entry when the task is the starter."""
        if self.system.logon_command():
            return STARTER_LOGON
        return STARTER_TASK if self.system.has_boot_task() else STARTER_NONE

    def reach(self, path: str = "") -> tuple[str, Reply]:
        """Connect to the port and see whose end it is, then ask ``path`` with the key on that same connection.

        Nothing is sent unless the other end is this install's node, and without ``path`` nothing is sent at all.
        """
        try:
            connection = self._connect(self.port)
        except OSError:
            return PEER_NONE, Reply()
        try:
            peer = self.system.peer(self.port, connection.sock.getsockname()[1])
            if peer != PEER_OWN or not path:
                return peer, Reply()
            return peer, request(connection, path, read_key(self.folder, self._environ))
        finally:
            connection.close()

    def _unread_health(self, peer: str) -> Reply | None:
        """``/v1/health``, which needs no key, from a boot task's node whose process can't be read; else None."""
        if peer != PEER_UNREADABLE or self.starter() != STARTER_TASK:
            return None
        health = self._ask(self.port, ROUTE_HEALTH)
        return health if health.code == 200 else None

    def running(self) -> bool:
        if self.system.own_processes():
            return True
        peer, _reply = self.reach()
        return peer == PEER_OWN or self._unread_health(peer) is not None

    def look(self) -> View:
        """Ask once. The key goes only to this install's node program (:meth:`reach`)."""
        processes = bool(self.system.own_processes())
        peer, reply = self.reach(ROUTE_STATUS)
        health = self._unread_health(peer)
        starting = self._clock() < self._starting_until
        self.refused = reply.code in (401, 429)
        if reply.code == 200 or health is not None:
            self._starting_until = 0.0
            starting = False
        if health is not None:
            return describe_health(health, starting=starting)
        return describe(reply, running=processes or peer == PEER_OWN, starting=starting)

    def expect_start(self) -> None:
        self._starting_until = self._clock() + STARTING_S

    def start(self) -> None:
        """Start the node unless it runs.

        Raises:
            ActionFailed: Windows didn't, or nothing on this PC is set to start it.
        """
        if self.running():
            return
        starter = self.starter()
        if starter == STARTER_LOGON:
            try:
                self.system.spawn(self.system.logon_command() or "")
            except OSError as exc:
                raise ActionFailed(f"{exc.strerror or exc}. Run install.ps1 again.") from exc
        elif starter == STARTER_TASK:
            why = self.system.run_task()
            if why:
                raise ActionFailed(
                    f"Windows didn't allow it: {why} It starts when Windows starts, so restart the PC, "
                    "or run install.ps1 again."
                )
        else:
            raise ActionFailed("Nothing on this PC is set to start it. Run install.ps1 again.")
        self.expect_start()

    def stop(self) -> None:
        """Stop the node.

        Raises:
            ActionFailed: It still runs.
        """
        refused = ""
        task = self.starter() == STARTER_TASK
        if task:
            refused = self.system.end_task()
        for pid in self.system.own_processes():
            try:
                self.system.kill(pid)
            except OSError as exc:
                refused = refused or f"{exc.strerror or exc}."
        deadline = self._clock() + STOP_WAIT_S
        # A task's process may not show among this user's own, so its port has to go quiet too.
        while self.running():
            if self._clock() >= deadline:
                why = f"Windows didn't allow it: {refused}" if refused else "it is still running."
                raise ActionFailed(f"{why} Restart the PC, then try again.")
            self._sleep(0.5)
        self._starting_until = 0.0

    def restart(self) -> None:
        self.stop()
        self.start()
