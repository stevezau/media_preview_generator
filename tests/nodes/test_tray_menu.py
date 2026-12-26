"""The tray's menu and the loop behind it. Needs pystray, which only the Windows node's build installs, so
``windows-node.yml`` is where this runs."""

from __future__ import annotations

import logging
import sys

import pytest

from media_preview_generator.nodes.desktop import tray as tray_module
from media_preview_generator.nodes.desktop.node import ActionFailed
from media_preview_generator.nodes.desktop.status import View

pystray = pytest.importorskip("pystray", exc_type=ImportError)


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


def _press(tray, label):
    item = next(i for i in tray.menu().items if i.text == label)
    item(tray.icon)
    if tray.action:
        tray.action.join(timeout=5)


def test_the_menu_is_the_status_the_node_and_three_actions(parts):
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


def test_only_a_change_redraws(parts):
    tray, node, _opened, _said = parts
    tray.refresh()
    tray.refresh()
    assert tray.icon.updates == 1
    assert tray.icon.title == "Media Preview Node: Ready. The app hasn't asked yet"
    node.view = View("trouble", "Stopped")
    tray.refresh()
    tray.refresh()
    assert tray.icon.updates == 2
    # It keeps the name the node last gave.
    assert tray.view == View("trouble", "Stopped", "A&B, version 1")


def test_quit_stops_the_node_then_the_icon(parts):
    tray, node, _opened, said = parts
    _press(tray, "Quit")
    assert node.calls == ["stop"] and tray.icon.stopped and said == []


@pytest.mark.parametrize(("label", "verb"), [("Quit", "stop"), ("Restart", "restart")])
@pytest.mark.parametrize("failure", [ActionFailed("No."), RuntimeError("No.")])
def test_an_action_that_fails_says_why_and_keeps_the_icon(parts, label, verb, failure):
    tray, node, _opened, said = parts
    node.failure = failure
    _press(tray, label)
    assert said == [("Media Preview Node", f"Couldn't {verb} the node: No.")]
    assert not tray.icon.stopped


def test_restart_restarts(parts):
    tray, node, _opened, _said = parts
    _press(tray, "Restart")
    assert node.calls == ["restart"] and not tray.icon.stopped


def test_show_log_opens_the_nodes_log_or_says_there_is_none(parts, tmp_path):
    tray, node, opened, said = parts
    _press(tray, "Show log")
    assert opened == [] and node.log in said[0][1]
    (tmp_path / "node.log").write_text("x")
    _press(tray, "Show log")
    assert opened == [node.log]


def test_a_look_that_goes_wrong_does_not_end_the_loop(parts, monkeypatch, caplog):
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
    with caplog.at_level(logging.ERROR, logger="mpg.node.tray"):
        tray.poll()
    assert len(looks) == 2 and "Couldn't look at the node" in caplog.text


def test_the_self_test_draws_every_look():
    if sys.platform != "win32":
        pytest.importorskip("PIL")
    assert tray_module.self_test() == 0
