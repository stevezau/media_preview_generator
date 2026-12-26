"""The installed node as the icon sees it: its port, key and log, whether it runs, and how to start and stop it.

The node is started either by the user's logon entry (a ``Run`` value) or, with ``-AtStartup``, by a scheduled task.
What touches Windows is behind :class:`System` (``windows.WindowsSystem``), so this runs anywhere.
"""

from __future__ import annotations

import http.client
import json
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

# Whose process listens where this machine's connections to the node's port go.
LISTENER_OWN = "own"  # this install's own node program
LISTENER_OTHER = "other"
LISTENER_UNREADABLE = "unreadable"  # a process whose program this user may not read
LISTENER_NONE = "none"

# How long after a start no answer still reads as starting, and how long a stop may take.
STARTING_S = 60.0
STOP_WAIT_S = 10.0
_ANSWER_MAX_BYTES = 64 * 1024


class ActionFailed(Exception):
    """A start or stop that didn't happen; the message says why and what to do."""


class System(Protocol):
    def logon_command(self) -> str | None:
        """The command line of the node's logon entry, or None without one."""

    def has_boot_task(self) -> bool: ...

    def listener(self, port: int) -> str:
        """Who listens on ``port``: one of the ``LISTENER_`` values."""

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


def listening_pids(rows: list[tuple[str, int, int]], port: int) -> set[int]:
    """The processes a connection to ``127.0.0.1:port`` can reach, from the listening ``(address, port, pid)`` rows.

    Windows gives it to a socket bound to that address before one bound to every address.
    """
    on_port = [(address, pid) for address, row_port, pid in rows if row_port == port]
    for wanted in ("127.0.0.1", "0.0.0.0"):  # nosec B104
        pids = {pid for address, pid in on_port if address == wanted}
        if pids:
            return pids
    return set()


def port_of(command: str | None) -> int:
    """The port the logon entry's command line gives the node, else the default."""
    # The installer quotes every argument: "--port" "9494".
    found = re.search(r'--port"?[ =]"?(\d{1,5})', command or "")
    port = int(found.group(1)) if found else 0
    return port if 0 < port < 65536 else DEFAULT_PORT


def get(port: int, path: str, key: str = "", timeout: float = 3.0) -> Reply:
    """One GET to this machine's node. ``http.client`` uses no proxy and follows no redirect, so the key stays here."""
    headers = {PROTOCOL_HEADER: str(NODE_PROTOCOL)}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        raw = response.read(_ANSWER_MAX_BYTES)
    except (OSError, http.client.HTTPException):
        return Reply()
    finally:
        connection.close()
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        body = None
    return Reply(response.status, body)


class Node:
    def __init__(
        self,
        system: System,
        *,
        folder: str,
        port: int,
        environ: Mapping[str, str],
        ask: Callable[..., Reply] = get,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.system = system
        self.folder = folder
        self.port = port
        self._environ = environ
        self._ask = ask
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

    def _health(self) -> Reply:
        return self._ask(self.port, ROUTE_HEALTH)

    def _unread_task_node(self, listener: str) -> bool:
        """Whether the boot task's node seems to answer where this user can't read its process."""
        return listener == LISTENER_UNREADABLE and self.starter() == STARTER_TASK and self._health().code == 200

    def running(self) -> bool:
        if self.system.own_processes():
            return True
        listener = self.system.listener(self.port)
        return listener == LISTENER_OWN or self._unread_task_node(listener)

    def look(self) -> View:
        """Ask once.

        The key is sent only when the process listening on the port runs this install's own node program. Anything
        else gets nothing and counts as no answer. When the boot task's process can't be read, ``/v1/health``, which
        needs no key, says whether it runs.
        """
        running = self.running()
        starting = self._clock() < self._starting_until
        listener = self.system.listener(self.port) if running else LISTENER_NONE
        if listener == LISTENER_UNREADABLE and self.starter() == STARTER_TASK:
            self.refused = False
            health = self._health()
            if health.code == 200:
                self._starting_until = 0.0
            return describe_health(health, starting=starting)
        reply = Reply()
        if listener == LISTENER_OWN:
            reply = self._ask(self.port, ROUTE_STATUS, read_key(self.folder, self._environ))
        self.refused = reply.code in (401, 429)
        if reply.code == 200:
            self._starting_until = 0.0
            starting = False
        return describe(reply, running=running, starting=starting)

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
