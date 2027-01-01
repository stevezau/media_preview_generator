"""Tests for library_health.runner: the nightly check and its catch-up, and what a failed check keeps."""

import json
from unittest.mock import MagicMock

import pytest
from loguru import logger

from media_preview_generator.library_health import runner as runner_module
from media_preview_generator.library_health.models import Cell, CellState, CheckProgress, Feature
from media_preview_generator.library_health.store import HealthStore
from tests.library_health.runner_helpers import FakeRegistry, _catch_up_result, _cfg


@pytest.fixture
def store(tmp_path):
    return HealthStore(str(tmp_path / "health.db"))


@pytest.fixture(autouse=True)
def _no_markers_db(monkeypatch):
    monkeypatch.setattr(runner_module, "nothing_found", lambda _path: {})


@pytest.fixture(autouse=True)
def _catch_up_on(monkeypatch):
    monkeypatch.setattr(
        "media_preview_generator.web.builtin_jobs.load_builtin_jobs",
        lambda: {"library_health": {"enabled": True, "catch_up": True}},
    )
    monkeypatch.setattr(runner_module, "catch_up_in_progress", lambda *_: False)


@pytest.fixture
def log():
    lines: list[str] = []
    sink = logger.add(lambda message: lines.append(message.record["message"]), level="INFO")
    yield lines
    logger.remove(sink)


def _runner(store, monkeypatch, result, starter):
    monkeypatch.setattr(runner_module.plex_counter, "count_plex", lambda *_a, **_kw: result())
    cfg = _cfg("a")
    cfg.output = {"chapter_thumbnails": True}
    return runner_module.HealthRunner(
        store,
        registry_factory=lambda: FakeRegistry([(cfg, MagicMock())]),
        markers_db_path=lambda: "/nope",
        start_files_job=starter,
    )


def _nightly(runner):
    runner.start_check("nightly")
    runner.wait(5)


def _two_libraries():
    result = _catch_up_result("a", library_id="1", name="Movies")
    other = _catch_up_result("a", library_id="2", name="TV Shows")
    result.libraries += other.libraries
    result.todo += other.todo
    return result


def test_a_cell_that_errored_tonight_starts_no_job_from_last_nights_rows(store, monkeypatch):
    store.replace_server(_catch_up_result("a"))

    def errored():
        result = _catch_up_result("a", previews=0, chapters=0)
        result.libraries[0].cells = {
            Feature.PREVIEWS: Cell(CellState.ERROR, reason="mount lost"),
            Feature.CHAPTERS: Cell(CellState.COUNTED, total=1, done=1),
        }
        return result

    starter = MagicMock()
    runner = _runner(store, monkeypatch, errored, starter)

    _nightly(runner)

    assert store.todo_for("a", "1", Feature.PREVIEWS), "last night's rows are carried forward"
    starter.assert_not_called()


def test_one_librarys_catch_up_failing_does_not_stop_the_next(store, monkeypatch, log):
    titles = []

    def starter(_cfg_, _files, title, **_kw):
        titles.append(title)
        if len(titles) == 1:
            raise RuntimeError("no job")

    _nightly(_runner(store, monkeypatch, _two_libraries, starter))

    assert titles == ["Catch-up for Movies", "Catch-up for TV Shows"]
    assert "Could not start the catch-up for Movies on name-a" in log


def test_cancelling_during_the_catch_up_leaves_the_other_libraries_out(store, monkeypatch):
    titles = []
    runner = None

    def starter(_cfg_, _files, title, **_kw):
        titles.append(title)
        runner.cancel()

    runner = _runner(store, monkeypatch, _two_libraries, starter)

    _nightly(runner)

    assert titles == ["Catch-up for Movies"]


@pytest.mark.parametrize(("kind", "running"), [("check", "a check"), ("reread", "a Plex re-read")])
def test_a_nightly_check_that_cannot_start_says_what_was_running(monkeypatch, log, kind, running):
    busy = MagicMock()
    busy.start_check.return_value = (False, CheckProgress(kind=kind, started_at=0.0, reason="manual"))
    monkeypatch.setattr(runner_module, "get_runner", lambda: busy)

    runner_module.nightly_check()

    assert f"Library Health: skipped the nightly check because {running} is still running" in log


@pytest.mark.parametrize("where", ["server", "run"])
def test_a_failed_check_is_shown_without_the_password_in_the_servers_url(store, monkeypatch, where):
    boom = RuntimeError("500 Server Error for url: http://user:hunter2@host/Items")

    def count():
        raise boom

    runner = _runner(store, monkeypatch, count, MagicMock())
    if where == "run":
        monkeypatch.setattr(store, "remove_missing_servers", MagicMock(side_effect=boom))

    runner.start_check()
    runner.wait(5)

    shown = runner.server_error("a") if where == "server" else runner.last_error()
    assert "****@host" in shown and "hunter2" not in shown


def test_a_check_rewrites_a_stored_row_it_cant_read(store, monkeypatch):
    with store._conn:
        store._conn.execute("INSERT INTO servers VALUES ('a', ?, 1.0)", (json.dumps({"server_id": "a"}),))
    runner = _runner(store, monkeypatch, lambda: _catch_up_result("a"), MagicMock())

    runner.start_check()
    runner.wait(5)

    assert runner.server_error("a") == ""
    assert [result.server_id for result in store.load()] == ["a"]


def test_errored_cell_keeps_not_covered(store, monkeypatch):
    first = _catch_up_result("a", chapters=0)
    first.libraries[0].cells = {
        Feature.LOUDNESS: Cell(
            CellState.COUNTED,
            total=9,
            done=2,
            not_covered=7,
            not_covered_folders=("/new/a",),
            not_covered_more_folders=True,
        )
    }
    store.replace_server(first)

    def errored():
        result = _catch_up_result("a", previews=0, chapters=0)
        result.libraries[0].cells = {Feature.LOUDNESS: Cell(CellState.ERROR, reason="db locked")}
        return result

    _nightly(_runner(store, monkeypatch, errored, MagicMock()))

    cell = store.load()[0].libraries[0].cells[Feature.LOUDNESS]
    assert (cell.state, cell.not_covered, cell.not_covered_folders, cell.not_covered_more_folders, cell.todo) == (
        CellState.ERROR,
        7,
        ("/new/a",),
        True,
        0,
    )
