"""What the icon's ``main()`` starts, and how often its loop looks. Windows and the icon itself are faked."""

from __future__ import annotations

import sys
import types

import pytest

from media_preview_generator.nodes import desktop
from media_preview_generator.nodes.desktop import tray as tray_module
from media_preview_generator.nodes.desktop.status import View
from tests.nodes.tray_fakes import FakeSystem

COMMAND = r'"C:\n\PlexDbNode.exe" "--port" "9495"'
STARTERS = {"logon": {"command": COMMAND}, "task": {"task": True}, "none": {}}


@pytest.mark.parametrize("first", [True, False], ids=["first", "second"])
@pytest.mark.parametrize("asked", [True, False], ids=["--start", "plain"])
@pytest.mark.parametrize("starter", list(STARTERS))
def test_main_starts_the_node_when_asked_or_when_only_the_icon_can(monkeypatch, tmp_path, starter, asked, first):
    calls: list[str] = []
    ports: list[int] = []
    asked_for: list[tuple[str, str]] = []

    def system(install_dir, user):
        asked_for.append((install_dir, user))
        return FakeSystem(**STARTERS[starter])

    windows = types.SimpleNamespace(
        WindowsSystem=system,
        open_file=None,
        show_message=None,
        first_in_this_session=lambda: first,
    )

    class Tray:
        def __init__(self, node, **_kwargs):
            ports.append(node.port)

        def start(self):
            calls.append("start")

        def run(self):
            calls.append("run")

    monkeypatch.setitem(sys.modules, f"{desktop.__name__}.windows", windows)
    monkeypatch.setattr(desktop, "windows", windows, raising=False)
    monkeypatch.setattr(tray_module, "Tray", Tray)
    monkeypatch.setattr(tray_module, "_log_to", lambda _folder: None)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "MediaPreviewNode.exe"))
    monkeypatch.setenv("USERNAME", "ada")

    assert tray_module.main(["--start"] if asked else []) == 0

    # A second icon still starts a stopped node when the Start menu asked, and shows nothing.
    starts = asked or (first and starter == "task")
    assert calls == (["start"] if starts else []) + (["run"] if first else [])
    assert ports == [9495 if starter == "logon" else 9494]
    assert asked_for == [(str(tmp_path), "ada")]


@pytest.mark.parametrize("refused", [True, False])
def test_the_loop_looks_less_often_after_a_refused_key(refused):
    waits: list[float] = []
    node = types.SimpleNamespace(refused=refused, look=lambda: View("trouble", "Not answering"))
    tray = tray_module.Tray(node, open_log=None, message=None)

    class Wake:
        def wait(self, seconds):
            waits.append(seconds)
            tray._done.set()

        def clear(self):
            pass

        def set(self):
            pass

    tray._wake = Wake()
    tray.poll()

    assert waits == [30.0 if refused else 5.0]
