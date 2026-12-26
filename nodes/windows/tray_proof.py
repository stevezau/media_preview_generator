"""CI: press the tray's own menu items against the node installed on this Windows PC (``tray_proof.ps1``).

Real Windows calls (the logon entry or boot task, the processes, pystray's menu); only the dialogs and Notepad are
recorded instead of shown.
"""

from __future__ import annotations

import argparse
import os
import sys
import time

from media_preview_generator.nodes.desktop import tray as tray_module
from media_preview_generator.nodes.desktop import windows
from media_preview_generator.nodes.desktop.node import PEER_NONE, PEER_OWN, Node, connect, node_dir, read_key, request
from media_preview_generator.nodes.desktop.status import NOT_ASKED
from media_preview_generator.nodes.protocol import ROUTE_HEALTH


def check(condition: bool, what: str) -> None:
    print(("ok   " if condition else "FAIL ") + what, flush=True)
    if not condition:
        raise SystemExit(1)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--install-dir", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--starter", choices=["logon", "task"], required=True)
    args = parser.parse_args()

    system = windows.WindowsSystem(args.install_dir, os.environ["USERNAME"])
    node = Node(system, folder=node_dir(os.environ), port=args.port, environ={})
    said: list[str] = []
    opened: list[str] = []
    tray = tray_module.Tray(node, open_log=opened.append, message=lambda _title, text: said.append(text))

    def settle() -> None:
        if tray.action is not None:
            tray.action.join(timeout=60)
        check(not said, f"no error dialog ({said})")

    def press(label: str) -> None:
        item = next(i for i in tray.menu().items if i.text == label)
        item(None)
        settle()

    def ask(path: str, key: str = "") -> int | None:
        try:
            connection = connect(args.port)
        except OSError:
            return None
        try:
            return request(connection, path, key).code
        finally:
            connection.close()

    def answers() -> bool:
        return ask(ROUTE_HEALTH) == 200

    def wait(what: str) -> None:
        deadline = time.monotonic() + 40
        while not answers() and time.monotonic() < deadline:
            time.sleep(0.5)
        check(answers(), what)

    def line() -> str:
        tray.refresh()
        return tray.view.line

    check(node.starter() == args.starter, f"the node's starter is read as {args.starter} ({node.starter()})")
    wait("the node answers")
    peer = node.reach()[0]
    check(peer == PEER_OWN, f"a connection's other end is this install's node program ({peer})")
    said_running = line()
    check(said_running.startswith("Ready."), f"the status line from the real node: {said_running!r}")

    before = system.own_processes()
    if args.starter == "logon":
        check(len(before) == 1, f"the node's process is found ({before})")
    press("Restart")
    wait("after Restart the node answers")
    # A node just restarted has not been asked anything; the app's Plex database requests count.
    check(line() == NOT_ASKED, f"and reads Ready again, not yet asked: {tray.view.line!r} ({tray.view.node!r})")
    check(ask("/v1/ping", read_key(node.folder, {})) == 200, "/v1/ping with the node's key answers")
    check(
        line().startswith("Ready. The app asked "), f"after /v1/ping the status says it was asked: {tray.view.line!r}"
    )
    if args.starter == "logon":
        after = system.own_processes()
        check(len(after) == 1 and after != before, f"Restart made a new process ({before} -> {after})")

    press("Show log")
    check(opened == [node.log], f"Show log opens {node.log}")

    press("Quit")
    check(not answers() and not system.own_processes(), "Quit stopped the node")
    check(node.reach()[0] == PEER_NONE, f"and nothing takes a connection ({node.reach()[0]})")
    said_stopped = line()
    check(said_stopped == "Stopped", f"a stopped node reads Stopped ({said_stopped!r})")

    tray.start()
    settle()
    wait("the node starts again")
    check(line().startswith("Ready."), f"and reads Ready: {tray.view.line!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
