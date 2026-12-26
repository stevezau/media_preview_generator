"""The notification area icon beside the Windows Plex database node (``MediaPreviewNode.exe``).

``python -m media_preview_generator.nodes.desktop.tray``. ``--start`` also starts a stopped node (the Start menu
shortcut); ``--self-test`` checks the build has what the icon needs, then exits.
"""

from __future__ import annotations

import argparse
import os
import sys
import threading
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from loguru import logger

from . import status
from .node import STARTER_TASK, ActionFailed, Node, node_dir, port_of
from .status import APP_NAME, View

POLL_S = 5.0
# After a refused key, asking often would use up the node's limit on wrong keys for this PC's address.
REFUSED_POLL_S = 30.0
_TOOLTIP_MAX = 127
# Windows' own message numbers: pystray's notification (WM_USER + 11) and the right button coming up.
WM_TRAY_NOTIFY = 0x400 + 11
WM_RBUTTONUP = 0x205
_DOT = {status.LOOK_READY: (46, 160, 67), status.LOOK_STARTING: (140, 140, 140), status.LOOK_TROUBLE: (215, 58, 73)}


def draw(look: str) -> Any:
    """The icon: a filmstrip with a dot whose colour says how the node is."""
    from PIL import Image, ImageDraw

    image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    pen = ImageDraw.Draw(image)
    pen.rounded_rectangle((2, 8, 62, 56), radius=8, fill=(38, 44, 54), outline=(235, 235, 235), width=3)
    for left in (9, 21, 33, 45):
        pen.rectangle((left, 14, left + 7, 19), fill=(235, 235, 235))
        pen.rectangle((left, 45, left + 7, 50), fill=(235, 235, 235))
    pen.ellipse((32, 30, 62, 60), fill=_DOT[look], outline=(255, 255, 255), width=3)
    return image


def rebuild_menu_on_open(icon: Any) -> None:
    """Draw the menu's text when it is opened, and never while it is open: rebuilding closes or blanks it.

    pystray builds a Windows menu ahead of time and has no "about to open" callback, so this wraps its handler for the
    icon's clicks (``_message_handlers``, of the pinned pystray).
    """
    handle = icon._message_handlers[WM_TRAY_NOTIFY]
    showing = False

    def on_notify(wparam: int, lparam: int) -> None:
        nonlocal showing
        # The menu runs its own message loop, so a click on the icon can arrive while it is open.
        if showing:
            return
        showing = True
        try:
            if lparam == WM_RBUTTONUP:
                icon.update_menu()
            handle(wparam, lparam)
        finally:
            showing = False

    icon._message_handlers[WM_TRAY_NOTIFY] = on_notify


def _menu_text(text: str) -> str:
    # Windows underlines the letter after a single "&".
    return text.replace("&", "&&")


class Tray:
    """The menu and what its items do. An action runs on its own thread, one at a time."""

    def __init__(self, node: Node, *, open_log: Callable[[str], None], message: Callable[[str, str], None]) -> None:
        self.node = node
        self._open_log = open_log
        self._message = message
        self.view = View(status.LOOK_STARTING, status.STARTING)
        self.icon: Any = None
        self.action: threading.Thread | None = None
        self._looking = threading.Lock()
        self._wake = threading.Event()
        self._done = threading.Event()

    def menu(self) -> Any:
        import pystray

        item = pystray.MenuItem
        return pystray.Menu(
            item(lambda _: _menu_text(self.view.line), None, enabled=False),
            item(lambda _: _menu_text(self.view.node), None, enabled=False),
            pystray.Menu.SEPARATOR,
            item("Show log", lambda *_: self.show_log()),
            item("Restart", lambda *_: self.restart()),
            item("Quit", lambda *_: self.quit()),
        )

    def refresh(self) -> None:
        """Ask the node, and redraw the icon and tooltip. The menu reads ``view`` when it is next opened."""
        with self._looking:
            view = self.node.look()
            # A node that stops answering keeps the name it last gave.
            if view.node == APP_NAME:
                view = replace(view, node=self.view.node)
            if view == self.view:
                return
            look_changed = view.look != self.view.look
            if look_changed or view.node != self.view.node:
                logger.info("{} ({})", view.line, view.node)
            self.view = view
            if self.icon is not None:
                if look_changed:
                    self.icon.icon = draw(view.look)
                self.icon.title = f"{APP_NAME}: {view.line}"[:_TOOLTIP_MAX]

    def show_log(self) -> None:
        if not os.path.isfile(self.node.log):
            self._message(APP_NAME, f"Couldn't show the log: there is no file at {self.node.log} yet.")
            return
        try:
            self._open_log(self.node.log)
        except OSError as exc:
            self._message(APP_NAME, f"Couldn't show the log: {exc}. It is at {self.node.log}.")

    def _act(self, what: str, done: str, work: Callable[[], None], then: Callable[[], None]) -> None:
        if self.action is not None and self.action.is_alive():
            return

        def run() -> None:
            try:
                work()
            except ActionFailed as exc:
                logger.warning("Couldn't {} the node: {}", what, exc)
                self._message(APP_NAME, f"Couldn't {what} the node: {exc}")
            except Exception as exc:
                logger.exception("Couldn't {} the node", what)
                self._message(APP_NAME, f"Couldn't {what} the node: {exc}")
            else:
                logger.info("{} the node", done)
                then()

        self.action = threading.Thread(target=run, name=f"tray-{what}")
        self.action.start()

    def restart(self) -> None:
        self._act("restart", "Restarted", self.node.restart, self._wake.set)

    def start(self) -> None:
        self._act("start", "Started", self.node.start, self._wake.set)

    def quit(self) -> None:
        self._act("stop", "Stopped", self.node.stop, self.close)

    def close(self) -> None:
        self._done.set()
        self._wake.set()
        if self.icon is not None:
            self.icon.stop()

    def poll(self) -> None:
        """Look every few seconds until the icon closes. One look that goes wrong never ends the loop."""
        while not self._done.is_set():
            try:
                self.refresh()
            except Exception:
                logger.exception("Couldn't look at the node")
            self._wake.wait(REFUSED_POLL_S if self.node.refused else POLL_S)
            self._wake.clear()

    def run(self) -> None:
        import pystray

        self.icon = pystray.Icon("MediaPreviewNode", draw(self.view.look), APP_NAME, self.menu())
        rebuild_menu_on_open(self.icon)

        def setup(icon: Any) -> None:
            icon.visible = True
            self.poll()

        self.icon.run(setup)
        self._done.set()
        self._wake.set()


def _log_to(folder: str) -> None:
    """The icon's own log, beside the node's. It holds the status lines and actions, never the key."""
    logger.remove()
    # The windowed build has no console: sys.stderr is None there. diagnose=False: a traceback's variable values could
    # hold the key.
    if sys.stderr is not None:
        logger.add(sys.stderr, level="INFO", diagnose=False)
    try:
        logger.add(
            os.path.join(folder, "logs", "tray.log"),
            level="INFO",
            rotation="500 KB",
            retention=1,
            encoding="utf-8",
            diagnose=False,
        )
    except OSError:
        pass  # an icon without a log still works


def self_test() -> int:
    """Load what the icon runs, the Windows side of pystray included (on Windows), and draw each look."""
    import io

    import pystray  # noqa: F401

    for look in _DOT:
        draw(look).save(io.BytesIO(), format="ICO")
    if sys.platform == "win32":
        from . import windows  # noqa: F401
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=f"{APP_NAME}: the icon beside the Plex database node")
    parser.add_argument("--port", type=int, help="the node's port (default: what its logon entry says, else 9494)")
    parser.add_argument("--start", action="store_true", help="start the node too when it is stopped")
    parser.add_argument("--self-test", action="store_true", help="check the build has what the icon needs, then exit")
    args = parser.parse_args(argv)
    if args.self_test:
        return self_test()

    from . import windows

    folder = node_dir(os.environ)
    _log_to(folder)
    # The installed program sits in the node's program folder.
    install_dir = os.path.dirname(os.path.abspath(sys.executable))
    system = windows.WindowsSystem(install_dir, os.environ.get("USERNAME", ""))
    node = Node(system, folder=folder, port=args.port or port_of(system.logon_command()), environ=os.environ)
    tray = Tray(node, open_log=windows.open_file, message=windows.show_message)
    first = windows.first_in_this_session()

    # A node started at boot doesn't come back at sign-in by itself after Quit; the icon starts it then. The logon
    # entry's node is Windows' own to start at sign-in: starting it here too would race it for the port.
    node.expect_start()
    if args.start or (first and node.starter() == STARTER_TASK):
        tray.start()
    if not first:
        logger.info("Another icon is already showing")
        return 0
    try:
        tray.run()
    except Exception:
        logger.exception("The icon stopped with an error")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
