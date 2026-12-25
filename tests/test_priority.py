"""
Tests for job queue priority feature.

Covers: Job model priority field, backward compatibility with old jobs.json,
and priority-aware dispatcher scheduling.
"""

import os
import threading
from unittest.mock import MagicMock

import pytest

from media_preview_generator.jobs.dispatcher import JobDispatcher, JobTracker
from media_preview_generator.jobs.worker import WorkerPool
from media_preview_generator.web.jobs import (
    PRIORITY_HIGH,
    PRIORITY_LOW,
    PRIORITY_NORMAL,
    Job,
    JobManager,
    parse_priority,
)
from tests.conftest import _pi


@pytest.fixture
def config_dir(tmp_path):
    return str(tmp_path / "config")


def _make_config():
    config = MagicMock()
    config.cpu_threads = 1
    config.gpu_threads = 0
    config.worker_pool_timeout = 5
    return config


# ---------------------------------------------------------------------------
# parse_priority
# ---------------------------------------------------------------------------


class TestParsePriority:
    def test_int_values(self):
        assert parse_priority(1) == PRIORITY_HIGH
        assert parse_priority(2) == PRIORITY_NORMAL
        assert parse_priority(3) == PRIORITY_LOW

    def test_string_labels(self):
        assert parse_priority("high") == PRIORITY_HIGH
        assert parse_priority("Normal") == PRIORITY_NORMAL
        assert parse_priority("LOW") == PRIORITY_LOW

    def test_invalid_defaults_to_normal(self):
        assert parse_priority(99) == PRIORITY_NORMAL
        assert parse_priority("bogus") == PRIORITY_NORMAL
        assert parse_priority(None) == PRIORITY_NORMAL


# ---------------------------------------------------------------------------
# Job dataclass
# ---------------------------------------------------------------------------


class TestJobPriority:
    def test_default_priority(self):
        job = Job(id="test-1")
        assert job.priority == PRIORITY_NORMAL

    def test_explicit_priority(self):
        job = Job(id="test-2", priority=PRIORITY_HIGH)
        assert job.priority == PRIORITY_HIGH

    def test_priority_in_to_dict(self):
        job = Job(id="test-3", priority=PRIORITY_LOW)
        d = job.to_dict()
        assert d["priority"] == PRIORITY_LOW

    def test_backward_compat_missing_priority(self):
        """Old jobs.json entries without priority should default to normal."""
        data = {
            "id": "old-job",
            "status": "completed",
            "created_at": "2025-01-01T00:00:00+00:00",
            "library_name": "Movies",
            "config": {},
        }
        job = Job(**data)
        assert job.priority == PRIORITY_NORMAL

    def test_priority_from_string_in_constructor(self):
        """Priority should accept string labels when loaded from JSON."""
        job = Job(id="str-pri", priority="high")
        assert job.priority == PRIORITY_HIGH


# ---------------------------------------------------------------------------
# JobManager.create_job with priority
# ---------------------------------------------------------------------------


class TestJobManagerPriority:
    def test_create_job_default_priority(self, config_dir):
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Movies")
        assert job.priority == PRIORITY_NORMAL

    def test_create_job_with_priority(self, config_dir):
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Movies", priority=PRIORITY_HIGH)
        assert job.priority == PRIORITY_HIGH

    def test_update_job_priority(self, config_dir):
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Movies", priority=PRIORITY_NORMAL)
        updated = jm.update_job_priority(job.id, PRIORITY_LOW)
        assert updated is not None
        assert updated.priority == PRIORITY_LOW

    def test_update_job_priority_not_found(self, config_dir):
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        result = jm.update_job_priority("nonexistent", PRIORITY_HIGH)
        assert result is None

    def test_priority_persists_across_reload(self, config_dir):
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="TV", priority=PRIORITY_HIGH)
        jm.complete_job(job.id)

        jm2 = JobManager(config_dir=config_dir)
        reloaded = jm2.get_job(job.id)
        assert reloaded is not None
        assert reloaded.priority == PRIORITY_HIGH


# ---------------------------------------------------------------------------
# JobTracker priority
# ---------------------------------------------------------------------------


class TestJobTrackerPriority:
    def test_default_priority(self):
        tracker = JobTracker(
            job_id="j1",
            items=[_pi("k1", "t1")],
            config=_make_config(),
            registry=MagicMock(),
        )
        assert tracker.priority == PRIORITY_NORMAL

    def test_explicit_priority(self):
        tracker = JobTracker(
            job_id="j2",
            items=[_pi("k1", "t1")],
            config=_make_config(),
            registry=MagicMock(),
            priority=PRIORITY_HIGH,
        )
        assert tracker.priority == PRIORITY_HIGH

    def test_submission_order_increases(self):
        t1 = JobTracker(
            job_id="j1",
            items=[_pi("k1", "t1")],
            config=_make_config(),
            registry=MagicMock(),
        )
        t2 = JobTracker(
            job_id="j2",
            items=[_pi("k1", "t1")],
            config=_make_config(),
            registry=MagicMock(),
        )
        assert t2.submission_order > t1.submission_order


# ---------------------------------------------------------------------------
# Dispatcher priority-aware scheduling
# ---------------------------------------------------------------------------


class TestDispatcherPriority:
    def _make_dispatcher(self):
        pool = MagicMock(spec=WorkerPool)
        dispatcher = JobDispatcher(pool)
        # Prevent background dispatch thread from consuming items
        dispatcher._ensure_dispatch_running = lambda: None
        return dispatcher

    def _add_tracker(self, dispatcher, job_id, items, priority):
        """Register a tracker directly (no submit_items → no background
        checking threads), so the priority picker can be exercised
        synchronously and deterministically.
        """
        tracker = JobTracker(
            job_id=job_id,
            items=items,
            config=_make_config(),
            registry=MagicMock(),
            priority=priority,
        )
        with dispatcher._trackers_lock:
            dispatcher._trackers[job_id] = tracker
        return tracker

    def test_high_priority_dispatched_first(self):
        """Items from a high-priority job should be checked before normal.

        The priority-aware entry picker is ``_get_next_check_item`` now
        (items enter the checking queue first); it shares the same
        (priority, submission_order) sort the processing picker uses.
        """
        dispatcher = self._make_dispatcher()
        self._add_tracker(dispatcher, "low-job", [_pi("k1", "Low Item")], PRIORITY_LOW)
        self._add_tracker(dispatcher, "high-job", [_pi("k2", "High Item")], PRIORITY_HIGH)

        picked = dispatcher._get_next_check_item()
        assert picked is not None
        assert picked[0].job_id == "high-job"

        picked2 = dispatcher._get_next_check_item()
        assert picked2 is not None
        assert picked2[0].job_id == "low-job"

    def test_same_priority_fifo(self):
        """Within the same priority, earlier submissions should come first."""
        dispatcher = self._make_dispatcher()
        self._add_tracker(dispatcher, "first", [_pi("k1", "First")], PRIORITY_NORMAL)
        self._add_tracker(dispatcher, "second", [_pi("k2", "Second")], PRIORITY_NORMAL)

        picked = dispatcher._get_next_check_item()
        assert picked is not None
        assert picked[0].job_id == "first"

    def test_update_job_priority_reorders(self):
        """Changing a job's priority should affect subsequent dispatch order."""
        dispatcher = self._make_dispatcher()
        self._add_tracker(dispatcher, "job-a", [_pi("k1", "A1"), _pi("k2", "A2")], PRIORITY_NORMAL)
        self._add_tracker(dispatcher, "job-b", [_pi("k3", "B1")], PRIORITY_NORMAL)

        dispatcher.update_job_priority("job-b", PRIORITY_HIGH)

        picked = dispatcher._get_next_check_item()
        assert picked is not None
        assert picked[0].job_id == "job-b"

    def test_empty_queue_returns_none(self):
        dispatcher = self._make_dispatcher()
        assert dispatcher._get_next_check_item() is None

    def test_check_pick_rotates_between_same_priority_jobs(self):
        """A later one-file job is checked 2nd, not after every file of an earlier big job."""
        dispatcher = self._make_dispatcher()
        big = self._add_tracker(dispatcher, "big-scan", [_pi(f"k{i}", f"Item {i}") for i in range(5)], PRIORITY_NORMAL)
        self._add_tracker(dispatcher, "webhook", [_pi("w1", "Webhook item")], PRIORITY_NORMAL)

        order = []
        while (picked := dispatcher._get_next_check_item()) is not None:
            order.append(picked[0].job_id)

        assert order == ["big-scan", "webhook", "big-scan", "big-scan", "big-scan", "big-scan"]
        assert big.last_picked > 0

    def test_check_pick_still_lets_higher_priority_win_outright(self):
        dispatcher = self._make_dispatcher()
        self._add_tracker(dispatcher, "big-scan", [_pi(f"k{i}", f"Item {i}") for i in range(3)], PRIORITY_NORMAL)
        self._add_tracker(dispatcher, "urgent", [_pi(f"u{i}", f"Urgent {i}") for i in range(2)], PRIORITY_HIGH)

        order = []
        while (picked := dispatcher._get_next_check_item()) is not None:
            order.append(picked[0].job_id)

        assert order == ["urgent", "urgent", "big-scan", "big-scan", "big-scan"]

    def _assign_with_one_worker(self, dispatcher, picks):
        """Run ``_assign_tasks`` against a pool that has one free worker for ``picks`` assignments."""
        worker = MagicMock()
        remaining = [picks]

        def find_available_worker(claim, kind):
            if remaining[0] == 0:
                return None
            remaining[0] -= 1
            return worker

        dispatcher.worker_pool._workers_lock = threading.RLock()
        dispatcher.worker_pool._find_available_worker.side_effect = find_available_worker
        dispatcher._assign_tasks()
        return [call.kwargs["job_id"] for call in worker.assign_task.call_args_list]

    def test_worker_pick_rotates_between_same_priority_jobs(self):
        """With one worker, a later one-file job gets the 2nd file handed out, not the 6th."""
        dispatcher = self._make_dispatcher()
        big = self._add_tracker(dispatcher, "big-scan", [], PRIORITY_NORMAL)
        big.item_queue.extend(MagicMock() for _ in range(5))
        webhook = self._add_tracker(dispatcher, "webhook", [], PRIORITY_NORMAL)
        webhook.item_queue.append(MagicMock())

        assert self._assign_with_one_worker(dispatcher, picks=3) == ["big-scan", "webhook", "big-scan"]

    def test_worker_pick_still_lets_higher_priority_win_outright(self):
        dispatcher = self._make_dispatcher()
        big = self._add_tracker(dispatcher, "big-scan", [], PRIORITY_NORMAL)
        big.item_queue.extend(MagicMock() for _ in range(3))
        urgent = self._add_tracker(dispatcher, "urgent", [], PRIORITY_HIGH)
        urgent.item_queue.extend([MagicMock(), MagicMock()])

        assert self._assign_with_one_worker(dispatcher, picks=3) == ["urgent", "urgent", "big-scan"]

    def test_progress_says_waiting_for_a_free_worker_until_the_first_file_is_picked(self):
        dispatcher = self._make_dispatcher()
        tracker = self._add_tracker(dispatcher, "job", [_pi("k1", "Item")], PRIORITY_NORMAL)

        assert tracker.progress_message() == "Waiting for a free worker"
        dispatcher._get_next_check_item()
        assert tracker.progress_message() == "Checking existing previews… 0/1"


class TestIncomingJobPriority:
    """The Settings → Jobs knob that decides webhook / Recently Added priority."""

    @pytest.fixture
    def settings(self, tmp_path):
        import media_preview_generator.web.settings_manager as sm

        sm.reset_settings_manager()
        manager = sm.get_settings_manager(str(tmp_path))
        yield manager
        sm.reset_settings_manager()

    def test_defaults_to_high_when_unset(self, settings):
        from media_preview_generator.web.jobs import incoming_job_priority

        assert incoming_job_priority() == PRIORITY_HIGH

    @pytest.mark.parametrize(
        ("stored", "expected"),
        [
            (1, PRIORITY_HIGH),
            (2, PRIORITY_NORMAL),
            (3, PRIORITY_LOW),
            ("high", PRIORITY_HIGH),
            ("low", PRIORITY_LOW),
            # A hand-edited settings.json with junk in it falls back to
            # Normal rather than raising mid-webhook.
            ("bogus", PRIORITY_NORMAL),
        ],
    )
    def test_reads_the_configured_value(self, settings, stored, expected):
        from media_preview_generator.web.jobs import incoming_job_priority

        settings.set("incoming_job_priority", stored)
        assert incoming_job_priority() == expected
