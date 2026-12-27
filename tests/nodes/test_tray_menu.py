"""The tray's menu and the loop behind it. The tests of the menu itself need pystray, which only the Windows node's
build installs, so they run in ``windows-node.yml``."""

from __future__ import annotations

import sys

import pytest

from media_preview_generator.nodes.desktop import tray as tray_module
from media_preview_generator.nodes.desktop.node import ActionFailed
from media_preview_generator.nodes.desktop.status import View


@pytest.fixture
def pystray():
    return pytest.importorskip("pystray", exc_type=ImportError)


class FakeNode:
    def __init__(self, tmp_path):
        self.log = str(tmp_path / "node.log")
        self.view = View("ready", "Ready. The app hasn't asked yet", "A&B, version 1")
        self.refused = False
        self.calls: list[str] = []
        self.failure: Exception | None = None

    def look(self):
        return self.view

    def _do(self, what):
        self.calls.append(what)
        if self.failure:
            raise self.failure

    def start(self):
        self._do("start")

    def stop(self):
        self._do("stop")

    def restart(self):
        self._do("restart")


class FakeIcon:
    def __init__(self):
        self.updates = 0
        self.stopped = False
        self.title = ""
        self.icon = None

    def update_menu(self):
        self.updates += 1

    def stop(self):
        self.stopped = True


@pytest.fixture
def parts(tmp_path):
    node, opened, said = FakeNode(tmp_path), [], []
    tray = tray_module.Tray(node, open_log=opened.append, message=lambda title, text: said.append((title, text)))
    tray.icon = FakeIcon()
    return tray, node, opened, said


def _do(tray, action):
    getattr(tray, action)()
    if tray.action:
        tray.action.join(timeout=5)


@pytest.mark.parametrize(("label", "action"), [("Show log", "show_log"), ("Restart", "restart"), ("Quit", "quit")])
def test_a_menu_item_does_what_it_says(parts, pystray, monkeypatch, label, action):
    tray, _node, _opened, _said = parts
    done = []
    monkeypatch.setattr(tray, action, lambda: done.append(action))
    next(i for i in tray.menu().items if i.text == label)(tray.icon)
    assert done == [action]


def test_the_menu_is_the_status_the_node_and_three_actions(parts, pystray):
    tray, _node, _opened, _said = parts
    tray.refresh()
    items = tray.menu().items
    assert [i.text for i in items if i is not pystray.Menu.SEPARATOR] == [
        "Ready. The app hasn't asked yet",
        "A&&B, version 1",
        "Show log",
        "Restart",
        "Quit",
    ]
    assert [i.enabled for i in items[:2]] == [False, False]


def test_a_look_changes_the_tooltip_and_never_rebuilds_the_menu(parts):
    tray, node, _opened, _said = parts
    tray.refresh()
    assert tray.icon.title == "Media Preview Node: Ready. The app hasn't asked yet"
    node.view = View("trouble", "Stopped")
    tray.refresh()
    assert tray.icon.updates == 0
    assert tray.icon.title == "Media Preview Node: Stopped"
    # It keeps the name the node last gave.
    assert tray.view == View("trouble", "Stopped", "A&B, version 1")


def test_quit_stops_the_node_then_the_icon(parts):
    tray, node, _opened, said = parts
    _do(tray, "quit")
    assert node.calls == ["stop"] and tray.icon.stopped and said == []


@pytest.mark.parametrize(("action", "verb"), [("quit", "stop"), ("restart", "restart")])
@pytest.mark.parametrize("failure", [ActionFailed("No."), RuntimeError("No.")])
def test_an_action_that_fails_says_why_and_keeps_the_icon(parts, action, verb, failure):
    tray, node, _opened, said = parts
    node.failure = failure
    _do(tray, action)
    assert said == [("Media Preview Node", f"Couldn't {verb} the node: No.")]
    assert not tray.icon.stopped


def test_restart_restarts(parts):
    tray, node, _opened, _said = parts
    _do(tray, "restart")
    assert node.calls == ["restart"] and not tray.icon.stopped


def test_show_log_opens_the_nodes_log_or_says_there_is_none(parts, tmp_path):
    tray, node, opened, said = parts
    _do(tray, "show_log")
    assert opened == [] and node.log in said[0][1]
    (tmp_path / "node.log").write_text("x")
    _do(tray, "show_log")
    assert opened == [node.log]


def test_a_look_that_goes_wrong_does_not_end_the_loop(parts, monkeypatch, loguru_caplog):
    tray, node, _opened, _said = parts
    looks = []

    def look():
        looks.append(1)
        if len(looks) == 1:
            raise RuntimeError("boom")
        tray.close()
        return node.view

    monkeypatch.setattr(node, "look", look)
    monkeypatch.setattr(tray_module, "POLL_S", 0.01)
    tray.poll()
    assert len(looks) == 2 and "Couldn't look at the node" in loguru_caplog.text


def test_the_self_test_draws_every_look(pystray):
    assert tray_module.self_test() == 0


@pytest.mark.parametrize("button", [tray_module.WM_RBUTTONUP, 0x202], ids=["right", "left"])
def test_the_menu_is_rebuilt_as_it_opens_and_left_alone_while_open(button):
    icon = FakeIcon()
    seen: list[tuple[int, int]] = []

    def handle(_wparam, lparam):
        seen.append((lparam, icon.updates))
        # Another click while the menu's own loop runs.
        icon._message_handlers[tray_module.WM_TRAY_NOTIFY](0, lparam)

    icon._message_handlers = {tray_module.WM_TRAY_NOTIFY: handle}
    tray_module.rebuild_menu_on_open(icon)
    for _ in range(2):
        icon._message_handlers[tray_module.WM_TRAY_NOTIFY](0, button)
    opens = button == tray_module.WM_RBUTTONUP
    assert seen == ([(button, 1), (button, 2)] if opens else [(button, 0), (button, 0)])


@pytest.mark.skipif(sys.platform != "win32", reason="pystray's Windows side")
def test_the_numbers_and_the_handler_are_the_installed_pystrays(pystray):
    from pystray._util import win32

    assert (tray_module.WM_TRAY_NOTIFY, tray_module.WM_RBUTTONUP) == (win32.WM_NOTIFY, win32.WM_RBUTTONUP)
    icon = pystray.Icon("t", tray_module.draw("ready"))
    assert tray_module.WM_TRAY_NOTIFY in icon._message_handlers
