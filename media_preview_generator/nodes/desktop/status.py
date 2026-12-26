"""What the node's answer to ``GET /v1/status`` means for the menu. Pure: no network, no Windows.

The answer may be missing or malformed; every shape ends in words, never an exception.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..protocol import finite_number

APP_NAME = "Media Preview Node"

LOOK_READY = "ready"
LOOK_STARTING = "starting"
LOOK_TROUBLE = "trouble"

STARTING = "Starting…"
STOPPING = "Stopping…"
STOPPED = "Stopped"
NOT_ANSWERING = "Not answering"
NOT_ASKED = "Ready. The app hasn't asked yet"
# All that can be said of a node whose process this user can't read, so that it is never sent the key.
READY = "Ready"

# A node's own name and version are shown in a menu: more than this is not a name.
_TEXT_MAX = 60


@dataclass(frozen=True)
class Reply:
    """What the node's address answered: ``code`` is None when nothing did."""

    code: int | None = None
    body: object = None


@dataclass(frozen=True)
class View:
    """What the icon shows: its look, the status line and the name and version line."""

    look: str
    line: str
    node: str = APP_NAME


def ago(seconds: float) -> str:
    """``seconds`` as the status line says it."""
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)} h ago"
    days = int(seconds // 86400)
    return "1 day ago" if days == 1 else f"{days} days ago"


def _text(value: object) -> str:
    return " ".join(value.split())[:_TEXT_MAX] if isinstance(value, str) else ""


def _node_line(body: dict) -> str:
    name, version = _text(body.get("name")), _text(body.get("version"))
    if not name:
        return APP_NAME
    return f"{name}, version {version}" if version else name


def working(files: int) -> str:
    return "Working on 1 file" if files == 1 else f"Working on {files} files"


def describe_health(reply: Reply, *, starting: bool) -> View:
    """The view from ``/v1/health`` alone, which needs no key: the node runs, with no details."""
    body = reply.body
    if reply.code == 200 and isinstance(body, dict):
        if body.get("stopping") is True:
            return View(LOOK_STARTING, STOPPING)
        return View(LOOK_READY, READY)
    return describe(Reply(reply.code), running=True, starting=starting)


def describe(reply: Reply, *, running: bool, starting: bool) -> View:
    """The view for one look at the node.

    Args:
        reply: What the node's status route answered.
        running: Whether the node's program runs.
        starting: Whether it was started moments ago, so no answer yet is expected.
    """
    body = reply.body
    if reply.code == 200 and isinstance(body, dict) and _text(body.get("name")):
        if body.get("stopping") is True:
            return View(LOOK_STARTING, STOPPING, _node_line(body))
        files = body.get("running")
        asked = finite_number(body.get("asked_s"))
        if isinstance(files, list) and files:
            line = working(len(files))
        elif asked is None or asked < 0:
            line = NOT_ASKED
        else:
            line = f"Ready. The app asked {ago(asked)}"
        return View(LOOK_READY, line, _node_line(body))
    # Something that answers but not as the node does won't be put right by waiting.
    if starting and reply.code is None:
        return View(LOOK_STARTING, STARTING)
    return View(LOOK_TROUBLE, NOT_ANSWERING if running else STOPPED)
