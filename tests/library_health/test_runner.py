"""Tests for library_health.runner."""

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from media_preview_generator.job_kinds import PRIORITY_LOW
from media_preview_generator.library_health import runner as runner_module
from media_preview_generator.library_health.markers_db import nfc_path
from media_preview_generator.library_health.models import (
    Cell,
    CellState,
    CheckCancelled,
    Feature,
    LibraryResult,
    ServerResult,
    TodoFile,
)
from media_preview_generator.library_health.runner import REREAD_INTERVAL_S, HealthRunner
from media_preview_generator.library_health.store import HealthStore
from media_preview_generator.results_versions import registry as results_registry
from media_preview_generator.servers.base import ServerType
from media_preview_generator.web.settings_manager import get_settings_manager
from tests.library_health.runner_helpers import FakeRegistry, _catch_up_result, _cfg


def _result(server_id, marker="new"):
    lib = LibraryResult("1", marker, "movie", 1, {Feature.PREVIEWS: Cell(CellState.COUNTED, total=1)})
    return ServerResult(server_id, f"name-{server_id}", "plex", [lib], [])


def _not_showing(item_id):
    return TodoFile(Feature.PREVIEWS, f"/m/{item_id}", item_id, item_id, True, "1")


@pytest.fixture
def store(tmp_path):
    return HealthStore(str(tmp_path / "health.db"))


@pytest.fixture
def plex_server():
    server = MagicMock()
    return server


def _make_runner(store, registry, sleep=lambda _s: None):
    return HealthRunner(store, registry_factory=lambda: registry, markers_db_path=lambda: "/nope", sleep=sleep)


@pytest.fixture(autouse=True)
def _no_markers_db(monkeypatch):
    monkeypatch.setattr(runner_module, "nothing_found", lambda _path: {})


def test_single_flight(store, monkeypatch, plex_server):
    release = threading.Event()
    calls = []

    def fake_count(cfg, server, **_kw):
        calls.append(cfg.id)
        release.wait(5)
        return _result(cfg.id)

    monkeypatch.setattr(runner_module.plex_counter, "count_plex", fake_count)
    runner = _make_runner(store, FakeRegistry([(_cfg("a"), plex_server)]))

    started, first = runner.start_check()
    second_started, second = runner.start_check()
    release.set()
    runner.wait(5)

    assert started is True
    assert second_started is False
    assert second.kind == "check"
    assert calls == ["a"]
    assert runner.progress() is None


def test_failed_server_keeps_previous_rows(store, monkeypatch, plex_server):
    store.replace_server(_result("a", "old-a"))
    store.replace_server(_result("b", "old-b"))

    def fake_count(cfg, server, **_kw):
        if cfg.id == "b":
            raise RuntimeError("boom")
        return _result(cfg.id, "new-a")

    monkeypatch.setattr(runner_module.plex_counter, "count_plex", fake_count)
    runner = _make_runner(store, FakeRegistry([(_cfg("a"), plex_server), (_cfg("b"), plex_server)]))

    runner.start_check()
    runner.wait(5)

    names = {r.server_id: r.libraries[0].name for r in store.load()}
    assert names == {"a": "new-a", "b": "old-b"}
    assert "boom" in runner.server_error("b")
    assert runner.server_error("a") == ""


def test_server_error_cleared_when_next_check_succeeds(store, monkeypatch, plex_server):
    fail = {"on": True}

    def fake_count(cfg, server, **_kw):
        if fail["on"]:
            raise RuntimeError("boom")
        return _result(cfg.id)

    monkeypatch.setattr(runner_module.plex_counter, "count_plex", fake_count)
    runner = _make_runner(store, FakeRegistry([(_cfg("a"), plex_server)]))
    runner.start_check()
    runner.wait(5)
    assert runner.server_error("a")

    fail["on"] = False
    runner.start_check()
    runner.wait(5)

    assert runner.server_error("a") == ""


def test_disabled_server_skipped_and_removed_servers_dropped(store, monkeypatch, plex_server):
    store.replace_server(_result("gone"))
    store.replace_server(_result("off"))
    seen = []

    def fake_count(cfg, server, **_kw):
        seen.append(cfg.id)
        return _result(cfg.id)

    monkeypatch.setattr(runner_module.plex_counter, "count_plex", fake_count)
    runner = _make_runner(store, FakeRegistry([(_cfg("a"), plex_server), (_cfg("off", enabled=False), plex_server)]))

    runner.start_check()
    runner.wait(5)

    assert seen == ["a"]
    assert [r.server_id for r in store.load()] == ["a"]


@pytest.mark.parametrize(
    ("server_type", "plex_calls", "embyish_calls"),
    [(ServerType.PLEX, 1, 0), (ServerType.EMBY, 0, 1), (ServerType.JELLYFIN, 0, 1)],
)
def test_counter_chosen_by_server_type(
    store, monkeypatch, plex_server, tmp_path, server_type, plex_calls, embyish_calls
):
    """Without these arguments, files already searched or that no job can do come back as to-dos."""
    broken = tmp_path / "broken.mkv"
    broken.write_bytes(b"x")
    info = broken.stat()
    store.record_failure(Feature.PREVIEWS, str(broken), info.st_size, info.st_mtime_ns, "no video stream")
    found = {nfc_path("/m/searched.mkv"): {Feature.CREDITS}}
    asked = []
    monkeypatch.setattr(runner_module, "nothing_found", lambda db: asked.append(db) or found)
    plex_mock = MagicMock(return_value=_result("a"))
    embyish_mock = MagicMock(return_value=_result("a"))
    monkeypatch.setattr(runner_module.plex_counter, "count_plex", plex_mock)
    monkeypatch.setattr(runner_module.embyish_counter, "count_embyish", embyish_mock)
    runner = _make_runner(store, FakeRegistry([(_cfg("a", server_type), plex_server)]))

    runner.start_check()
    runner.wait(5)

    assert plex_mock.call_count == plex_calls
    assert embyish_mock.call_count == embyish_calls
    assert asked == ["/nope"]
    counter = plex_mock if server_type is ServerType.PLEX else embyish_mock
    assert counter.call_args.kwargs["nothing_found"] == found
    if server_type is ServerType.PLEX:
        assert counter.call_args.kwargs["unreadable"] == {Feature.PREVIEWS: frozenset({nfc_path(str(broken))})}


def test_cancel_stops_and_clears_progress(store, monkeypatch, plex_server):
    in_counter = threading.Event()
    counted = []

    def fake_count(cfg, server, *, cancel_check, **_kw):
        counted.append(cfg.id)
        in_counter.set()
        while not cancel_check():
            threading.Event().wait(0.01)
        raise CheckCancelled

    monkeypatch.setattr(runner_module.plex_counter, "count_plex", fake_count)
    store.replace_server(_result("a", "old-a"))
    runner = _make_runner(store, FakeRegistry([(_cfg("a"), plex_server), (_cfg("b"), plex_server)]))
    runner.start_check()
    assert in_counter.wait(5)

    assert runner.cancel() is True
    runner.wait(5)

    assert counted == ["a"]
    assert runner.progress() is None
    assert runner.cancel() is False
    assert [r.libraries[0].name for r in store.load()] == ["old-a"]
    assert runner.last_error() == ""


def test_progress_is_a_snapshot(store, monkeypatch, plex_server):
    release = threading.Event()
    in_counter = threading.Event()

    def fake_count(cfg, server, *, progress, **_kw):
        progress("Checking markers", 3, 10)
        in_counter.set()
        release.wait(5)
        return _result(cfg.id)

    monkeypatch.setattr(runner_module.plex_counter, "count_plex", fake_count)
    runner = _make_runner(store, FakeRegistry([(_cfg("a"), plex_server)]))
    runner.start_check()
    assert in_counter.wait(5)

    snap = runner.progress()
    snap.done = 99
    live = runner.progress()
    release.set()
    runner.wait(5)

    assert (live.step, live.done, live.total, live.server_name) == ("Checking markers", 3, 10, "name-a")


def test_registry_failure_sets_last_error(store):
    runner = HealthRunner(store, registry_factory=lambda: None, markers_db_path=lambda: "/nope")

    runner.start_check()
    runner.wait(5)

    assert runner.last_error() == "Could not read your media servers"
    assert runner.progress() is None


def test_unexpected_exception_sets_last_error_and_clears_current(store, monkeypatch, plex_server):
    monkeypatch.setattr(runner_module, "nothing_found", MagicMock(side_effect=RuntimeError("db gone")))
    runner = _make_runner(store, FakeRegistry([(_cfg("a"), plex_server)]))

    runner.start_check()
    runner.wait(5)

    assert "db gone" in runner.last_error()
    assert runner.progress() is None
    assert runner.start_check()[0] is True
    runner.wait(5)


def test_reread_dedups_paces_and_rechecks(store, monkeypatch):
    store.replace_server(
        ServerResult("p", "Plex", "plex", [], [_not_showing("11"), _not_showing("12"), _not_showing("11")])
    )
    server = MagicMock()
    sleeps = []
    count_mock = MagicMock(return_value=_result("p"))
    monkeypatch.setattr(runner_module.plex_counter, "count_plex", count_mock)
    runner = _make_runner(store, FakeRegistry([(_cfg("p"), server)]), sleep=sleeps.append)

    started, progress = runner.start_reread("p")
    runner.wait(5)

    assert started is True
    assert progress.kind == "reread"
    assert [c.args[0] for c in server.analyze_item.call_args_list] == ["11", "12"]
    assert sleeps == [REREAD_INTERVAL_S]
    assert count_mock.call_count == 1
    assert count_mock.call_args.args[0].id == "p"
    assert runner.progress() is None


def test_reread_failure_does_not_stop_the_rest(store, monkeypatch):
    store.replace_server(ServerResult("p", "Plex", "plex", [], [_not_showing("11"), _not_showing("12")]))
    server = MagicMock()
    server.analyze_item.side_effect = [RuntimeError("500"), None]
    count_mock = MagicMock(return_value=_result("p"))
    monkeypatch.setattr(runner_module.plex_counter, "count_plex", count_mock)
    runner = _make_runner(store, FakeRegistry([(_cfg("p"), server)]))

    runner.start_reread("p")
    runner.wait(5)

    assert server.analyze_item.call_count == 2
    assert count_mock.call_count == 1


def test_reread_of_an_unreachable_plex_ends_at_once(store):
    store.replace_server(ServerResult("p", "Plex", "plex", [], [_not_showing("11"), _not_showing("12")]))
    server = MagicMock()
    server.connect.side_effect = ConnectionError("Couldn't reach Plex")
    runner = _make_runner(store, FakeRegistry([(_cfg("p"), server)]))

    runner.start_reread("p")
    runner.wait(5)

    server.analyze_item.assert_not_called()
    assert "Couldn't reach Plex" in runner.last_error()


def test_reread_skips_non_numeric_ids(store, monkeypatch):
    store.replace_server(ServerResult("p", "Plex", "plex", [], [_not_showing("11"), _not_showing("../x")]))
    server = MagicMock()
    monkeypatch.setattr(runner_module.plex_counter, "count_plex", MagicMock(return_value=_result("p")))
    runner = _make_runner(store, FakeRegistry([(_cfg("p"), server)]))

    runner.start_reread("p")
    runner.wait(5)

    assert [c.args[0] for c in server.analyze_item.call_args_list] == ["11"]


def test_reread_cancel_stops_showing_sent_items_as_not_showing(store, monkeypatch):
    store.replace_server(ServerResult("p", "Plex", "plex", [], [_not_showing("11"), _not_showing("12")]))
    holder = {}
    runner = _make_runner(store, FakeRegistry([(_cfg("p"), MagicMock())]), sleep=lambda _s: holder["runner"].cancel())
    holder["runner"] = runner

    runner.start_reread("p")
    runner.wait(5)

    assert store.reread_items("p") == [("12", "1")]


def test_reread_cancel_skips_recheck(store, monkeypatch):
    store.replace_server(ServerResult("p", "Plex", "plex", [], [_not_showing("11"), _not_showing("12")]))
    server = MagicMock()
    count_mock = MagicMock(return_value=_result("p"))
    monkeypatch.setattr(runner_module.plex_counter, "count_plex", count_mock)
    holder = {}

    def sleep_then_cancel(_s):
        holder["runner"].cancel()

    runner = _make_runner(store, FakeRegistry([(_cfg("p"), server)]), sleep=sleep_then_cancel)
    holder["runner"] = runner

    runner.start_reread("p")
    runner.wait(5)

    assert server.analyze_item.call_count == 1
    assert count_mock.call_count == 0
    assert runner.progress() is None


def test_reread_rejected_while_check_runs(store, monkeypatch, plex_server):
    release = threading.Event()
    in_counter = threading.Event()

    def fake_count(cfg, server, **_kw):
        in_counter.set()
        release.wait(5)
        return _result(cfg.id)

    monkeypatch.setattr(runner_module.plex_counter, "count_plex", fake_count)
    store.replace_server(ServerResult("a", "Plex", "plex", [], [_not_showing("11")]))
    runner = _make_runner(store, FakeRegistry([(_cfg("a"), plex_server)]))
    runner.start_check()
    assert in_counter.wait(5)

    started, refusal = runner.start_reread("a")
    release.set()
    runner.wait(5)

    assert started is False
    assert (refusal.message, refusal.status) == ("A check or re-read is already running", 409)
    plex_server.connect.assert_not_called()


@pytest.mark.parametrize("server_type", [ServerType.EMBY, ServerType.JELLYFIN])
def test_reread_rejects_non_plex_server(store, server_type):
    runner = _make_runner(store, FakeRegistry([(_cfg("e", server_type), MagicMock())]))

    started, refusal = runner.start_reread("e")

    assert started is False
    assert "Plex" in refusal.message
    assert refusal.status == 400
    assert runner.progress() is None


def test_reread_rejects_unknown_server_and_empty_list(store, plex_server):
    runner = _make_runner(store, FakeRegistry([(_cfg("p"), plex_server)]))

    started, missing = runner.start_reread("missing")
    assert started is False
    assert missing.status == 404
    started, refusal = runner.start_reread("p")

    assert started is False
    assert (refusal.message, refusal.status) == ("Nothing to re-read", 400)
    assert runner.progress() is None


def test_reread_rejected_when_registry_unreadable(store):
    runner = HealthRunner(store, registry_factory=lambda: None, markers_db_path=lambda: "/nope")

    started, refusal = runner.start_reread("p")

    assert started is False
    assert (refusal.message, refusal.status) == ("Could not read your media servers", 400)


def test_nightly_check_does_nothing_when_the_job_is_switched_off(monkeypatch):
    from media_preview_generator.web import builtin_jobs

    fake = MagicMock()
    monkeypatch.setattr(runner_module, "get_runner", lambda: fake)
    monkeypatch.setattr(
        "media_preview_generator.web.builtin_jobs.load_builtin_jobs",
        lambda: builtin_jobs.read_builtin_jobs({"library_health": {"enabled": False}}),
    )

    runner_module.nightly_check()

    fake.start_check.assert_not_called()


def test_nightly_check_never_raises(monkeypatch):
    fake = MagicMock()
    fake.start_check.side_effect = RuntimeError("nope")
    monkeypatch.setattr(runner_module, "get_runner", lambda: fake)

    runner_module.nightly_check()

    fake.start_check.assert_called_once_with("nightly")


def test_limited_check_keeps_other_enabled_servers_rows(store, monkeypatch):
    store.replace_server(ServerResult("p", "Plex", "plex", [], [_not_showing("11")]))
    store.replace_server(_result("other", "old-other"))
    store.replace_server(_result("off"))
    monkeypatch.setattr(runner_module.plex_counter, "count_plex", MagicMock(return_value=_result("p")))
    registry = FakeRegistry(
        [(_cfg("p"), MagicMock()), (_cfg("other"), MagicMock()), (_cfg("off", enabled=False), MagicMock())]
    )
    runner = _make_runner(store, registry)

    runner.start_reread("p")
    runner.wait(5)

    assert sorted(r.server_id for r in store.load()) == ["other", "p"]


def _good_two_libraries():
    libs = [
        LibraryResult(
            "1", "Movies", "movie", 10, {Feature.PREVIEWS: Cell(CellState.COUNTED, total=10, done=7, not_showing=2)}
        ),
        LibraryResult("2", "Shows", "show", 5, {Feature.PREVIEWS: Cell(CellState.COUNTED, total=5, done=5)}),
    ]
    todo = [
        TodoFile(Feature.PREVIEWS, "/m/todo1", "todo1", "11", False, "1"),
        TodoFile(Feature.PREVIEWS, "/m/ns1", "ns1", "12", True, "1"),
        TodoFile(Feature.PREVIEWS, "/m/ns2", "ns2", "13", True, "1"),
    ]
    return ServerResult("a", "name-a", "plex", libs, todo)


def _failing_library(library_id, name, message="db locked"):
    cell = Cell(CellState.ERROR, reason=message)
    return LibraryResult(library_id, name, "movie", 0, {Feature.PREVIEWS: cell})


def test_whole_server_failure_keeps_old_numbers_and_todo_rows(store, monkeypatch, plex_server):
    good = _good_two_libraries()
    good.libraries[0].cells[Feature.PREVIEWS].nothing_found = 1
    good.libraries[0].cells[Feature.PREVIEWS].cant_do = 1
    store.replace_server(good)

    def fake_count(cfg, server, **_kw):
        libs = [_failing_library("1", "Movies"), _failing_library("2", "Shows")]
        return ServerResult(cfg.id, "name-a", "plex", libs, [])

    monkeypatch.setattr(runner_module.plex_counter, "count_plex", fake_count)
    runner = _make_runner(store, FakeRegistry([(_cfg("a"), plex_server)]))
    runner.start_check()
    runner.wait(5)

    movies = store.load()[0].libraries[0].cells[Feature.PREVIEWS]
    assert (movies.state, movies.total, movies.done, movies.not_showing, movies.reason) == (
        CellState.ERROR,
        10,
        7,
        2,
        "db locked",
    )
    assert (movies.nothing_found, movies.cant_do, movies.todo) == (1, 1, 1)
    assert store.list_todo("a", "1", Feature.PREVIEWS)[0] == 1
    assert store.list_todo("a", "1", Feature.PREVIEWS, not_showing=True)[0] == 2
    assert store.reread_items("a") == [("12", "1"), ("13", "1")]
    assert runner.server_error("a") == "db locked"


def test_only_the_failing_library_carries_forward(store, monkeypatch, plex_server):
    store.replace_server(_good_two_libraries())

    def fake_count(cfg, server, **_kw):
        fresh = LibraryResult("2", "Shows", "show", 6, {Feature.PREVIEWS: Cell(CellState.COUNTED, total=6, done=1)})
        todo = [TodoFile(Feature.PREVIEWS, "/s/new", "new", "21", False, "2")]
        return ServerResult(cfg.id, "name-a", "plex", [_failing_library("1", "Movies"), fresh], todo)

    monkeypatch.setattr(runner_module.plex_counter, "count_plex", fake_count)
    runner = _make_runner(store, FakeRegistry([(_cfg("a"), plex_server)]))
    runner.start_check()
    runner.wait(5)

    movies, shows = store.load()[0].libraries
    assert (movies.cells[Feature.PREVIEWS].state, movies.cells[Feature.PREVIEWS].total) == (CellState.ERROR, 10)
    assert (shows.cells[Feature.PREVIEWS].state, shows.cells[Feature.PREVIEWS].total) == (CellState.COUNTED, 6)
    assert store.list_todo("a", "2", Feature.PREVIEWS)[0] == 1
    assert store.list_todo("a", "1", Feature.PREVIEWS)[0] == 1
    assert runner.server_error("a") == ""


def test_error_without_previous_numbers_stays_zero(store, monkeypatch, plex_server):
    def fake_count(cfg, server, **_kw):
        return ServerResult(cfg.id, "name-a", "plex", [_failing_library("1", "Movies")], [])

    monkeypatch.setattr(runner_module.plex_counter, "count_plex", fake_count)
    runner = _make_runner(store, FakeRegistry([(_cfg("a"), plex_server)]))
    runner.start_check()
    runner.wait(5)

    cell = store.load()[0].libraries[0].cells[Feature.PREVIEWS]
    assert (cell.state, cell.total) == (CellState.ERROR, 0)
    assert runner.failed_servers() == [("a", "name-a", "plex", "db locked")]


def test_check_sets_checked_at_and_duration(store, monkeypatch, plex_server):
    monkeypatch.setattr(runner_module.plex_counter, "count_plex", lambda cfg, server, **_kw: _result(cfg.id))
    runner = _make_runner(store, FakeRegistry([(_cfg("a"), plex_server)]))
    runner.start_check()
    runner.wait(5)

    stored = store.load()[0]
    assert stored.checked_at > 0
    assert stored.duration_s >= 0


def test_removed_server_leaves_no_failure_behind(store, monkeypatch, plex_server):
    fail = {"on": True}
    monkeypatch.setattr(
        runner_module.plex_counter,
        "count_plex",
        lambda cfg, server, **_kw: (_ for _ in ()).throw(RuntimeError("boom")) if fail["on"] else _result(cfg.id),
    )
    registry = FakeRegistry([(_cfg("a"), plex_server), (_cfg("b"), plex_server)])
    runner = _make_runner(store, registry)
    runner.start_check()
    runner.wait(5)
    assert {entry[0] for entry in runner.failed_servers()} == {"a", "b"}

    registry._cfgs = [cfg for cfg in registry._cfgs if cfg.id != "b"]
    runner.start_check()
    runner.wait(5)

    assert [entry[0] for entry in runner.failed_servers()] == ["a"]


def test_disabled_server_leaves_no_failure_behind(store, monkeypatch, plex_server):
    monkeypatch.setattr(runner_module.plex_counter, "count_plex", MagicMock(side_effect=RuntimeError("boom")))
    registry = FakeRegistry([(_cfg("a"), plex_server)])
    runner = _make_runner(store, registry)
    runner.start_check()
    runner.wait(5)
    assert runner.failed_servers()

    registry._cfgs = [_cfg("a", enabled=False)]
    runner.start_check()
    runner.wait(5)

    assert runner.failed_servers() == []


def test_error_stays_visible_while_the_next_check_runs(store, monkeypatch, plex_server):
    in_counter, release = threading.Event(), threading.Event()
    state = {"fail": True}

    def fake_count(cfg, server, **_kw):
        if state["fail"]:
            raise RuntimeError("boom")
        in_counter.set()
        release.wait(5)
        return _result(cfg.id)

    monkeypatch.setattr(runner_module.plex_counter, "count_plex", fake_count)
    runner = _make_runner(store, FakeRegistry([(_cfg("a"), plex_server)]))
    runner.start_check()
    runner.wait(5)
    assert runner.server_error("a") == "boom"

    state["fail"] = False
    runner.start_check()
    assert in_counter.wait(5)
    assert runner.server_error("a") == "boom"
    release.set()
    runner.wait(5)

    assert runner.server_error("a") == ""


def test_cancelled_check_leaves_existing_errors(store, monkeypatch, plex_server):
    state = {"fail": True}
    holder = {}

    def fake_count(cfg, server, **_kw):
        if state["fail"]:
            raise RuntimeError("boom")
        holder["runner"].cancel()
        return _result(cfg.id)

    monkeypatch.setattr(runner_module.plex_counter, "count_plex", fake_count)
    runner = _make_runner(store, FakeRegistry([(_cfg("a"), plex_server), (_cfg("b"), plex_server)]))
    holder["runner"] = runner
    runner.start_check()
    runner.wait(5)
    assert {entry[0] for entry in runner.failed_servers()} == {"a", "b"}

    state["fail"] = False
    runner.start_check()
    runner.wait(5)

    # "a" finished and cleared; the cancel stopped the run before "b" was rechecked.
    assert runner.server_error("a") == ""
    assert runner.server_error("b") == "boom"


def test_failed_check_replaces_the_error_message(store, monkeypatch, plex_server):
    messages = iter(["first", "second"])

    def fake_count(cfg, server, **_kw):
        raise RuntimeError(next(messages))

    monkeypatch.setattr(runner_module.plex_counter, "count_plex", fake_count)
    runner = _make_runner(store, FakeRegistry([(_cfg("a"), plex_server)]))
    for _ in range(2):
        runner.start_check()
        runner.wait(5)

    assert runner.server_error("a") == "second"


def _count_failing_everywhere(cfg, server, **_kw):
    libs = [_failing_library("1", "Movies"), _failing_library("2", "Shows")]
    return ServerResult(cfg.id, "name-a", "plex", libs, [])


def test_two_consecutive_failures_keep_the_carried_numbers_and_rows(store, monkeypatch, plex_server):
    store.replace_server(_good_two_libraries())
    monkeypatch.setattr(runner_module.plex_counter, "count_plex", _count_failing_everywhere)
    runner = _make_runner(store, FakeRegistry([(_cfg("a"), plex_server)]))
    for _ in range(2):
        runner.start_check()
        runner.wait(5)

    movies = store.load()[0].libraries[0].cells[Feature.PREVIEWS]
    assert (movies.state, movies.total, movies.done, movies.not_showing) == (CellState.ERROR, 10, 7, 2)
    assert store.list_todo("a", "1", Feature.PREVIEWS)[0] == 1
    assert store.reread_items("a") == [("12", "1"), ("13", "1")]


def test_success_after_a_carried_error_replaces_the_cell_and_drops_rows(store, monkeypatch, plex_server):
    store.replace_server(_good_two_libraries())
    monkeypatch.setattr(runner_module.plex_counter, "count_plex", _count_failing_everywhere)
    runner = _make_runner(store, FakeRegistry([(_cfg("a"), plex_server)]))
    runner.start_check()
    runner.wait(5)

    def fresh(cfg, server, **_kw):
        lib = LibraryResult("1", "Movies", "movie", 4, {Feature.PREVIEWS: Cell(CellState.COUNTED, total=4, done=4)})
        return ServerResult(cfg.id, "name-a", "plex", [lib], [])

    monkeypatch.setattr(runner_module.plex_counter, "count_plex", fresh)
    runner.start_check()
    runner.wait(5)

    stored = store.load()[0]
    cell = stored.libraries[0].cells[Feature.PREVIEWS]
    assert (cell.state, cell.total, cell.done, cell.not_showing) == (CellState.COUNTED, 4, 4, 0)
    assert [lib.library_id for lib in stored.libraries] == ["1"]
    assert store.list_todo("a", "1", Feature.PREVIEWS)[0] == 0
    assert store.reread_items("a") == []
    assert runner.server_error("a") == ""


def test_library_removed_between_runs_is_not_carried(store, monkeypatch, plex_server):
    store.replace_server(_good_two_libraries())

    def only_library_one_fails(cfg, server, **_kw):
        return ServerResult(cfg.id, "name-a", "plex", [_failing_library("1", "Movies")], [])

    monkeypatch.setattr(runner_module.plex_counter, "count_plex", only_library_one_fails)
    runner = _make_runner(store, FakeRegistry([(_cfg("a"), plex_server)]))
    runner.start_check()
    runner.wait(5)

    stored = store.load()[0]
    assert [lib.library_id for lib in stored.libraries] == ["1"]
    assert store.list_todo("a", "2", Feature.PREVIEWS)[0] == 0


class TestChapterThumbnailsAfterReread:
    """Plex drops registered chapter thumbnails when it re-reads an item, so a preview job puts them back."""

    def _runner(self, store, monkeypatch, *, chapters=True, sleep=lambda _s: None, starter=None):
        store.replace_server(ServerResult("p", "Plex", "plex", [], [_not_showing("11"), _not_showing("12")]))
        monkeypatch.setattr(runner_module.plex_counter, "count_plex", MagicMock(return_value=_result("p")))
        cfg = _cfg("p")
        cfg.output = {"chapter_thumbnails": chapters}
        starter = starter or MagicMock()
        runner = HealthRunner(
            store,
            registry_factory=lambda: FakeRegistry([(cfg, MagicMock())]),
            markers_db_path=lambda: "/nope",
            sleep=sleep,
            start_files_job=starter,
        )
        return runner, cfg, starter

    def test_re_read_files_get_a_preview_job(self, store, monkeypatch):
        runner, cfg, starter = self._runner(store, monkeypatch)

        runner.start_reread("p")
        runner.wait(5)

        starter.assert_called_once_with(
            cfg, [("/m/11", "11"), ("/m/12", "12")], "Chapter thumbnails after Plex re-read"
        )

    def test_no_job_when_chapter_thumbnails_are_off(self, store, monkeypatch):
        runner, _cfg_, starter = self._runner(store, monkeypatch, chapters=False)

        runner.start_reread("p")
        runner.wait(5)

        starter.assert_not_called()

    def test_cancel_still_restores_what_was_re_read(self, store, monkeypatch):
        holder = {}
        runner, cfg, starter = self._runner(store, monkeypatch, sleep=lambda _s: holder["runner"].cancel())
        holder["runner"] = runner

        runner.start_reread("p")
        runner.wait(5)

        starter.assert_called_once_with(cfg, [("/m/11", "11")], "Chapter thumbnails after Plex re-read")

    def test_thumbnails_go_back_in_batches_while_the_re_read_runs(self, store, monkeypatch):
        monkeypatch.setattr(runner_module, "RESTORE_EVERY", 2)
        runner, cfg, starter = self._runner(store, monkeypatch)
        store.replace_server(ServerResult("p", "Plex", "plex", [], [_not_showing(str(n)) for n in range(11, 16)]))

        runner.start_reread("p")
        runner.wait(5)

        assert [[p for p, _ in c.args[1]] for c in starter.call_args_list] == [
            ["/m/11", "/m/12"],
            ["/m/13", "/m/14"],
            ["/m/15"],
        ]
        assert all(c.args[0] is cfg for c in starter.call_args_list)

    def test_cancel_restores_only_the_batch_not_yet_restored(self, store, monkeypatch):
        monkeypatch.setattr(runner_module, "RESTORE_EVERY", 2)
        sleeps = []

        def sleep(_s):
            sleeps.append(_s)
            if len(sleeps) == 3:
                holder["runner"].cancel()

        holder = {}
        runner, _cfg_, starter = self._runner(store, monkeypatch, sleep=sleep)
        holder["runner"] = runner
        store.replace_server(ServerResult("p", "Plex", "plex", [], [_not_showing(str(n)) for n in range(11, 16)]))

        runner.start_reread("p")
        runner.wait(5)

        assert [[p for p, _ in c.args[1]] for c in starter.call_args_list] == [["/m/11", "/m/12"], ["/m/13"]]

    def test_a_job_that_cannot_start_still_rechecks(self, store, monkeypatch):
        runner, _cfg_, _starter = self._runner(store, monkeypatch, starter=MagicMock(side_effect=RuntimeError("full")))

        runner.start_reread("p")
        runner.wait(5)

        runner_module.plex_counter.count_plex.assert_called_once()
        assert runner.last_error() == ""


def _capture_jobs(monkeypatch):
    from media_preview_generator.jobs import start as start_mod
    from media_preview_generator.web import jobs as jobs_module

    manager = MagicMock()
    manager.create_job.side_effect = lambda **kw: SimpleNamespace(id=f"job-{manager.create_job.call_count}")
    started = []
    monkeypatch.setattr(jobs_module, "get_job_manager", lambda: manager)
    monkeypatch.setattr(start_mod, "start_job_async", lambda job_id, overrides: started.append((job_id, overrides)))
    return manager, started, jobs_module


def test_start_files_job_splits_into_jobs_of_a_thousand(monkeypatch):
    manager, started, jobs_module = _capture_jobs(monkeypatch)
    cfg = SimpleNamespace(id="p", name="Plex", type=ServerType.PLEX)
    files = [(f"/m/{n}", str(n)) for n in range(2001)]

    runner_module.start_files_job(cfg, files, "Chapter thumbnails after Plex re-read")

    assert [len(o["webhook_paths"]) for _id, o in started] == [1000, 1000, 1]
    assert [o["webhook_paths"] for _id, o in started][2] == ["/m/2000"]
    assert all(o["server_id"] == "p" and o["force_generate"] is False for _id, o in started)
    assert started[2][1]["webhook_item_id_hints"] == {"/m/2000": {"p": "2000"}}
    first = manager.create_job.call_args_list[0].kwargs
    assert (first["server_id"], first["server_type"], first["priority"]) == ("p", "plex", PRIORITY_LOW)
    assert first["library_name"] == "Chapter thumbnails after Plex re-read: 1,000 files"
    # Saved with the job, so a job revived after a restart keeps its item ids and its server.
    assert first["config"]["webhook_item_id_hints"]["/m/0"] == {"p": "0"}
    assert [c.kwargs["config"]["server_id"] for c in manager.create_job.call_args_list] == ["p", "p", "p"]
    assert (
        manager.create_job.call_args_list[2].kwargs["library_name"] == "Chapter thumbnails after Plex re-read: 1 file"
    )
    assert all("catch_up_library_id" not in c.kwargs["config"] for c in manager.create_job.call_args_list)


def test_each_episode_of_a_shared_file_gets_its_own_job(monkeypatch):
    """Plex lists one item per episode of a multi-episode file; without its id the chapter step skips the file."""
    _manager, started, _jobs = _capture_jobs(monkeypatch)
    cfg = SimpleNamespace(id="p", name="Plex", type=ServerType.PLEX)

    runner_module.start_files_job(cfg, [("/m/e1-e2", "41"), ("/m/e1-e2", "42"), ("/m/solo", "50")], "Restore")

    assert [o["webhook_item_id_hints"] for _id, o in started] == [
        {"/m/e1-e2": {"p": "41"}, "/m/solo": {"p": "50"}},
        {"/m/e1-e2": {"p": "42"}},
    ]
    assert [o["webhook_paths"] for _id, o in started] == [["/m/e1-e2", "/m/solo"], ["/m/e1-e2"]]


def test_a_job_that_cant_be_started_is_failed_and_the_others_still_start(monkeypatch):
    manager, _started, _jobs = _capture_jobs(monkeypatch)
    cfg = SimpleNamespace(id="p", name="Plex", type=ServerType.PLEX)
    start = MagicMock(side_effect=[RuntimeError("can't start new thread"), None])
    monkeypatch.setattr("media_preview_generator.jobs.start.start_job_async", start)
    failed = MagicMock()
    monkeypatch.setattr("media_preview_generator.web.job_start.fail_unstarted_job", failed)

    runner_module.start_files_job(cfg, [("/m/e1-e2", "41"), ("/m/e1-e2", "42")], "Restore")

    assert start.call_count == 2 == manager.create_job.call_count
    assert str(failed.call_args.args[1]) == "can't start new thread"
    failed.assert_called_once_with(start.call_args_list[0].args[0], failed.call_args.args[1])


def test_failed_library_carries_the_waiting_count_too(store, monkeypatch, plex_server):
    good = _good_two_libraries()
    good.libraries[0].cells[Feature.PREVIEWS].waiting = 3
    store.replace_server(good)
    monkeypatch.setattr(runner_module.plex_counter, "count_plex", _count_failing_everywhere)
    runner = _make_runner(store, FakeRegistry([(_cfg("a"), plex_server)]))
    runner.start_check()
    runner.wait(5)

    movies = store.load()[0].libraries[0].cells[Feature.PREVIEWS]
    assert (movies.state, movies.waiting) == (CellState.ERROR, 3)


def _catch_up_runner(store, monkeypatch, result, *, chapter_thumbnails=True, in_progress=False, server_type=None):
    cfg = _cfg("a", server_type or ServerType.PLEX)
    cfg.output = {"chapter_thumbnails": chapter_thumbnails}
    monkeypatch.setattr(runner_module.plex_counter, "count_plex", lambda *_a, **_kw: result)
    monkeypatch.setattr(runner_module, "unreadable_paths", lambda _store: {})
    monkeypatch.setattr(runner_module, "catch_up_in_progress", lambda _cfg, _library_id: in_progress)
    started = []
    runner = HealthRunner(
        store,
        registry_factory=lambda: FakeRegistry([(cfg, MagicMock())]),
        markers_db_path=lambda: "/nope",
        start_files_job=lambda cfg_, files, title, **_kw: started.append((cfg_.id, sorted(files), title)),
    )
    return runner, started


def _check(runner, reason):
    runner.start_check(reason)
    runner.wait(5)


def test_a_nightly_check_starts_one_catch_up_for_previews_and_chapters(store, monkeypatch):
    runner, started = _catch_up_runner(store, monkeypatch, _catch_up_result("a"))

    _check(runner, "nightly")

    assert started == [
        (
            "a",
            [("/tv/c0.mkv", "100"), ("/tv/p0.mkv", "0"), ("/tv/p1.mkv", "1")],
            "Catch-up for TV Shows",
        )
    ]


def test_a_nightly_check_starts_no_catch_up_when_the_switch_is_off(store, monkeypatch):
    from media_preview_generator.web import builtin_jobs

    monkeypatch.setattr(
        builtin_jobs,
        "load_builtin_jobs",
        lambda: builtin_jobs.read_builtin_jobs({"library_health": {"catch_up": False}}),
    )
    runner, started = _catch_up_runner(store, monkeypatch, _catch_up_result("a"))

    _check(runner, "nightly")

    assert started == []
    assert store.load()[0].libraries


def test_catch_up_jobs_are_labelled_as_started_by_the_library_health_check(monkeypatch):
    from media_preview_generator.web import jobs as jobs_module

    manager = MagicMock()
    monkeypatch.setattr(jobs_module, "get_job_manager", lambda: manager)
    started = MagicMock()
    monkeypatch.setattr("media_preview_generator.jobs.start.start_job_async", started)
    cfg = _cfg("a")
    cfg.output = {}

    runner_module.start_files_job(cfg, [("/tv/p.mkv", "1")], "Catch-up for TV Shows")

    assert manager.create_job.call_args.kwargs["config"]["source"] == "library_health"
    assert started.call_args.args[1]["source"] == "library_health"


def test_a_manual_check_never_starts_jobs(store, monkeypatch):
    runner, started = _catch_up_runner(store, monkeypatch, _catch_up_result("a"))

    _check(runner, "manual")

    assert started == []


def test_catch_up_leaves_chapters_out_when_chapter_thumbnails_are_off(store, monkeypatch):
    runner, started = _catch_up_runner(store, monkeypatch, _catch_up_result("a"), chapter_thumbnails=False)

    _check(runner, "nightly")

    assert [path for _id, files, _title in started for path, _item in files] == ["/tv/p0.mkv", "/tv/p1.mkv"]


def test_catch_up_skips_a_library_with_more_than_the_straggler_limit(store, monkeypatch):
    big = _catch_up_result("a", previews=runner_module.CATCH_UP_MAX_FILES + 1, chapters=0)
    runner, started = _catch_up_runner(store, monkeypatch, big)

    _check(runner, "nightly")

    assert started == []


def test_catch_up_skips_a_library_whose_last_catch_up_is_still_going(store, monkeypatch):
    runner, started = _catch_up_runner(store, monkeypatch, _catch_up_result("a"), in_progress=True)

    _check(runner, "nightly")

    assert started == []


def test_catch_up_is_for_plex_servers_only(store, monkeypatch):
    runner, started = _catch_up_runner(store, monkeypatch, _catch_up_result("a"), server_type=ServerType.EMBY)
    monkeypatch.setattr(runner_module.embyish_counter, "count_embyish", lambda *_a, **_kw: _catch_up_result("a"))

    _check(runner, "nightly")

    assert started == []


def test_catch_up_skips_a_server_whose_check_failed(store, monkeypatch):
    runner, started = _catch_up_runner(store, monkeypatch, _catch_up_result("a"))
    # Last night's rows, which this check must not act on.
    store.replace_server(_catch_up_result("a"))
    monkeypatch.setattr(runner_module.plex_counter, "count_plex", MagicMock(side_effect=RuntimeError("down")))

    _check(runner, "nightly")

    assert started == []


@pytest.mark.parametrize(
    ("status", "server_id", "config", "expected"),
    [
        ("pending", "a", {"catch_up_library_id": "1"}, True),
        ("running", "a", {"catch_up_library_id": "1"}, True),
        ("completed", "a", {"catch_up_library_id": "1"}, False),
        ("running", "b", {"catch_up_library_id": "1"}, False),
        ("running", "a", {"catch_up_library_id": "2"}, False),
        ("running", "a", {}, False),
    ],
    ids=["pending", "running", "finished", "other-server", "other-library", "not-a-catch-up"],
)
def test_catch_up_in_progress_looks_for_a_live_job_of_that_library(monkeypatch, status, server_id, config, expected):
    from media_preview_generator.web import job_models
    from media_preview_generator.web import jobs as jobs_module

    job = SimpleNamespace(server_id=server_id, status=job_models.JobStatus(status), config=config)
    monkeypatch.setattr(jobs_module, "get_job_manager", lambda: SimpleNamespace(get_all_jobs=lambda: [job]))

    assert runner_module.catch_up_in_progress(_cfg("a"), "1") is expected


def test_a_catch_up_is_found_by_its_library_not_by_the_job_name(monkeypatch):
    """Another library of the same name on the server is not held back; the started one is, until it finishes."""
    from media_preview_generator.web import job_models
    from media_preview_generator.web import jobs as jobs_module

    created = []

    class FakeJobManager:
        def create_job(self, *, library_name, **kwargs):
            job = SimpleNamespace(
                id="j1",
                server_id=kwargs["server_id"],
                status=job_models.JobStatus.RUNNING,
                library_name=library_name,
                config=kwargs["config"],
            )
            created.append(job)
            return job

        def get_all_jobs(self):
            return created

    manager = FakeJobManager()
    monkeypatch.setattr(jobs_module, "get_job_manager", lambda: manager)
    monkeypatch.setattr("media_preview_generator.jobs.start.start_job_async", lambda *_a, **_kw: None)
    cfg = _cfg("a")
    cfg.output = {}
    runner = HealthRunner(
        MagicMock(),
        registry_factory=lambda: None,
        markers_db_path=lambda: "/nope",
        start_files_job=runner_module.start_files_job,
    )
    runner._store.todo_for.return_value = [TodoFile(Feature.PREVIEWS, "/tv/p.mkv", "p", "1", False, "1")]
    library = _catch_up_result("a").libraries[0]

    runner._catch_up_library(cfg, library)

    assert [job.library_name for job in created] == ["Catch-up for TV Shows: 1 file"]
    assert runner_module.catch_up_in_progress(cfg, "1") is True
    assert runner_module.catch_up_in_progress(cfg, "2") is False
    created[0].status = job_models.JobStatus.COMPLETED
    assert runner_module.catch_up_in_progress(cfg, "1") is False


def _intro_result(server_id="a", **cell):
    cells = {Feature.INTRO: Cell(CellState.COUNTED, **cell)}
    return ServerResult(server_id, f"name-{server_id}", "plex", [LibraryResult("1", "TV", "show", 9, cells)], [])


def test_a_check_reads_the_older_answers_once_and_saves_their_count(store, monkeypatch, plex_server):
    get_settings_manager().set("markers", {"sources": [{"id": "credits_text", "enabled": False}]})
    older = {Feature.INTRO: frozenset({"/tv/a.mkv"})}
    asked = []
    monkeypatch.setattr(runner_module, "older_answers", lambda db, settings: asked.append((db, settings)) or older)
    given = []

    def count(cfg, server, **kwargs):
        given.append(kwargs["older"])
        return _intro_result(cfg.id, total=9, done=5, older=4)

    monkeypatch.setattr(runner_module.plex_counter, "count_plex", count)
    runner = _make_runner(store, FakeRegistry([(_cfg("a"), plex_server), (_cfg("b"), plex_server)]))

    _check(runner, "manual")

    ((db_path, settings),) = asked
    assert db_path == "/nope"
    assert (settings.reads_credit_text, settings.matches_season_audio) == (False, True)
    assert given == [older, older]
    assert store.load()[0].libraries[0].cells[Feature.INTRO].older == 4


@pytest.mark.parametrize("error", [runner_module.MarkersDbError("broken"), RuntimeError("broken")])
def test_older_answers_that_cant_be_read_keep_the_last_older_count(
    store, monkeypatch, plex_server, loguru_caplog, error
):
    store.replace_server(_intro_result("a", total=9, done=5, older=4))
    store.replace_server(_intro_result("b", total=9, done=5, older=2))
    monkeypatch.setattr(runner_module, "older_answers", MagicMock(side_effect=error))
    given = []

    def count(cfg, server, **kwargs):
        given.append((kwargs["markers_error"], kwargs["older"]))
        return _intro_result(cfg.id, total=10, done=8)

    monkeypatch.setattr(runner_module.plex_counter, "count_plex", count)

    _check(_make_runner(store, FakeRegistry([(_cfg("a"), plex_server), (_cfg("b"), plex_server)])), "manual")

    assert given == [("", {}), ("", {})]
    cells = {server.server_id: server.libraries[0].cells[Feature.INTRO] for server in store.load()}
    assert {sid: (c.state, c.total, c.done, c.older) for sid, c in cells.items()} == {
        "a": (CellState.COUNTED, 10, 8, 4),
        "b": (CellState.COUNTED, 10, 8, 2),
    }
    assert loguru_caplog.text.count("results of earlier versions") == 1


def test_a_failed_cell_keeps_the_last_older_count(store, monkeypatch, plex_server):
    store.replace_server(_intro_result(total=9, done=5, older=4))
    failed = _intro_result()
    failed.libraries[0].cells[Feature.INTRO] = Cell(CellState.ERROR, reason="db locked")
    monkeypatch.setattr(runner_module.plex_counter, "count_plex", lambda *_a, **_kw: failed)

    _check(_make_runner(store, FakeRegistry([(_cfg("a"), plex_server)])), "manual")

    cell = store.load()[0].libraries[0].cells[Feature.INTRO]
    assert (cell.state, cell.older) == (CellState.ERROR, 4)


def test_cell_results_saved_before_older_existed_read_as_zero():
    stored = Cell(CellState.COUNTED, total=3, done=3).to_dict()
    del stored["older"]

    assert Cell.from_dict(stored).older == 0


def test_a_nightly_check_never_redoes_older_results(store, monkeypatch):
    result = _catch_up_result("a", previews=0, chapters=0)
    result.libraries[0].cells[Feature.CREDITS] = Cell(CellState.COUNTED, total=9, done=9, older=9)
    runner, started = _catch_up_runner(store, monkeypatch, result)

    _check(runner, "nightly")

    assert started == []
    assert store.load()[0].libraries[0].cells[Feature.CREDITS].older == 9


@pytest.mark.parametrize("key", ["previews", "chapter_thumbnails", "loudness", "voice"])
def test_library_health_needs_an_older_count_before_this_version_is_raised(key):
    assert results_registry.current_version(key) == (1,), (
        f"{key} has a new results version, so results can be older now: Library Health needs their count "
        "(Cell.older), as Intro and Credits have"
    )
