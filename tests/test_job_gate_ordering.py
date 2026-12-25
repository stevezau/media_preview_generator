"""Named admission requests preserve queue order without reserving capacity."""

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

from media_preview_generator.job_kinds import PRIORITY_LOW, PRIORITY_NORMAL
from media_preview_generator.jobs import admission
from media_preview_generator.web.job_models import JobStatus
from tests.helpers.job_gate_waiter import Waiter


def register(gate, name, *, created="2026-01-01", priority=3, ready=True, kind="loudness"):
    state = {"priority": priority, "ready": ready}
    gate.register_request(
        name, created_at=created, priority=priority, kind=kind, policy=lambda _done: (state["priority"], state["ready"])
    )
    return state


def test_registered_older_request_precedes_thread_that_reaches_gate_first(make_gate):
    gate = make_gate(1)
    register(gate, "old", created="2026-01-01")
    register(gate, "new", created="2026-01-02")
    new = Waiter(gate, "loudness", PRIORITY_LOW, request_id="new")
    try:
        new.waiting()
        assert gate.snapshot()[0] == 0
        assert gate.acquire(3, lambda: False, request_id="old", kind="loudness")
        gate.release()
        new.ready()
        gate.release()
        assert gate.snapshot() == (0, 0, 1)
    finally:
        new.stop()


@pytest.mark.parametrize(
    ("old_kind", "old_ready"),
    [
        pytest.param("loudness", True, id="no-open-workers-for-its-kind"),
        pytest.param("previews", False, id="not-ready"),
    ],
)
def test_deferred_or_incompatible_old_request_does_not_block_a_newer_one(make_gate, old_kind, old_ready):
    gate = make_gate(5, lambda kind: 0 if kind == "loudness" else 1)
    register(gate, "old", kind=old_kind, ready=old_ready)
    register(gate, "new", created="2026-01-02", kind="previews")
    new = Waiter(gate, "previews", request_id="new")
    try:
        new.ready()
        gate.release()
        assert gate.snapshot()[0] == 0
    finally:
        new.stop()


def test_duplicate_cleanup_cannot_remove_winning_runner(make_gate):
    gate = make_gate(1)
    register(gate, "old")
    owner = gate.claim_request("old")
    assert gate.claim_request("old") is None
    gate.finish_request("old", None)
    assert gate.has_request("old")
    gate.finish_request("old", owner)
    assert not gate.has_request("old")
    assert gate.snapshot() == (0, 0, 1)


def test_already_cancelled_request_never_takes_available_slot(make_gate):
    gate = make_gate(1)
    register(gate, "cancelled")
    assert not gate.acquire(3, lambda: True, request_id="cancelled", kind="loudness")
    assert gate.snapshot() == (0, 0, 1)


def test_actual_backoff_wait_remains_ineligible_until_runner_finishes_preflight(make_gate):
    gate = make_gate(1)
    register(gate, "old")
    gate.defer_preflight("old")
    register(gate, "new", created="2026-01-02")
    assert gate.acquire(3, lambda: False, request_id="new", kind="loudness")
    gate.release()
    gate.complete_preflight("old")
    assert gate.acquire(3, lambda: False, request_id="old", kind="loudness")
    gate.release()


_LATER = "2999-01-01T00:00:00+00:00"


def _ready(config: dict, *, kind: str = "loudness", retry_eta: str = "") -> bool:
    job = SimpleNamespace(
        status=JobStatus.PENDING,
        priority=2,
        config=config,
        kind=kind,
        paused=False,
        progress=SimpleNamespace(retry_eta=retry_eta),
    )
    manager = MagicMock()
    manager.get_job.return_value = job
    manager.is_pause_requested.return_value = False
    manager.is_cancellation_requested.return_value = False
    with patch("media_preview_generator.web.settings_manager.get_settings_manager") as settings:
        settings.return_value.processing_paused = False
        _priority, ready = admission._policy(manager, "job", False)
    return ready


@pytest.mark.parametrize("forced", [False, True], ids=["waits", "fire-now"])
@pytest.mark.parametrize(
    ("kind", "config"),
    [
        ("loudness", {"retry_not_before": _LATER}),
        ("previews", {"is_retry": True, "scheduled_at": _LATER}),
        ("previews", {"webhook_fire_at": _LATER}),
    ],
    ids=["retry-not-before", "preview-retry-schedule", "webhook-delay"],
)
def test_a_deadline_still_ahead_holds_a_job_unless_it_was_told_to_fire_now(kind, config, forced):
    assert _ready({**config, "force_fire_now": forced}, kind=kind) is forced


def test_the_countdown_shown_on_the_page_alone_holds_nothing():
    """A pause moves the shown countdown; after a restart the runner goes by the job's own deadline."""
    assert _ready({"retry_not_before": "2000-01-01T00:00:00+00:00"}, retry_eta=_LATER) is True


def test_refresh_coalesces_waiters_and_reads_capacity_once_per_kind(monkeypatch, make_gate):
    capacity = Mock(return_value=1)
    gate = make_gate(5, capacity)
    monkeypatch.setattr("media_preview_generator.web.job_gate._monotonic", lambda: 10.0)
    for index in range(50):
        register(gate, str(index), kind="loudness")
    for _ in range(50):
        gate._refresh_requests()
    capacity.assert_called_once_with("loudness")


def test_priority_update_during_policy_snapshot_cannot_be_overwritten(make_gate):
    gate = make_gate(2)
    entered, proceed = threading.Event(), threading.Event()

    def policy(_done):
        entered.set()
        assert proceed.wait(2)
        return 3, True

    gate.register_request("old", created_at="2026-01-01", priority=3, kind="loudness", policy=policy)
    refresh = threading.Thread(target=gate._refresh_requests)
    refresh.start()
    assert entered.wait(2)
    gate.reprioritize("old", 1)
    proceed.set()
    refresh.join(2)
    request = gate._requests["old"]
    assert request.priority == 1
    assert not request.ready


def test_policy_and_capacity_callbacks_run_outside_gate_condition(make_gate):
    gate = make_gate(1)

    def policy(_done):
        acquired = threading.Event()

        def inspect():
            gate.snapshot()
            acquired.set()

        other = threading.Thread(target=inspect)
        other.start()
        assert acquired.wait(2), "Policy callback held the gate condition"
        other.join(2)
        return 3, True

    gate.register_request("old", created_at="2026-01-01", priority=3, kind="loudness", policy=policy)
    assert gate.acquire(3, lambda: False, request_id="old", kind="loudness")
    gate.release()


def test_terminal_unclaimed_reservation_is_pruned_before_next_admission(make_gate):
    gate = make_gate(1)
    gate.register_request(
        "cancelled-paused", created_at="2026-01-01", priority=3, kind="loudness", policy=lambda _done: None
    )
    register(gate, "new", created="2026-01-02")
    assert gate.acquire(3, lambda: False, request_id="new", kind="loudness")
    assert not gate.has_request("cancelled-paused")
    assert gate.snapshot()[1] == 0
    gate.release()


def test_terminal_snapshot_does_not_remove_owned_runner_request(make_gate):
    gate = make_gate(1)
    gate.register_request("owned", created_at="2026-01-01", priority=3, kind="loudness", policy=lambda _done: None)
    owner = gate.claim_request("owned")
    gate._refresh_requests()
    assert gate.has_request("owned")
    gate.finish_request("owned", owner)
    assert not gate.has_request("owned")


def test_promoted_request_keeps_its_turn_before_the_next_policy_refresh(make_gate):
    """A slot freed right after a priority change goes to the promoted job, not a higher-priority rival (CI flake on
    #376: a refresh already in flight skipped the changed request, leaving it not-ready when the slot opened)."""
    gate = make_gate(1, lambda kind: 1)
    assert gate.acquire(1, lambda: False, kind="previews")
    state = register(gate, "promoted", priority=PRIORITY_LOW)
    promoted = Waiter(gate, "loudness", PRIORITY_LOW, request_id="promoted")
    rival = Waiter(gate, "previews", PRIORITY_NORMAL)
    try:
        promoted.waiting()
        rival.waiting()
        state["priority"] = 1
        gate.reprioritize("promoted", 1)
        gate.release()
        promoted.ready()
        rival.waiting()
        gate.release()
    finally:
        promoted.stop()
        rival.stop()


def test_a_job_that_becomes_ready_during_a_refresh_is_not_passed_over(make_gate):
    """The refresh skips a job that changed while it ran, so that job still counts as not ready. A lower-priority
    waiter must read the queue again before it takes the free slot (CI flake on #619)."""
    gate = make_gate(1, lambda kind: 1)
    changed = threading.Event()

    def policy(_done):
        if not changed.is_set():
            changed.set()
            gate.complete_preflight("high")  # what the job's own thread does, mid-refresh
        return 1, True

    gate.register_request("high", created_at="2026-01-01", priority=1, kind="loudness", policy=policy)
    waiting, stop, admitted = threading.Event(), threading.Event(), threading.Event()

    def low_priority_job():
        if gate.acquire(2, stop.is_set, on_wait=lambda *_: waiting.set(), kind="previews"):
            admitted.set()

    thread = threading.Thread(target=low_priority_job)
    thread.start()
    try:
        assert waiting.wait(2), "the lower-priority job took the slot"
        assert gate.acquire(1, lambda: False, request_id="high", kind="loudness")
        assert not admitted.is_set()
    finally:
        stop.set()
        gate.release()
        thread.join(3)


def test_a_policy_that_raises_keeps_the_job_waiting_and_warns_once_per_failure_spell(make_gate, loguru_caplog):
    gate = make_gate(1)
    broken = {"raise": True}

    def policy(_done):
        if broken["raise"]:
            raise AttributeError("no such field")
        return 3, False

    gate.register_request("stuck", created_at="2026-01-01", priority=3, kind="loudness", policy=policy)

    def warnings():
        return [line for line in loguru_caplog.text.splitlines() if "can start" in line]

    def refresh():
        gate._refresh_at = 0.0  # past the 0.1 s during which waiters share one reading
        gate._refresh_requests()

    for _ in range(3):
        refresh()
    assert len(warnings()) == 1
    assert "stuck" in warnings()[0]
    assert "AttributeError: no such field" in warnings()[0]
    assert gate.has_request("stuck")
    assert gate.snapshot()[0] == 0

    broken["raise"] = False
    refresh()
    broken["raise"] = True
    refresh()
    assert len(warnings()) == 2
