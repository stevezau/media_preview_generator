"""The Windows tray's logic, on any platform: what a status answer says in the menu, the node's port, key and log, and
starting and stopping it either way it can be started."""

from __future__ import annotations

import json
import os
import types

import pytest

from media_preview_generator.nodes.desktop import node as tray_node
from media_preview_generator.nodes.desktop.node import ActionFailed, Node
from media_preview_generator.nodes.desktop.status import Reply, View, describe, describe_health
from tests.nodes.tray_fakes import KEY, STATUS, FakeSystem, stand_in_node

COMMAND = r'"C:\Users\a b\PlexDbNode\PlexDbNode.exe" "--port" "9495"'


@pytest.mark.parametrize(
    ("asked_s", "line"),
    [
        (None, "Ready. The app hasn't asked yet"),
        (0, "Ready. The app asked just now"),
        (59.9, "Ready. The app asked just now"),
        (60, "Ready. The app asked 1 min ago"),
        (3599, "Ready. The app asked 59 min ago"),
        (3600, "Ready. The app asked 1 h ago"),
        (86400, "Ready. The app asked 1 day ago"),
        (200_000, "Ready. The app asked 2 days ago"),
        ("soon", "Ready. The app hasn't asked yet"),
        (-1, "Ready. The app hasn't asked yet"),
        (float("nan"), "Ready. The app hasn't asked yet"),
    ],
)
def test_the_status_line_says_when_the_app_last_asked(asked_s, line):
    view = describe(Reply(200, {**STATUS, "asked_s": asked_s}), running=True, starting=False)
    assert view == View("ready", line, "PlexPC, version 1.4.0")


@pytest.mark.parametrize(
    ("reply", "running", "starting", "look", "line"),
    [
        (Reply(), False, False, "trouble", "Stopped"),
        (Reply(), False, True, "starting", "Starting…"),
        (Reply(), True, True, "starting", "Starting…"),
        (Reply(), True, False, "trouble", "Not answering"),
        (Reply(401, {}), True, True, "trouble", "Not answering"),
        (Reply(200, None), True, False, "trouble", "Not answering"),
        (Reply(200, ["x"]), True, False, "trouble", "Not answering"),
        (Reply(200, {"name": 7}), True, False, "trouble", "Not answering"),
        (Reply(200, {**STATUS, "stopping": True}), True, False, "starting", "Stopping…"),
    ],
)
def test_no_good_answer_reads_as_stopped_starting_or_not_answering(reply, running, starting, look, line):
    view = describe(reply, running=running, starting=starting)
    assert (view.look, view.line) == (look, line)


def test_a_version_that_is_not_text_is_left_out():
    view = describe(Reply(200, {**STATUS, "version": None}), running=True, starting=False)
    assert view.node == "PlexPC"


@pytest.mark.parametrize(
    ("command", "port"),
    [
        (COMMAND, 9495),
        (r"C:\n\PlexDbNode.exe --port=9500", 9500),
        (r"C:\n\PlexDbNode.exe", 9494),
        (None, 9494),
        ("x --port 99999", 9494),
        ("x --port 0", 9494),
    ],
)
def test_the_port_comes_from_the_logon_entry(command, port):
    assert tray_node.port_of(command) == port


@pytest.mark.parametrize(
    "content",
    [None, "", "not json", "[]", "{}", '{"key": 5}', '{"key": "two words"}', '{"key": "caf\\u00e9"}', "[" * 100_000],
)
def test_a_missing_or_malformed_node_json_gives_no_key(tmp_path, content):
    if content is not None:
        (tmp_path / "node.json").write_text(content, encoding="utf-8")
    assert tray_node.read_key(str(tmp_path), {}) == ""


def test_the_key_is_taken_in_the_nodes_own_order(tmp_path):
    (tmp_path / "node.json").write_text(json.dumps({"id": "a", "key": KEY}), encoding="utf-8")
    assert tray_node.read_key(str(tmp_path), {}) == KEY
    assert tray_node.read_key(str(tmp_path), {"AGENT_TOKEN": "old"}) == "old"
    assert tray_node.read_key(str(tmp_path), {"NODE_KEY": "new", "AGENT_TOKEN": "old"}) == "new"


def test_the_nodes_folder_and_log_are_the_entry_points(monkeypatch):
    from tests.nodes.plex_db_harness import entry_point

    monkeypatch.setenv("LOCALAPPDATA", os.path.join("C:", "Local"))
    monkeypatch.setattr(entry_point(), "IS_MACOS", False)
    assert tray_node.node_dir(os.environ) == entry_point().node_config_dir()
    assert tray_node.log_file("d") == os.path.join("d", "logs", "node.log")


def _node(system, port, tmp_path, **kwargs) -> Node:
    (tmp_path / "node.json").write_text(json.dumps({"id": "n", "key": KEY}), encoding="utf-8")
    return Node(system, folder=str(tmp_path), port=port, environ={}, **kwargs)


class TestLooking:
    def test_the_nodes_own_program_on_the_port_is_asked_with_the_key(self, tmp_path):
        system = FakeSystem(command=COMMAND, processes=[5])
        with stand_in_node() as server:
            view = _node(system, server.port, tmp_path).look()
        assert view == View("ready", "Ready. The app asked 1 min ago", "PlexPC, version 1.4.0")
        assert server.seen == [("/v1/status", f"Bearer {KEY}")]
        # Asked about the very connection the key then went on: one connection, this end's port not the node's.
        assert [port for port, _client in system.asked_about] == [server.port]
        assert server.clients == [client for _port, client in system.asked_about]

    @pytest.mark.parametrize("task", [False, True], ids=["logon", "task"])
    @pytest.mark.parametrize("peer", ["other", "none"])
    def test_another_program_on_the_port_gets_nothing_and_counts_as_no_answer(self, tmp_path, peer, task):
        system = FakeSystem(command=None if task else COMMAND, task=task, processes=[5])
        system.peer_is = peer
        with stand_in_node() as server:
            view = _node(system, server.port, tmp_path).look()
        assert view == View("trouble", "Not answering")
        assert [port for port, _client in system.asked_about] == [server.port]
        assert server.seen == []

    def test_a_logon_node_that_cant_be_read_gets_nothing(self, tmp_path):
        system = FakeSystem(command=COMMAND, processes=[5])
        system.peer_is = "unreadable"
        with stand_in_node() as server:
            view = _node(system, server.port, tmp_path).look()
        assert view.line == "Not answering"
        assert [port for port, _client in system.asked_about] == [server.port]
        assert server.seen == []

    @pytest.mark.parametrize(("stopping", "look", "line"), [(False, "ready", "Ready"), (True, "starting", "Stopping…")])
    def test_a_boot_tasks_node_that_cant_be_read_is_shown_from_health_without_the_key(
        self, tmp_path, stopping, look, line
    ):
        system = FakeSystem(task=True)
        system.peer_is = "unreadable"
        with stand_in_node() as server:
            server.health = {"ok": True, "stopping": stopping}
            view = _node(system, server.port, tmp_path).look()
        assert view == View(look, line)
        assert server.seen == [("/v1/health", None)]

    def test_the_key_is_not_sent_to_whatever_holds_a_stopped_nodes_port(self, tmp_path):
        system = FakeSystem(command=COMMAND)
        system.peer_is = "other"
        with stand_in_node() as server:
            view = _node(system, server.port, tmp_path).look()
        assert view.line == "Stopped"
        assert server.seen == []

    def test_a_refused_key_is_remembered(self, tmp_path):
        with stand_in_node() as server:
            node = _node(FakeSystem(processes=[5]), server.port, tmp_path)
            server.code = 429
            assert node.look().line == "Not answering"
            assert node.refused
            server.code = None
            node.look()
            assert not node.refused

    @pytest.mark.parametrize("body", [b"<html>", b"", b"[" * 60_000])
    def test_an_answer_that_is_not_json_is_not_answering(self, tmp_path, body):
        with stand_in_node() as server:
            server.status = body
            view = _node(FakeSystem(processes=[5]), server.port, tmp_path).look()
        assert view.line == "Not answering"

    def test_nothing_listening_is_not_answering(self, tmp_path):
        with stand_in_node() as server:
            port = server.port
        assert _node(FakeSystem(processes=[5]), port, tmp_path).look().line == "Not answering"


@pytest.mark.parametrize(
    ("environ", "key"),
    [({}, KEY), ({"AGENT_TOKEN": "a" * 32}, "a" * 32), ({"NODE_KEY": "n" * 32, "AGENT_TOKEN": "a" * 32}, "n" * 32)],
    ids=["file", "agent-token", "node-key"],
)
def test_the_key_is_the_one_the_node_itself_starts_with(tmp_path, monkeypatch, environ, key):
    from media_preview_generator.nodes.server import identity

    for name in ("NODE_KEY", "AGENT_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    identity.store_key(str(tmp_path), KEY)
    assert tray_node.read_key(str(tmp_path), environ) == identity.load_identity(str(tmp_path)).key == key


INSTALL = r"C:\Users\a b\PlexDbNode"
# The other end of a connection from port 50000 to the node's 9494, as the TCP table shows it.
THEIRS = ("127.0.0.1", 9494, "127.0.0.1", 50000, 7)


@pytest.mark.parametrize(
    ("rows", "program", "peer"),
    [
        ([THEIRS], INSTALL + r"\PlexDbNode.exe", "own"),
        ([THEIRS], INSTALL.upper() + r"\plexdbnode.EXE", "own"),
        ([THEIRS], INSTALL + r"\PlexDbNode-debug.exe", "own"),
        ([THEIRS], INSTALL + r"\MediaPreviewNode.exe", "other"),
        ([THEIRS], r"C:\Temp\PlexDbNode.exe", "other"),
        ([THEIRS], "", "unreadable"),
        ([], INSTALL + r"\PlexDbNode.exe", "none"),
        ([(*THEIRS[:4], 0)], INSTALL + r"\PlexDbNode.exe", "none"),
        # This end's own row, another connection's, and a listener are not the other end.
        (
            [
                ("127.0.0.1", 50000, "127.0.0.1", 9494, 7),
                ("127.0.0.1", 9494, "127.0.0.1", 50001, 7),
                ("0.0.0.0", 9494, "0.0.0.0", 0, 7),
            ],
            INSTALL + r"\PlexDbNode.exe",
            "none",
        ),
    ],
    ids=["own", "any-case", "debug", "the-icon", "elsewhere", "unreadable", "no-row", "pid-0", "other-rows"],
)
def test_who_would_get_the_key(rows, program, peer):
    asked: list[int] = []

    def program_of(pid):
        asked.append(pid)
        return program

    assert tray_node.peer_of(rows, 9494, 50000, program_of, INSTALL) == peer
    assert asked == ([] if peer == "none" else [7])


@pytest.mark.parametrize(
    ("reply", "starting", "line"),
    [
        (Reply(), True, "Starting…"),
        (Reply(), False, "Not answering"),
        (Reply(500, {}), True, "Not answering"),
        (Reply(200, ["x"]), False, "Not answering"),
    ],
)
def test_health_that_says_nothing_good_is_not_ready(reply, starting, line):
    assert describe_health(reply, starting=starting).line == line


class _Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class _Connection:
    def __init__(self):
        self.sock = types.SimpleNamespace(getsockname=lambda: ("127.0.0.1", 50000))

    def close(self):
        pass


def _quiet(system, *, answers=lambda: False):
    """A Node whose port takes connections, and answers ``/v1/health`` only while ``answers`` says so."""
    clock = _Clock()
    node = Node(
        system,
        folder="nowhere",
        port=1,
        environ={},
        ask=lambda *a: Reply(200, {}) if answers() else Reply(),
        open_connection=lambda _port: _Connection(),
        clock=clock,
        sleep=clock.sleep,
    )
    return node, clock


class TestTheLogonEntrysNode:
    def test_start_runs_the_entrys_own_command_and_reads_as_starting(self):
        system = FakeSystem(command=COMMAND)
        node, clock = _quiet(system)
        node.start()
        assert system.calls == [("spawn", COMMAND)]
        system.processes = []
        assert node.look().line == "Starting…"
        clock.now += tray_node.STARTING_S
        assert node.look().line == "Stopped"

    def test_a_running_node_is_not_started_twice(self):
        system = FakeSystem(command=COMMAND, processes=[5])
        _quiet(system)[0].start()
        assert system.calls == []

    def test_restart_kills_every_copy_then_starts(self):
        system = FakeSystem(command=COMMAND, processes=[5, 6])
        _quiet(system)[0].restart()
        assert system.calls == [("kill", 5), ("kill", 6), ("spawn", COMMAND)]

    def test_a_node_windows_wont_let_us_stop_says_so_and_is_not_started_again(self):
        system = FakeSystem(command=COMMAND, processes=[5])
        system.kill_error = PermissionError(13, "Access is denied")
        node, _ = _quiet(system)
        with pytest.raises(ActionFailed, match=r"Access is denied\. Restart the PC, then try again\.$"):
            node.restart()
        assert system.calls == [("kill", 5)]

    def test_a_program_that_cant_be_started_says_why(self):
        system = FakeSystem(command=COMMAND)
        system.spawn_error = FileNotFoundError(2, "The system cannot find the file specified")
        with pytest.raises(ActionFailed, match="cannot find the file specified. Run install.ps1 again"):
            _quiet(system)[0].start()

    def test_nothing_set_to_start_it_says_so(self):
        with pytest.raises(ActionFailed, match="Nothing on this PC is set to start it"):
            _quiet(FakeSystem())[0].start()


class TestTheBootTasksNode:
    def test_start_runs_the_task(self):
        system = FakeSystem(task=True)
        _quiet(system)[0].start()
        assert system.calls == [("run_task",)]

    def test_stop_ends_the_task_and_waits_for_the_port_to_go_quiet(self):
        system = FakeSystem(task=True)
        system.peer_is = "unreadable"
        asked = iter([True, True, False])
        node, clock = _quiet(system, answers=lambda: next(asked))
        node.stop()
        assert system.calls == [("end_task",)]
        assert clock.now == 101.0

    @pytest.mark.parametrize(
        ("refusal", "said"),
        [("Access is denied.", "Windows didn't allow it: Access is denied."), ("", "it is still running.")],
    )
    def test_a_task_node_that_keeps_answering_is_a_failure(self, refusal, said):
        system = FakeSystem(task=True)
        system.peer_is = "unreadable"
        system.task_refusal = refusal
        node, _ = _quiet(system, answers=lambda: True)
        with pytest.raises(ActionFailed, match=said):
            node.stop()

    def test_a_node_program_still_listening_after_stop_is_a_failure(self):
        system = FakeSystem(task=True)
        system.peer_is = "own"
        with pytest.raises(ActionFailed, match="it is still running"):
            _quiet(system)[0].stop()

    def test_a_task_windows_wont_start_says_why(self):
        system = FakeSystem(task=True)
        system.task_refusal = "Access is denied."
        with pytest.raises(ActionFailed, match="Access is denied. It starts when Windows starts"):
            _quiet(system)[0].start()

    def test_the_logon_entry_wins_over_a_leftover_task(self):
        system = FakeSystem(command=COMMAND, task=True)
        node, _ = _quiet(system)
        assert node.starter() == tray_node.STARTER_LOGON
        node.stop()
        assert system.calls == []
