"""Journey tests for the start-up JobGate.

The gate bounds how many jobs are starting up (config load, server queries, building the file list) at once, and a
job gives its slot back as soon as its files are submitted to the dispatcher. It exists to stop webhook bursts from
hammering media-server APIs.

Each test drives real jobs through ``_start_job_async`` with ``run_processing`` mocked to block on a
``threading.Event`` so the test controls release timing. A stub that calls ``on_dispatch_start`` stands in for a job
whose files were submitted. External boundaries (Plex API, FFmpeg, publishers) are mocked; the Flask app, JobManager,
JobGate, and ``_start_job_async`` itself run for real.

Matrix:
  1. basic_slots            — 2 slots + 3 jobs still starting up → 2 enter, 1 PENDING with the "Queued" text
  2. drain_on_complete      — finishing 1 starting-up job admits the waiting 3rd
  3. priority_at_gate       — 1 slot, 3 waiters; high-pri jumps normal/low
  4. cancel_while_waiting   — cancelled waiter releases without consuming
  5. pause_skips_gate       — global pause bails before gate entirely
  6. run_processing_raises  — gate released on exception path
  7. startup_requeue_flood  — 12 simultaneous starts with 3 slots serialise
  8. slot_back_after_submit — a job whose files are submitted no longer blocks the next job's start-up
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from tests.helpers.waiting import wait_for

# tests/test_preview_retry_deadline.py imports ``app`` and ``_reset_singletons`` from this file. It sits outside this
# folder, so neither may depend on a fixture of the journeys conftest.
from .conftest import build_journey_app, make_plex_config_folder
from .conftest import reset_web_singletons as _reset_singletons  # noqa: F401

pytestmark = pytest.mark.journey


@pytest.fixture(autouse=True)
def _job_gate():
    """Give each test a job gate with no per-kind limit, and clear the process-wide in-flight job ids after it."""
    import media_preview_generator.web.job_gate as gate_mod
    import media_preview_generator.web.routes.job_runner as jr_mod

    gate_mod.reset_job_gate()
    # Kind-aware admission has separate real-runner and contention coverage.
    gate_mod._gate = gate_mod.JobGate(kind_capacity_provider=None)
    yield
    with jr_mod._inflight_lock:
        jr_mod._inflight_jobs.clear()
    gate_mod.reset_job_gate()


@pytest.fixture()
def app(tmp_path, monkeypatch):
    return build_journey_app(
        tmp_path,
        monkeypatch,
        {
            "setup_complete": True,
            "webhook_enabled": True,
            "media_servers": [
                {
                    "id": "plex-1",
                    "type": "plex",
                    "name": "Plex Main",
                    "enabled": True,
                    "url": "http://plex:32400",
                    "auth": {"token": "tok"},
                    "libraries": [{"id": "1", "name": "Movies", "enabled": True}],
                    "output": {"adapter": "plex_bundle", "plex_config_folder": make_plex_config_folder(tmp_path)},
                }
            ],
        },
    )


def _job_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name.endswith("(run_job)") and t.is_alive()]


@contextmanager
def _job_runs(app, run_processing) -> Iterator[None]:
    """Run jobs with ``run_processing`` stubbed, and leave no job thread behind.

    On the way out, pass or fail, a blocking stub is released and every job thread is joined while the stub is still
    in place, so none reaches the real orchestrator or the next test's managers.
    """
    with (
        app.app_context(),
        patch("media_preview_generator.jobs.orchestrator.run_processing", side_effect=run_processing),
    ):
        try:
            yield
        finally:
            if isinstance(run_processing, _BlockingRunProcessing):
                run_processing.release_all()
            for thread in _job_threads():
                thread.join(timeout=15.0)
            assert not _job_threads(), "job threads outlived the test"


def _set_slots(monkeypatch, slots: int) -> None:
    import media_preview_generator.web.job_gate as gate_mod

    monkeypatch.setattr(gate_mod, "STARTUP_SLOTS", slots)


def _current_item(job_id: str) -> str:
    from media_preview_generator.web.jobs import get_job_manager

    return get_job_manager().get_job(job_id).progress.current_item or ""


def _queued(job_id: str) -> bool:
    return _current_item(job_id).startswith("Queued:")


def _wait_until_finished(job_ids) -> None:
    from media_preview_generator.web.jobs import get_job_manager

    jm = get_job_manager()
    wait_for(
        lambda: all(jm.get_job(j).status.value in ("completed", "cancelled") for j in job_ids),
        what=lambda: f"every job to finish, got {[jm.get_job(j).status.value for j in job_ids]}",
    )


class _BlockingRunProcessing:
    """Build a ``run_processing`` stub that blocks until the test releases it.

    Each job gets its own Event and records its entry + release. The gate
    tests need this because ``run_processing``'s real implementation does
    real work — we only care that the *gate* admission happened.

    ``release_all`` is sticky: releasing the running jobs frees their
    slots, so the gate admits a waiting job right after, and that job
    must not block for the full 30 s wait (the teardown's drain would run
    past the test timeout).

    ``submits`` makes the stub call ``on_dispatch_start`` first, as the orchestrator does right before it submits a
    job's files; that is where the job gives its start-up slot back.
    """

    def __init__(self, submits: bool = False):
        self._submits = submits
        self._lock = threading.Lock()
        self._events: dict[str, threading.Event] = {}
        self._entered: list[str] = []
        self._released_all = False

    def _event_for(self, job_id: str) -> threading.Event:
        with self._lock:
            if job_id not in self._events:
                self._events[job_id] = threading.Event()
                if self._released_all:
                    self._events[job_id].set()
            return self._events[job_id]

    def entered(self) -> list[str]:
        with self._lock:
            return list(self._entered)

    def release(self, job_id: str) -> None:
        self._event_for(job_id).set()

    def release_all(self) -> None:
        with self._lock:
            self._released_all = True
            for ev in self._events.values():
                ev.set()

    def __call__(self, config, selected_gpus, **kwargs):
        job_id = kwargs.get("job_id") or ""
        with self._lock:
            self._entered.append(job_id)
        if self._submits:
            kwargs["on_dispatch_start"]()
        self._event_for(job_id).wait(timeout=30.0)
        return {"outcome": {"generated": 0}}


@pytest.mark.real_job_async
class TestStartupGate:
    """Pin the start-up slot contract. Each test narrates the shape it's guarding.

    All tests opt out of the conftest ``_sync_start_job_async`` shim —
    the gate's whole point is admitting one thread while another blocks,
    which requires real daemon threads.
    """

    def test_basic_slots_hold_excess_in_pending(self, app, monkeypatch):
        """2 start-up slots, 3 jobs still starting up → exactly 2 enter run_processing; the 3rd stays PENDING with
        the "Queued" current_item message counting the busy slots.

        Submits the first 2 jobs, waits for them to BOTH reach run_processing (so the slots are definitely taken),
        THEN submits the waiter. This avoids races where the waiter's config-load runs faster/slower than its peers
        — by the time its acquire() is called, the slots are already gone and it enters the "Queued:" state
        deterministically.
        """
        from media_preview_generator.web.jobs import JobStatus, get_job_manager
        from media_preview_generator.web.routes.job_runner import _start_job_async

        _set_slots(monkeypatch, 2)
        blocker = _BlockingRunProcessing()

        with _job_runs(app, blocker):
            jm = get_job_manager()
            active_ids = [jm.create_job(library_name=f"Active {i}", config={}).id for i in range(2)]
            for jid in active_ids:
                _start_job_async(jid, None)
            wait_for(
                lambda: len(blocker.entered()) == 2,
                timeout=10.0,
                what=lambda: (
                    f"First 2 jobs must reach run_processing with 2 start-up slots; got {len(blocker.entered())}"
                ),
            )

            waiter_id = jm.create_job(library_name="Waiter", config={}).id
            _start_job_async(waiter_id, None)

            expected = "Queued: waiting to start (2 of 2 jobs starting up)"
            wait_for(
                lambda: jm.get_job(waiter_id).progress.current_item == expected,
                timeout=10.0,
                what=lambda: f"Waiter must show {expected!r}; got {jm.get_job(waiter_id).progress.current_item!r}",
            )
            assert jm.get_job(waiter_id).status is JobStatus.PENDING
            assert len(blocker.entered()) == 2, (
                f"Waiter must not leak into run_processing; entered={len(blocker.entered())}"
            )

            blocker.release_all()
            _wait_until_finished((*active_ids, waiter_id))

    def test_waiting_job_is_admitted_when_active_completes(self, app, monkeypatch):
        """Finishing a running job must wake the queued waiter within 1s
        (the gate's poll interval) and actually call run_processing.

        With 2 start-up slots, 3 jobs = 2 starting up + 1 waiting — the shape this test needs.
        """
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.routes.job_runner import _start_job_async

        _set_slots(monkeypatch, 2)
        blocker = _BlockingRunProcessing()

        with _job_runs(app, blocker):
            jm = get_job_manager()
            job_ids = [jm.create_job(library_name=f"Job {i}", config={}).id for i in range(3)]
            for jid in job_ids:
                _start_job_async(jid, None)

            wait_for(lambda: len(blocker.entered()) == 2, timeout=3.0)
            waiting_id = [j for j in job_ids if j not in blocker.entered()][0]
            already_entered = set(blocker.entered())

            # Release one — the queued 3rd must now enter run_processing.
            blocker.release(blocker.entered()[0])
            wait_for(
                lambda: waiting_id in blocker.entered(),
                timeout=3.0,
                what=lambda: (
                    f"Waiting job {waiting_id[:8]} was never admitted after a peer finished. "
                    f"Entered set: {blocker.entered()}, started with: {already_entered}"
                ),
            )

            blocker.release_all()
            _wait_until_finished(job_ids)

    def test_priority_breaks_ties_at_gate(self, app, monkeypatch):
        """cap=1, submit pri=3 first (hogs slot), then pri=3, pri=1, pri=2
        as waiters. After hog releases, admission order must be 1 → 2 → 3
        (NOT FIFO). This is the "Sonarr webhook jumps the scheduled
        full-scan" behaviour the plan explicitly called out."""
        from media_preview_generator.web.jobs import PRIORITY_NORMAL, get_job_manager
        from media_preview_generator.web.routes.job_runner import _start_job_async

        PRIORITY_HIGH = 1
        PRIORITY_LOW = 3
        _set_slots(monkeypatch, 1)
        blocker = _BlockingRunProcessing()

        with _job_runs(app, blocker):
            jm = get_job_manager()
            # First job holds the single slot.
            hog = jm.create_job(library_name="Hog", config={}, priority=PRIORITY_LOW)
            _start_job_async(hog.id, None)
            wait_for(lambda: hog.id in blocker.entered(), timeout=3.0)

            # Now queue three waiters in NON-priority order.
            low = jm.create_job(library_name="Low", config={}, priority=PRIORITY_LOW)
            high = jm.create_job(library_name="High", config={}, priority=PRIORITY_HIGH)
            normal = jm.create_job(library_name="Normal", config={}, priority=PRIORITY_NORMAL)
            _start_job_async(low.id, None)
            _start_job_async(high.id, None)
            _start_job_async(normal.id, None)

            # Let the waiters settle into the gate's heap.
            wait_for(
                lambda: all(jm.get_job(j.id).progress.current_item.startswith("Queued:") for j in (low, high, normal)),
                timeout=3.0,
            )

            # Release the hog; the next admit must be HIGH (pri=1).
            before = set(blocker.entered())
            blocker.release(hog.id)
            wait_for(
                lambda: high.id in blocker.entered() and high.id not in before,
                timeout=3.0,
                what=lambda: (
                    f"Priority inversion: high-pri job was not admitted next. "
                    f"Entered after hog release: {[j for j in blocker.entered() if j not in before]!r} — "
                    f"expected high={high.id[:8]} first."
                ),
            )

            # Release high; next admit must be NORMAL (pri=2).
            before = set(blocker.entered())
            blocker.release(high.id)
            wait_for(
                lambda: normal.id in blocker.entered() and normal.id not in before,
                timeout=3.0,
                what=lambda: (
                    f"Priority inversion: normal-pri should follow high-pri, not low-pri. "
                    f"Newly entered: {[j for j in blocker.entered() if j not in before]!r}"
                ),
            )

            # Release normal; low (queued first) finally gets its turn.
            before = set(blocker.entered())
            blocker.release(normal.id)
            wait_for(lambda: low.id in blocker.entered() and low.id not in before, timeout=3.0)

            blocker.release_all()
            _wait_until_finished([j.id for j in (hog, low, high, normal)])

    def test_same_priority_waiters_admit_in_submission_order(self, app, monkeypatch):
        """Jobs of one priority are admitted oldest first: the gate queues by ``(created_at, job_id)`` within a
        priority. The test above covers distinct priorities.
        """
        from media_preview_generator.web.jobs import PRIORITY_NORMAL, get_job_manager
        from media_preview_generator.web.routes.job_runner import _start_job_async

        _set_slots(monkeypatch, 1)
        blocker = _BlockingRunProcessing()

        with _job_runs(app, blocker):
            jm = get_job_manager()
            hog = jm.create_job(library_name="Hog", config={}, priority=PRIORITY_NORMAL)
            _start_job_async(hog.id, None)
            wait_for(lambda: hog.id in blocker.entered(), timeout=5.0)

            # Submit three waiters at the SAME priority in deliberate order.
            first = jm.create_job(library_name="First waiter", config={}, priority=PRIORITY_NORMAL)
            _start_job_async(first.id, None)
            wait_for(lambda: (jm.get_job(first.id).progress.current_item or "").startswith("Queued:"), timeout=5.0)
            second = jm.create_job(library_name="Second waiter", config={}, priority=PRIORITY_NORMAL)
            _start_job_async(second.id, None)
            wait_for(lambda: (jm.get_job(second.id).progress.current_item or "").startswith("Queued:"), timeout=5.0)
            third = jm.create_job(library_name="Third waiter", config={}, priority=PRIORITY_NORMAL)
            _start_job_async(third.id, None)
            wait_for(lambda: (jm.get_job(third.id).progress.current_item or "").startswith("Queued:"), timeout=5.0)

            # Release the hog → first waiter should admit.
            before = set(blocker.entered())
            blocker.release(hog.id)
            wait_for(
                lambda: first.id in blocker.entered() and first.id not in before,
                timeout=3.0,
                what=("First-submitted same-priority waiter must admit first (FIFO-within-priority)"),
            )

            before = set(blocker.entered())
            blocker.release(first.id)
            wait_for(lambda: second.id in blocker.entered() and second.id not in before, timeout=3.0)

            before = set(blocker.entered())
            blocker.release(second.id)
            wait_for(lambda: third.id in blocker.entered() and third.id not in before, timeout=3.0)

            blocker.release_all()
            _wait_until_finished([j.id for j in (hog, first, second, third)])

    def test_cancel_while_waiting_releases_cleanly(self, app, monkeypatch):
        """A cancel request for a job queued at the gate makes its runner end it, without taking or freeing a slot,
        and the job queued behind it is the next one admitted."""
        from media_preview_generator.web.job_gate import get_job_gate
        from media_preview_generator.web.jobs import JobStatus, get_job_manager
        from media_preview_generator.web.routes.job_runner import _start_job_async

        _set_slots(monkeypatch, 1)
        blocker = _BlockingRunProcessing()

        with _job_runs(app, blocker):
            jm = get_job_manager()
            hog = jm.create_job(library_name="Hog", config={})
            _start_job_async(hog.id, None)
            wait_for(lambda: hog.id in blocker.entered(), what="the first job to start")

            waiter = jm.create_job(library_name="Waiter", config={})
            _start_job_async(waiter.id, None)
            wait_for(lambda: _queued(waiter.id), what="the waiter to queue")
            behind = jm.create_job(library_name="Behind", config={})
            _start_job_async(behind.id, None)
            wait_for(lambda: _queued(behind.id), what="the second waiter to queue")
            assert get_job_gate().snapshot()[:2] == (1, 2)

            jm.request_cancellation(waiter.id)

            wait_for(
                lambda: jm.get_job(waiter.id).status is JobStatus.CANCELLED,
                what="the waiting runner to cancel its job",
            )
            assert get_job_gate().snapshot()[:2] == (1, 1), "the hog keeps its slot and one job still waits"

            blocker.release(hog.id)
            wait_for(lambda: behind.id in blocker.entered(), what="the job behind the cancelled one to start")
            assert waiter.id not in blocker.entered()

    def test_pause_skips_gate_entirely(self, app, monkeypatch):
        """When global processing_paused=True, jobs bail BEFORE the gate
        (before acquiring a start-up slot). Gate's _active must stay at 0 even
        though a job was 'started'."""
        from media_preview_generator.web.job_gate import get_job_gate
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.routes.job_runner import _start_job_async
        from media_preview_generator.web.settings_manager import get_settings_manager

        _set_slots(monkeypatch, 3)
        blocker = _BlockingRunProcessing()

        with _job_runs(app, blocker):
            get_settings_manager().processing_paused = True
            jm = get_job_manager()
            job = jm.create_job(library_name="Paused Job", config={})
            _start_job_async(job.id, None)

            # Positive signal: the job's thread ran to the end (and bailed) before we check the gate.
            wait_for(lambda: not _job_threads(), what="the paused job's thread to exit")
            assert blocker.entered() == [], (
                f"run_processing must NOT be called while globally paused; entered={blocker.entered()}"
            )
            active, waiting, _ = get_job_gate().snapshot()
            assert active == 0 and waiting == 0, (
                f"Paused-out job must not touch the gate; snapshot=({active}, {waiting})"
            )

    def test_run_processing_raises_releases_slot(self, app, monkeypatch):
        """An exception in run_processing fails the job and gives the slot back. Without the release in the runner's
        ``finally``, one crashed job would wedge the cap for good."""
        from media_preview_generator.web.job_gate import get_job_gate
        from media_preview_generator.web.jobs import JobStatus, get_job_manager
        from media_preview_generator.web.routes.job_runner import _start_job_async

        _set_slots(monkeypatch, 1)

        def boom(config, selected_gpus, **kwargs):
            raise RuntimeError("simulated run_processing failure")

        with _job_runs(app, boom):
            jm = get_job_manager()
            job = jm.create_job(library_name="Boom", config={})
            _start_job_async(job.id, None)
            wait_for(lambda: get_job_gate().snapshot()[0] == 0 and not _job_threads(), what="the crashed job to unwind")
            failed = jm.get_job(job.id)
            assert failed.status is JobStatus.FAILED
            assert "simulated run_processing failure" in failed.error

    def test_startup_requeue_flood_is_paced_by_gate(self, app, monkeypatch):
        """Simulate the _requeue_interrupted_on_startup path: 12 jobs started in rapid succession with 3 start-up
        slots. Exactly 3 should reach run_processing; the other 9 must sit queued. This is the exact regression that
        prompted the gate — without it, 30+ simultaneous enumerations would hammer Jellyfin's plugin endpoint."""
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.routes.job_runner import _start_job_async

        _set_slots(monkeypatch, 3)
        blocker = _BlockingRunProcessing()

        with _job_runs(app, blocker):
            jm = get_job_manager()
            ids = [jm.create_job(library_name=f"flood-{i}", config={}).id for i in range(12)]
            for jid in ids:
                _start_job_async(jid, None)

            def queued_jobs() -> list[str]:
                return [j for j in ids if j not in blocker.entered() and _queued(j)]

            wait_for(
                lambda: len(queued_jobs()) == 9 and len(blocker.entered()) == 3,
                what=lambda: f"3 jobs in and 9 queued; queued={len(queued_jobs())} entered={len(blocker.entered())}",
            )

            blocker.release_all()
            _wait_until_finished(ids)

    def test_start_up_slot_is_released_once_files_are_submitted(self, app, monkeypatch):
        """With ONE start-up slot, job 1 submits its files and keeps running; job 2 must still get to start up.

        Before the gate only bounded start-up, job 1 held the slot until it finished, so job 2 waited behind it.
        """
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.routes.job_runner import _start_job_async

        _set_slots(monkeypatch, 1)
        blocker = _BlockingRunProcessing(submits=True)

        with _job_runs(app, blocker):
            jm = get_job_manager()
            first = jm.create_job(library_name="Big scan", config={})
            _start_job_async(first.id, None)
            wait_for(lambda: first.id in blocker.entered(), timeout=5.0)

            second = jm.create_job(library_name="Webhook", config={})
            _start_job_async(second.id, None)
            wait_for(
                lambda: second.id in blocker.entered(),
                timeout=5.0,
                what=("Job 2 must start up while job 1 is still running its submitted files"),
            )
            assert jm.get_job(first.id).status.value == "running"

            blocker.release_all()
            _wait_until_finished([j.id for j in (first, second)])

    def test_start_up_slot_is_released_even_when_start_job_raises_at_dispatch(self, app, monkeypatch):
        """``_on_dispatch_start`` releases in a ``finally``: a failing ``start_job`` must not leak the slot."""
        from media_preview_generator.web.job_gate import get_job_gate
        from media_preview_generator.web.jobs import JobManager, get_job_manager
        from media_preview_generator.web.routes.job_runner import _start_job_async

        _set_slots(monkeypatch, 1)
        real_start_job = JobManager.start_job
        calls = []

        def start_job(self, job_id, *args, **kwargs):
            calls.append(job_id)
            if len(calls) == 2:  # the first call is the runner's own, on admission
                raise RuntimeError("simulated start_job failure")
            return real_start_job(self, job_id, *args, **kwargs)

        monkeypatch.setattr(JobManager, "start_job", start_job)
        slot_while_running = []
        release = threading.Event()

        def run_processing(config, selected_gpus, **kwargs):
            try:
                kwargs["on_dispatch_start"]()
            except RuntimeError:
                pass
            slot_while_running.append(get_job_gate().snapshot()[0])
            release.wait(timeout=10)
            return {"outcome": {"generated": 0}}

        with _job_runs(app, run_processing):
            job = get_job_manager().create_job(library_name="Raises", config={})
            _start_job_async(job.id, None)
            try:
                wait_for(lambda: bool(slot_while_running), what="run_processing to report the slot count")
                assert len(calls) >= 2
                assert slot_while_running == [0], "the slot leaked because start_job raised before the release"
            finally:
                release.set()
