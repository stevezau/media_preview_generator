"""The start-up gate's wait callbacks, its order of admission, and the queued-job status line."""

import threading
import time

import pytest

from media_preview_generator.web.jobs import PRIORITY_HIGH, PRIORITY_LOW, PRIORITY_NORMAL


def _gate(make_gate, poll_s):
    gate = make_gate(1)
    gate._POLL_SECONDS = poll_s
    return gate


def _wait_until(condition, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not condition():
        assert time.monotonic() < deadline, "timed out waiting for the gate"
        time.sleep(0.005)


@pytest.fixture
def stop():
    """Every waiter's ``cancel_check`` answers True once this is set."""
    return threading.Event()


@pytest.fixture
def start(stop):
    """Start a thread that waits at the gate. However the test ends, the waiters are cancelled and joined."""
    threads: list[threading.Thread] = []

    def begin(target, *args) -> threading.Thread:
        thread = threading.Thread(target=target, args=args, daemon=True)
        thread.start()
        threads.append(thread)
        return thread

    yield begin
    stop.set()
    for thread in threads:
        thread.join(timeout=5)


class TestJobGateOnWait:
    """``on_wait`` writes the job's queued state (a database upsert and a SocketIO emit), so it runs with the gate
    lock released: every other acquire and release would otherwise queue behind that I/O."""

    @staticmethod
    def _another_thread_can_take(lock) -> bool:
        took: list[bool] = []

        def probe():
            got = lock.acquire(blocking=False)
            took.append(got)
            if got:
                lock.release()

        # The gate's Condition wraps an RLock, which the waiting thread itself could always re-enter: only another
        # thread shows whether the lock is really free.
        prober = threading.Thread(target=probe)
        prober.start()
        prober.join(timeout=5)
        return took == [True]

    def test_on_wait_runs_with_the_gate_lock_released(self, make_gate):
        gate = _gate(make_gate, poll_s=0.05)
        assert gate.acquire(PRIORITY_NORMAL, cancel_check=lambda: False) is True
        free_during_on_wait: list[bool] = []

        def on_wait(active):
            free_during_on_wait.append(self._another_thread_can_take(gate._cond))

        admitted = gate.acquire(PRIORITY_NORMAL, cancel_check=lambda: bool(free_during_on_wait), on_wait=on_wait)

        assert admitted is False
        assert free_during_on_wait == [True]
        assert gate.snapshot() == (1, 0, 1), "the cancelled waiter left the heap and took no slot"

    def test_a_slot_freed_while_on_wait_runs_is_taken_without_waiting_out_the_poll(self, make_gate):
        gate = _gate(make_gate, poll_s=5.0)
        assert gate.acquire(PRIORITY_NORMAL, cancel_check=lambda: False) is True
        calls: list[int] = []

        def on_wait(active):
            calls.append(active)
            gate.release()  # the running job ends while the queued state is being written

        started = time.monotonic()
        admitted = gate.acquire(PRIORITY_NORMAL, cancel_check=lambda: False, on_wait=on_wait)

        assert admitted is True
        assert time.monotonic() - started < 2.0, "the freed slot's notify came before the wait; look again first"
        assert calls == [1]
        assert gate.snapshot() == (1, 0, 1)

    def test_waiters_are_admitted_in_priority_then_submission_order(self, make_gate, start, stop):
        gate = _gate(make_gate, poll_s=0.05)
        assert gate.acquire(PRIORITY_NORMAL, cancel_check=lambda: False) is True
        admitted: list[str] = []
        lock = threading.Lock()

        def on_wait(active):
            time.sleep(0.01)  # widen the window in which the gate lock is down

        def wait_for_slot(name, priority):
            if gate.acquire(priority, cancel_check=stop.is_set, on_wait=on_wait):
                with lock:
                    admitted.append(name)

        threads = []
        for name, priority in [("low", PRIORITY_LOW), ("normal-1", PRIORITY_NORMAL), ("high", PRIORITY_HIGH)]:
            threads.append(start(wait_for_slot, name, priority))
            _wait_until(lambda n=len(threads): gate.snapshot()[1] == n)
        threads.append(start(wait_for_slot, "normal-2", PRIORITY_NORMAL))
        _wait_until(lambda: gate.snapshot()[1] == 4)

        # Each release settles the slot of the job admitted before it: the first holder, then each waiter in turn.
        for count in range(1, 5):
            gate.release()
            _wait_until(lambda n=count: len(admitted) == n)
        for thread in threads:
            thread.join(timeout=5)

        assert admitted == ["high", "normal-1", "normal-2", "low"]

    def test_a_cancelled_waiter_leaves_and_the_next_one_takes_the_slot(self, make_gate, start, stop):
        gate = _gate(make_gate, poll_s=0.05)
        assert gate.acquire(PRIORITY_NORMAL, cancel_check=lambda: False) is True
        cancel_first = threading.Event()
        results: dict[str, bool] = {}

        def wait_for_slot(name, cancel_check):
            results[name] = gate.acquire(PRIORITY_NORMAL, cancel_check=cancel_check, on_wait=lambda *_: None)

        first = start(wait_for_slot, "first", lambda: cancel_first.is_set() or stop.is_set())
        _wait_until(lambda: gate.snapshot()[1] == 1)
        second = start(wait_for_slot, "second", stop.is_set)
        _wait_until(lambda: gate.snapshot()[1] == 2)

        cancel_first.set()
        first.join(timeout=5)
        gate.release()
        second.join(timeout=5)

        assert results == {"first": False, "second": True}
        assert gate.snapshot() == (1, 0, 1)


class TestFormatWaitMessage:
    """The queued-job status line says how many start-up places are taken."""

    def test_message_names_the_start_up_slots(self):
        from media_preview_generator.web.job_gate import format_wait_message

        assert format_wait_message(3) == "Queued: waiting to start (3 of 3 jobs starting up)"
