"""The dispatch loop's busy-wait timeout: read from ``MPG_DISPATCH_POLL_S``, and events still wake the loop at once."""

from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.jobs.dispatcher import (
    DISPATCH_POLL_ENV,
    DISPATCH_POLL_S,
    JobDispatcher,
    dispatch_poll_seconds,
)
from tests.test_dispatcher_node_requeue import _pool


class TestPollSetting:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (None, DISPATCH_POLL_S),
            ("", DISPATCH_POLL_S),
            ("0.005", 0.005),
            (" 0.25 ", 0.25),
            ("0", 0.001),
            ("-3", 0.001),
            ("5", 1.0),
        ],
    )
    def test_reads_and_clamps_the_value(self, monkeypatch, raw, expected):
        if raw is None:
            monkeypatch.delenv(DISPATCH_POLL_ENV, raising=False)
        else:
            monkeypatch.setenv(DISPATCH_POLL_ENV, raw)

        assert dispatch_poll_seconds() == pytest.approx(expected)

    @pytest.mark.parametrize("raw", ["fast", "nan", "inf", "0,1"])
    def test_a_value_that_isnt_a_number_falls_back_with_one_warning(self, monkeypatch, raw):
        monkeypatch.setenv(DISPATCH_POLL_ENV, raw)

        with patch("media_preview_generator.jobs.dispatcher.logger") as log:
            assert dispatch_poll_seconds() == DISPATCH_POLL_S

        log.warning.assert_called_once()

    def test_the_dispatcher_reads_it_once_at_start(self, monkeypatch):
        monkeypatch.setenv(DISPATCH_POLL_ENV, "0.02")
        dispatcher = JobDispatcher(_pool((None, "local")))
        monkeypatch.setenv(DISPATCH_POLL_ENV, "0.5")

        assert dispatcher._poll_s == pytest.approx(0.02)


class _LoopUnderTest:
    """The dispatch loop on its own thread, workers always busy, counting passes. Only the steps that would reach
    outside the dispatcher are stubbed; completions, cancellations and cleanup run for real."""

    def __init__(self, monkeypatch, worker_done: threading.Event | None = None):
        monkeypatch.setenv(DISPATCH_POLL_ENV, "1.0")
        self.dispatcher = JobDispatcher(_pool((None, "local")))
        self.passes = 0
        self.pass_started = threading.Event()
        d = self.dispatcher
        if worker_done is not None:
            d._worker_done = worker_done
            d.worker_pool._worker_done_event = worker_done
            for worker in d.worker_pool.workers:
                worker._done_event = worker_done

        def _count_pass():
            self.passes += 1
            self.pass_started.set()

        for step in ("_submit_checks", "_assign_tasks", "_emit_worker_updates", "_log_progress"):
            monkeypatch.setattr(d, step, MagicMock())
        monkeypatch.setattr(d, "_emit_progress_updates", _count_pass)
        monkeypatch.setattr(d, "_all_idle", lambda: False)
        monkeypatch.setattr(d.worker_pool, "has_busy_workers", lambda: True)
        monkeypatch.setattr("media_preview_generator.jobs.group_runtime.refresh_worker_groups", lambda pool: None)
        d._has_work.set()
        self.thread = threading.Thread(target=d._dispatch_loop, daemon=True)

    def __enter__(self):
        self.thread.start()
        assert self.pass_started.wait(2), "the loop made its first pass"
        # The first pass ends in the 1 s wait; give it time to get there.
        time.sleep(0.05)
        self.pass_started.clear()
        return self

    def __exit__(self, *exc):
        self.dispatcher._shutdown = True
        self.dispatcher._wake_loop()
        self.thread.join(2)

    def next_pass_within(self, seconds: float) -> bool:
        return self.pass_started.wait(seconds)


def _submit(d: JobDispatcher) -> None:
    from media_preview_generator.job_kinds import KindHandlers
    from tests.test_dispatcher_node_requeue import KEYS, _items

    handlers = KindHandlers(check_fn=lambda item, *, cancel_check: None, process_fn=MagicMock(), outcome_keys=KEYS)
    config = MagicMock(cpu_threads=1, gpu_threads=0, scan_workers=1, server_id_filter=None)
    d.submit_items("new", _items("/m/1.mkv"), config, MagicMock(), kind="intro_credits", handlers=handlers)


def _park(d: JobDispatcher) -> None:
    tracker = MagicMock(detached=False, park_requested=False)
    tracker.done_event.is_set.return_value = False
    d._trackers["parked"] = tracker
    assert d.request_park("parked")


def _cancel(d: JobDispatcher) -> None:
    d._trackers["j"] = MagicMock()
    d.cancel_job("j")


class TestEventsWakeTheLoop:
    """With a 1 s poll, each event must start a pass well before the timeout would."""

    @pytest.mark.parametrize(
        "event",
        [
            pytest.param(lambda d: d.worker_pool.workers[0]._done_event.set(), id="worker-done"),
            pytest.param(_cancel, id="cancel"),
            pytest.param(_submit, id="new-job"),
            pytest.param(_park, id="park"),
            pytest.param(lambda d: d.wake(), id="wake"),
        ],
    )
    def test_an_event_wakes_the_loop_at_once(self, monkeypatch, event):
        with _LoopUnderTest(monkeypatch) as loop:
            started = time.monotonic()
            event(loop.dispatcher)

            assert loop.next_pass_within(0.5)
            assert time.monotonic() - started < 0.5

    def test_shutdown_ends_the_loop_at_once(self, monkeypatch):
        loop = _LoopUnderTest(monkeypatch)
        with loop:
            started = time.monotonic()
            loop.dispatcher.shutdown()
            loop.thread.join(0.5)

            assert not loop.thread.is_alive()
            assert time.monotonic() - started < 0.5

    def test_without_an_event_the_loop_waits_out_the_poll(self, monkeypatch):
        with _LoopUnderTest(monkeypatch) as loop:
            assert not loop.next_pass_within(0.3)

    def test_an_event_during_a_pass_gets_a_pass_after_it(self, monkeypatch):
        """The event is cleared before each pass, so a worker finishing while a pass runs isn't cleared away after the
        wait: the loop goes round again at once."""
        with _LoopUnderTest(monkeypatch) as loop:
            d = loop.dispatcher
            counted = d._emit_progress_updates
            fired = []

            def pass_that_sees_a_worker_finish():
                counted()
                if not fired:
                    fired.append(1)
                    d._worker_done.set()

            monkeypatch.setattr(d, "_emit_progress_updates", pass_that_sees_a_worker_finish)
            before = loop.passes
            d._worker_done.set()
            deadline = time.monotonic() + 0.5
            while loop.passes < before + 2 and time.monotonic() < deadline:
                time.sleep(0.01)

            assert loop.passes >= before + 2, "the set during the pass got a pass of its own"


class TestWorkerSignalsLast:
    def test_the_done_signal_comes_after_the_workers_last_bookkeeping(self):
        """The loop may look the moment the event is set: by then the worker's counters and GPU record are final."""
        from media_preview_generator.jobs.worker import Worker
        from media_preview_generator.processing.multi_server import MultiServerResult, MultiServerStatus
        from media_preview_generator.processing.types import ProcessableItem

        worker = Worker(0, "CPU")
        worker._done_event = threading.Event()
        seen: list[bool] = []
        item = ProcessableItem(canonical_path="/m/1.mkv", server_id="s1", title="1")
        result = MultiServerResult(canonical_path="/m/1.mkv", status=MultiServerStatus.PUBLISHED)
        with (
            patch("media_preview_generator.processing.multi_server.process_canonical_path", return_value=result),
            patch.object(Worker, "_record_gpu_file", lambda self, **kw: seen.append(self._done_event.is_set())),
        ):
            worker.assign_task(item, MagicMock(), MagicMock(), job_id="j")
            worker.current_thread.join(5)

        assert seen == [False]
        assert worker._done_event.is_set()

    def test_completion_waits_briefly_for_a_worker_that_signalled(self):
        """A worker that set the event may still be leaving its thread: the completion check joins it briefly."""
        from media_preview_generator.jobs.worker import Worker

        worker = Worker(0, "CPU")
        worker.is_busy = True
        leaving = threading.Event()

        def finish():
            worker._done_signalled = True
            leaving.set()
            time.sleep(0.002)

        worker.current_thread = threading.Thread(target=finish)
        worker.current_thread.start()
        leaving.wait(1)

        assert worker.check_completion() is True
