"""An error in a thread's set-up, before the file's own error handling, still ends the file as failed."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.job_kinds import ItemOutcome, KindHandlers
from media_preview_generator.jobs import dispatcher as dispatcher_module
from media_preview_generator.jobs import worker as worker_module
from media_preview_generator.jobs.dispatcher import JobDispatcher
from media_preview_generator.processing.publish_results import MultiServerResult, MultiServerStatus
from tests.helpers.dispatch_builders import KEYS, dispatch_config, fresh_dispatch_state, named_pool, queued_items

PCP = "media_preview_generator.processing.multi_server.process_canonical_path"


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    with fresh_dispatch_state():
        yield


def _boom(*args, **kwargs):
    raise RuntimeError("set-up broke")


def _needs_generation(**kwargs):
    return MultiServerResult(canonical_path=kwargs["canonical_path"], status=MultiServerStatus.NEEDS_GENERATION)


def _run(handlers: KindHandlers | None):
    dispatcher = JobDispatcher(named_pool("cpu"))
    rows = MagicMock()
    try:
        with (
            patch("media_preview_generator.jobs.file_results.notify_file_result", rows),
            patch("media_preview_generator.jobs.worker.notify_file_result", rows),
            patch("media_preview_generator.web.jobs.get_job_manager"),
            patch(PCP, side_effect=_needs_generation),
        ):
            tracker = dispatcher.submit_items(
                "j1", queued_items("/m/a.mkv"), dispatch_config(), MagicMock(), handlers=handlers
            )
            assert tracker.wait(timeout=10), "the job never finished"
    finally:
        dispatcher.shutdown()
    return tracker, rows


def _assert_failed_once(tracker, rows) -> None:
    assert (tracker.successful, tracker.failed) == (0, 1)
    assert tracker.outcome_counts.get("failed") == 1
    assert tracker.failed_paths == ["/m/a.mkv"]
    rows.assert_called_once()
    assert "set-up broke" in rows.call_args.args[2]


def _custom(check_fn=None) -> KindHandlers:
    return KindHandlers(
        check_fn=check_fn or (lambda item, *, cancel_check: None),
        process_fn=lambda item, **kwargs: ItemOutcome("markers_published"),
        outcome_keys=KEYS,
    )


def test_error_before_a_preview_check(monkeypatch):
    monkeypatch.setattr(worker_module, "resolve_per_item_pin", _boom)

    _assert_failed_once(*_run(None))


def test_error_before_another_kinds_check(monkeypatch):
    real = worker_module.register_job_thread

    def check_thread_fails(job_id=""):
        if threading.current_thread().name == "job-checker":
            _boom()
        real(job_id)

    monkeypatch.setattr(worker_module, "register_job_thread", check_thread_fails)

    _assert_failed_once(*_run(_custom()))


def test_error_recording_a_checks_outcome(monkeypatch):
    monkeypatch.setattr(dispatcher_module, "normalize_outcome", _boom)

    _assert_failed_once(*_run(_custom(check_fn=lambda item, *, cancel_check: ItemOutcome("markers_published"))))


def test_error_before_a_preview_worker_processes(monkeypatch):
    real = worker_module.resolve_per_item_pin

    def worker_thread_fails(*args):
        if threading.current_thread().name != "job-checker":
            _boom()
        return real(*args)

    monkeypatch.setattr(worker_module, "resolve_per_item_pin", worker_thread_fails)

    _assert_failed_once(*_run(None))


def test_error_before_another_kinds_worker_processes(monkeypatch):
    monkeypatch.setattr(worker_module, "placed_on", _boom)

    _assert_failed_once(*_run(_custom()))
