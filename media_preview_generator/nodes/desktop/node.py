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
from .status import Reply, View, describe

STARTER_LOGON = "logon"
STARTER_TASK = "task"
STARTER_NONE = "none"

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

    def task_running(self) -> bool | None:
        """Whether the boot task is running, or None when this user can't read it."""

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


def _stored(folder: str, field: str) -> str:
    """One text field of the node's own file, or "" when the file or the field is missing or malformed."""
    try:
        with open(os.path.join(folder, IDENTITY_FILE), encoding="utf-8") as handle:
            return json.load(handle)[field].strip()
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return ""


def read_key(folder: str, environ: Mapping[str, str]) -> str:
    """The key the node expects, in the node's own order, or "" when there is none to send."""
    key = environ.get("NODE_KEY", "").strip() or environ.get("AGENT_TOKEN", "").strip() or _stored(folder, "key")
    return key if sendable_key(key) else ""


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

    def _is_own(self, health: Reply) -> bool:
        """Whether ``health`` carries the id in this node's own file."""
        body = health.body
        block = body.get("node") if isinstance(body, dict) else None
        own = _stored(self.folder, "id")
        return health.code == 200 and bool(own) and isinstance(block, dict) and block.get("id") == own

    def running(self) -> bool:
        if self.system.own_processes():
            return True
        if self.starter() != STARTER_TASK:
            return False
        # The boot task's process is in another sign-in session, where this one may not read what it is.
        state = self.system.task_running()
        return self._is_own(self._health()) if state is None else state

    def look(self) -> View:
        """Ask once.

        The key is sent only when both hold: the node runs (one of this user's installed node processes, or the boot
        task read as running, or, where its state can't be read, the port answering as below), and ``/v1/health``,
        asked without the key, names the id in this node's own file. A stopped node's port is anyone's to take.
        """
        running = self.running()
        reply = Reply()
        if running:
            health = self._health()
            if self._is_own(health):
                reply = self._ask(self.port, ROUTE_STATUS, read_key(self.folder, self._environ))
            else:
                # The code alone: whatever answered isn't taken at its word about this node.
                reply = Reply(health.code)
        self.refused = reply.code in (401, 429)
        if reply.code == 200:
            self._starting_until = 0.0
        return describe(reply, running=running, starting=self._clock() < self._starting_until)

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
        while self.system.own_processes() or (task and (self.system.task_running() or self._is_own(self._health()))):
            if self._clock() >= deadline:
                why = f"Windows didn't allow it: {refused}" if refused else "it is still running."
                raise ActionFailed(f"{why} Restart the PC, then try again.")
            self._sleep(0.5)
        self._starting_until = 0.0

    def restart(self) -> None:
        self.stop()
        self.start()
