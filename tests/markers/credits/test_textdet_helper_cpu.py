"""CPU text detection helpers: how many run, and shutting the pool down."""

# ruff: noqa: F811 - imported fixtures

from __future__ import annotations

import io
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from media_preview_generator.markers.credits import textdet_helper as th
from media_preview_generator.subprocesses import bounded_process
from tests.helpers.waiting import wait_for
from tests.markers.credits.textdet_pool_helpers import (  # noqa: F401 - fixtures
    ANSWER,
    PLANES,
    Concurrent,
    envs,
    release,
    run_concurrently,
)
from tests.markers.fakes import warnings_in


class InFlight:
    """Counts helper requests in flight at once (every helper's ``request``), and signals once ``wanted`` are."""

    def __init__(self, monkeypatch, wanted: int = 0):
        self.now = self.peak = 0
        self.wanted = wanted
        self.reached = threading.Event()
        self._lock = threading.Lock()
        real = th._Helper.request

        def request(helper, planes, **kwargs):
            with self._lock:
                self.now += 1
                self.peak = max(self.peak, self.now)
                if self.wanted and self.now >= self.wanted:
                    self.reached.set()
            try:
                return real(helper, planes, **kwargs)
            finally:
                with self._lock:
                    self.now -= 1

        monkeypatch.setattr(th._Helper, "request", request)


def cpu_request(env):
    return lambda: env.pool.detect_boxes(PLANES, gpu=None, gpu_device_path=None)


def alive(procs) -> list[bool]:
    return sorted(proc.poll() is None for proc in procs)


def wait_until_alive_count(procs, count: int, timeout_s: float = 10.0) -> None:
    wait_for(
        lambda: sum(proc.poll() is None for proc in procs) <= count,
        timeout=timeout_s,
        what=f"{count} helpers to be left running",
    )


class TestCpuHelpers:
    """CPU text detection scales with the CPU workers: a helper per request in flight, up to the saved count."""

    @pytest.mark.parametrize("workers", [1, 4, 8])
    def test_cpu_workers_get_up_to_their_count_of_helpers(self, envs, monkeypatch, release, workers):
        env = envs(modes={"cpu": "held"}, cpu_workers=workers)
        flight = InFlight(monkeypatch, wanted=workers)
        running = Concurrent(cpu_request(env), threads=2 * workers, each=2)
        assert flight.reached.wait(20)  # every CPU worker's request at once, each on its own helper
        time.sleep(0.3)
        assert flight.now == workers  # the rest wait for one of them
        release()
        results, errors = running.join()
        assert errors == [] and results == [ANSWER] * (4 * workers)
        started = env.cpu_starts()
        assert len(started) == workers  # as many as asked for, and no more
        assert len({spec.key for spec in started}) == workers
        assert all(spec.pci_bus_id is None and spec.selftest is False for spec in started)
        assert flight.peak == workers
        assert all("DRI_PRIME" not in kwargs["env"] for kwargs in env.started)

    def test_no_cpu_helper_starts_before_a_request(self, envs):
        env = envs(cpu_workers=8)
        assert env.specs == []
        assert env.pool.detect_boxes(PLANES, gpu=None, gpu_device_path=None) == ANSWER
        assert env.backends() == [("cpu", "cpu", False)]  # one request, one helper, even with 8 allowed

    def test_one_helper_serves_a_cpu_worker_request_after_request(self, envs):
        env = envs(cpu_workers=4)
        for _ in range(5):
            assert env.pool.detect_boxes(PLANES, gpu=None, gpu_device_path=None) == ANSWER
        assert env.backends() == [("cpu", "cpu", False)]

    @pytest.mark.parametrize("cpu_workers", [0, 1])
    def test_gpu_workers_on_the_cpu_get_helpers_of_their_own(self, envs, monkeypatch, release, cpu_workers):
        # A GPU worker whose GPU can't run text detection does it on the CPU itself, as a preview's CPU rerun does on
        # the same worker: it neither waits for a CPU worker's helper nor counts against the CPU worker count.
        env = envs(modes={"cpu": "held"}, cpu_workers=cpu_workers)
        flight = InFlight(monkeypatch, wanted=3 + cpu_workers)
        calls = [lambda: env.pool.detect_boxes(PLANES, gpu="ARM", gpu_device_path="/dev/dri/renderD128")] * 3
        calls += [cpu_request(env)] * cpu_workers
        running = Concurrent(calls)
        assert flight.reached.wait(20)  # all of them at once, none waiting on another's helper
        release()
        results, errors = running.join()
        assert errors == [] and results == [ANSWER] * len(calls)
        assert len(env.cpu_starts()) == len(calls)
        assert (env.pool._cpu_worker_holds, env.pool._gpu_worker_holds) == (0, 0)

    def test_a_gpu_workers_cpu_rerun_gets_a_helper_of_its_own(self, envs, monkeypatch, release):
        # A GPU decode that fails is read again on the same worker with no GPU (as previews do): the caller says it is
        # still a GPU worker, so the rerun neither waits for nor counts against the CPU workers (none, here).
        env = envs(modes={"cpu": "held"}, cpu_workers=0)
        flight = InFlight(monkeypatch, wanted=2)
        rerun = lambda: env.pool.detect_boxes(PLANES, gpu=None, gpu_device_path=None, gpu_worker=True)  # noqa: E731
        running = Concurrent([cpu_request(env), rerun])
        assert flight.reached.wait(20)
        release()
        results, errors = running.join()
        assert errors == [] and results == [ANSWER] * 2
        assert len(env.cpu_starts()) == 2
        assert all(spec.backend == "cpu" and spec.pci_bus_id is None for spec in env.specs)

    def test_a_cpu_workers_wait_for_a_helper_ends_when_its_job_is_cancelled(self, envs, monkeypatch, release):
        # The saved count was lowered while CPU workers were mid-file: a request waits for a helper to come back, and a
        # cancel of its job ends that wait (previews' running CPU workers are never kept waiting either).
        env = envs(modes={"cpu": "held"}, cpu_workers=1)
        flight = InFlight(monkeypatch, wanted=1)
        holder = Concurrent(cpu_request(env), threads=1)
        assert flight.reached.wait(20)
        cancelled = threading.Event()
        raised: list[BaseException] = []

        def waiter():
            try:
                env.pool.detect_boxes(PLANES, gpu=None, gpu_device_path=None, cancel_check=cancelled.is_set)
            except (th.TextDetUnavailableError, th.TextDetCancelledError) as exc:
                raised.append(exc)

        thread = threading.Thread(target=waiter, daemon=True)
        thread.start()
        thread.join(0.3)
        assert thread.is_alive()  # waiting: the one helper CPU workers may hold is busy
        cancelled.set()
        thread.join(5)
        assert not thread.is_alive()
        # A cancel, never "text detection failed": a caller that keeps an earlier answer on a failure must not here.
        assert [type(exc) for exc in raised] == [th.TextDetCancelledError] and str(raised[0]) == "cancelled"
        assert not isinstance(raised[0], th.TextDetUnavailableError)
        release()
        results, errors = holder.join()
        assert errors == [] and results == [ANSWER]
        assert len(env.cpu_starts()) == 1
        assert (env.pool._cpu_worker_holds, env.pool._gpu_worker_holds) == (0, 0)

    def test_a_gpu_workers_cpu_rerun_through_the_detector_gets_a_helper_with_no_cpu_workers(
        self, envs, monkeypatch, release, tmp_path
    ):
        # The path below the worker (which passes gpu_worker on its CPU rerun, test_job_runner_real): the credits
        # detector with no GPU asks the real pool as a GPU worker, so with the saved CPU worker count at 0 it gets a
        # helper of its own while a CPU worker's request holds the only one CPU workers may, and neither waits.
        from media_preview_generator.markers.credits import detector, detector_reads
        from media_preview_generator.markers.pipeline_context import DetectorAnswer
        from media_preview_generator.markers.store import MarkerStore
        from media_preview_generator.markers.store_rows import FileRecord

        env = envs(modes={"cpu": "held"}, cpu_workers=0)
        monkeypatch.setattr(detector, "get_textdet_pool", lambda: env.pool)
        boxes: list = []

        def find(path, **kwargs):
            boxes.append(kwargs["detect_boxes"](PLANES))
            return detector_reads.CreditsTextResult(None, None, (), (), ())

        monkeypatch.setattr(detector, "find_credits", find)
        store = MarkerStore(str(tmp_path / "markers.db"))
        rec = FileRecord(7, "/media/movies/Movie (2020)/Movie (2020).mkv", 100, 1, 6_000_000, None, True)
        ctx = SimpleNamespace(config=SimpleNamespace(ffmpeg_path="ffmpeg"), force=False, store=store,
                              now=lambda: None, run_memo=lambda path: {},
                              settings=SimpleNamespace(credits_tv_s=None, credits_movie_s=None))  # fmt: skip
        flight = InFlight(monkeypatch, wanted=2)
        rerun = lambda: detector.detect_credits_text(rec, ctx=ctx, gpu=None, gpu_device_path=None, gpu_worker=True)  # noqa: E731
        try:
            running = Concurrent([cpu_request(env), rerun])
            assert flight.reached.wait(20)  # both in flight at once: neither waited for the other's helper
            release()
            results, errors = running.join()
        finally:
            store.close()
        assert errors == []
        assert sorted(map(type, results), key=lambda t: t.__name__) == [DetectorAnswer, list]
        assert boxes == [ANSWER]
        assert len(env.cpu_starts()) == 2
        assert (env.pool._cpu_worker_holds, env.pool._gpu_worker_holds) == (0, 0)

    def test_a_gpu_workers_request_never_spends_a_cpu_workers_retirement(self, envs, monkeypatch, release):
        # The count drops while two CPU workers' and one GPU worker's requests hold helpers. Whichever returns first,
        # the CPU workers end at the new count and the GPU worker's helper is never the one stopped.
        env = envs(modes={"cpu": "held"}, cpu_workers=2)
        flight = InFlight(monkeypatch, wanted=3)
        gpu_request = lambda: env.pool.detect_boxes(PLANES, gpu="ARM", gpu_device_path="/dev/dri/renderD128")  # noqa: E731
        running = Concurrent([cpu_request(env), cpu_request(env), gpu_request])
        assert flight.reached.wait(20)
        env.cpu_workers = 1
        env.pool.reconcile_cpu_helpers()
        release()
        results, errors = running.join()
        assert errors == [] and results == [ANSWER] * 3
        wait_until_alive_count(env.cpu_procs(), 2)
        assert alive(env.cpu_procs()) == [False, True, True]  # one CPU worker's helper stopped on its return

        flight = InFlight(monkeypatch)
        results, errors = run_concurrently(cpu_request(env), threads=3)
        assert errors == [] and results == [ANSWER] * 3
        assert flight.peak == 1  # CPU workers are held to the new count, idle helpers or not

    def test_a_count_read_before_a_newer_one_was_applied_is_ignored(self, envs):
        # Saved 3 → 1 → 3 in quick succession: a request that read the 1 but applies it after the second save's
        # resize would stop two helpers the saved count wants.
        env = envs(modes={"cpu": "slow"}, cpu_workers=3)
        run_concurrently(cpu_request(env), threads=3)
        reading = threading.Event()
        go_on = threading.Event()
        stale: dict[str, threading.Thread | None] = {"thread": None}

        def limit():
            value = env.cpu_workers
            if threading.current_thread() is stale["thread"]:
                reading.set()
                go_on.wait(20)
            return value

        env.pool._cpu_limit = limit
        env.cpu_workers = 1
        slow = threading.Thread(target=cpu_request(env))
        stale["thread"] = slow
        slow.start()
        assert reading.wait(20)
        env.cpu_workers = 3
        env.pool.reconcile_cpu_helpers()
        go_on.set()
        slow.join(30)
        assert not slow.is_alive()
        assert alive(env.cpu_procs()) == [True, True, True]
        assert len(env.cpu_starts()) == 3

    def test_a_request_whose_stopping_of_old_helpers_fails_leaves_no_helper_taken(self, envs, monkeypatch):
        env = envs(modes={"cpu": "slow"}, cpu_workers=3)
        run_concurrently(cpu_request(env), threads=3)
        real_stop = th.TextDetectorPool._stop_helpers
        failures = [RuntimeError("kill failed")]

        def stop(helpers):
            if helpers and failures:
                raise failures.pop()
            real_stop(helpers)

        monkeypatch.setattr(env.pool, "_stop_helpers", stop)
        env.cpu_workers = 1
        with pytest.raises(RuntimeError, match="kill failed"):
            env.pool.detect_boxes(PLANES, gpu=None, gpu_device_path=None)
        # No helper was taken for the failed request, so the one CPU worker still gets one without waiting.
        answered = Concurrent(cpu_request(env), threads=1)
        results, errors = answered.join()
        assert errors == [] and results == [ANSWER]
        assert env.pool._cpu_worker_holds == 0

    def test_a_lower_count_stops_the_idle_helpers_beyond_it_at_once(self, envs, monkeypatch):
        env = envs(modes={"cpu": "slow"}, cpu_workers=3)
        run_concurrently(cpu_request(env), threads=3)
        assert alive(env.cpu_procs()) == [True, True, True]

        env.cpu_workers = 1
        env.pool.reconcile_cpu_helpers()
        assert alive(env.cpu_procs()) == [False, False, True]  # stopped now, not left to their idle timer

        flight = InFlight(monkeypatch)
        results, errors = run_concurrently(cpu_request(env), threads=3)
        assert errors == [] and results == [ANSWER] * 3
        assert len(env.cpu_starts()) == 3 and flight.peak == 1  # the one left serves them in turn

    def test_a_lower_count_saved_another_way_takes_effect_on_the_next_request(self, envs):
        # The workers API saves the count without the settings page's hooks; the next request reads it anyway.
        env = envs(modes={"cpu": "slow"}, cpu_workers=3)
        run_concurrently(cpu_request(env), threads=3)
        env.cpu_workers = 1
        assert env.pool.detect_boxes(PLANES, gpu=None, gpu_device_path=None) == ANSWER
        assert alive(env.cpu_procs()) == [False, False, True]

    def test_a_busy_helper_beyond_a_lower_count_stops_when_its_request_ends(self, envs, monkeypatch, release):
        env = envs(modes={"cpu": "held"}, cpu_workers=2)
        flight = InFlight(monkeypatch, wanted=2)
        running = Concurrent(cpu_request(env), threads=2)
        assert flight.reached.wait(20)
        env.cpu_workers = 1
        env.pool.reconcile_cpu_helpers()
        assert alive(env.cpu_procs()) == [True, True]  # neither is pulled mid-request
        release()
        results, errors = running.join()
        assert errors == [] and results == [ANSWER] * 2
        wait_until_alive_count(env.cpu_procs(), 1)
        assert alive(env.cpu_procs()) == [False, True]
        assert env.pool.detect_boxes(PLANES, gpu=None, gpu_device_path=None) == ANSWER
        assert len(env.cpu_starts()) == 2

    def test_lowering_then_raising_the_count_while_both_are_busy_keeps_both_helpers(self, envs, monkeypatch, release):
        env = envs(modes={"cpu": "held"}, cpu_workers=2)
        flight = InFlight(monkeypatch, wanted=2)
        running = Concurrent(cpu_request(env), threads=2)
        assert flight.reached.wait(20)
        env.cpu_workers = 1
        env.pool.reconcile_cpu_helpers()
        env.cpu_workers = 2
        env.pool.reconcile_cpu_helpers()
        release()
        results, errors = running.join()
        assert errors == [] and results == [ANSWER] * 2
        assert alive(env.cpu_procs()) == [True, True]

    def test_a_stopped_helper_leaves_the_pool_before_its_process_is_stopped(self, envs, monkeypatch):
        # Its key can be handed out again the moment the pool's lock is released: a request starting a helper under
        # that key must get a new process, never the one about to be killed.
        env = envs(modes={"cpu": "slow"}, cpu_workers=2)
        run_concurrently(cpu_request(env), threads=2)
        seen: list[tuple[set[str], list[int]]] = []

        def stop(helpers):
            seen.append((set(env.pool._helpers), [helper.proc.pid for helper in helpers]))
            th.TextDetectorPool._stop_helpers(helpers)

        monkeypatch.setattr(env.pool, "_stop_helpers", stop)
        env.cpu_workers = 1
        env.pool.reconcile_cpu_helpers()
        [(keys_left, stopped)] = [entry for entry in seen if entry[1]]
        assert len(stopped) == 1 and len(keys_left) == 1  # out of the pool before its kill
        assert stopped[0] not in {helper.proc.pid for helper in env.pool._helpers.values()}

    def test_a_higher_count_lets_more_helpers_start(self, envs, monkeypatch, release):
        env = envs(modes={"cpu": "held"}, cpu_workers=1)
        release()
        run_concurrently(cpu_request(env), threads=3)
        assert len(env.cpu_starts()) == 1
        Path(os.environ["FAKE_RELEASE_FILE"]).unlink()
        env.cpu_workers = 3
        flight = InFlight(monkeypatch, wanted=3)
        running = Concurrent(cpu_request(env), threads=3)
        assert flight.reached.wait(20)
        release()
        results, errors = running.join()
        assert errors == [] and results == [ANSWER] * 3
        assert len(env.cpu_starts()) == 3 and flight.peak == 3

    def test_close_all_wakes_a_request_waiting_for_a_cpu_helper(self, envs, monkeypatch):
        monkeypatch.setattr(th, "CLOSE_GRACE_S", 0.5)  # the hung helper is killed once this runs out
        env = envs(modes={"cpu": "hang-on-request"}, cpu_workers=1, request_timeout_s=30.0)
        flight = InFlight(monkeypatch, wanted=1)
        first = Concurrent(cpu_request(env))
        assert flight.reached.wait(20)
        second = Concurrent(cpu_request(env))  # waits: the only helper is busy
        time.sleep(0.3)
        started = time.monotonic()
        env.pool.close_all()
        failed = first.join()[1] + second.join()[1]
        assert time.monotonic() - started < 10
        assert len(failed) == 2 and all(isinstance(exc, th.TextDetShuttingDownError) for exc in failed)
        assert len(env.cpu_starts()) == 1

    def test_every_cpu_helper_keeps_to_two_threads(self, monkeypatch, tmp_path):
        monkeypatch.setenv(th.MODEL_ENV, str(tmp_path / "m.onnx"))
        command = th.helper_command(th.HelperSpec("cpu#3", "cpu", None, False, {}))
        assert command[command.index("--threads") + 1] == "2"


class TestShutdown:
    """close_all() is the end of the pool: nothing it kills counts as that device failing."""

    def test_close_all_racing_an_in_flight_request_never_demotes_the_device(self, envs, loguru_caplog, monkeypatch):
        monkeypatch.setattr(th, "CLOSE_GRACE_S", 0.5)  # the hung helper is killed once this runs out
        env = envs(modes={"webgpu": "hang-on-request"}, request_timeout_s=30.0)
        flight = InFlight(monkeypatch, wanted=1)
        worker = Concurrent(lambda: env.pool.detect_boxes(PLANES, gpu="NVIDIA", gpu_device_path="cuda:0"))
        assert flight.reached.wait(20)
        env.pool.close_all()
        results, failed = worker.join()
        assert results == []
        assert len(failed) == 1 and isinstance(failed[0], th.TextDetShuttingDownError)
        assert "shutting down" in str(failed[0])
        assert env.pool.backend_of("NVIDIA", "cuda:0") == "webgpu"
        # A busy machine can take longer than the wait to end the killed helper, and that is all it may warn about.
        assert all("didn't stop when killed" in warning for warning in warnings_in(loguru_caplog))

    def test_close_all_racing_an_in_flight_cpu_request_says_shutting_down(self, envs, monkeypatch):
        monkeypatch.setattr(th, "CLOSE_GRACE_S", 0.5)  # the hung helper is killed once this runs out
        # The CPU helper's request killed by close_all is the pool ending, not text detection failing.
        env = envs(modes={"cpu": "hang-on-request"}, request_timeout_s=30.0)
        flight = InFlight(monkeypatch, wanted=1)
        worker = Concurrent(cpu_request(env))
        assert flight.reached.wait(20)
        env.pool.close_all()
        results, failed = worker.join()
        assert results == []
        assert len(failed) == 1 and isinstance(failed[0], th.TextDetShuttingDownError)
        assert str(failed[0]) == "Text detection is shutting down"

    @pytest.mark.parametrize(
        ("backend", "gpu", "device"), [("webgpu", "NVIDIA", "cuda:0"), ("cpu", None, None)], ids=["gpu", "cpu"]
    )
    def test_a_stop_that_kills_the_helper_mid_request_is_not_the_device_failing(
        self, envs, monkeypatch, loguru_caplog, backend, gpu, device
    ):
        # The app's stop kills the helpers before close_all runs, so the pool isn't closed yet when the request fails.
        env = envs(modes={backend: "crash-on-request"})
        flight = InFlight(monkeypatch, wanted=1)
        monkeypatch.setattr(th, "is_shutting_down", flight.reached.is_set)  # True once the request is in flight

        with pytest.raises(th.TextDetShuttingDownError) as caught:
            env.pool.detect_boxes(PLANES, gpu=gpu, gpu_device_path=device)

        assert caught.type is th.TextDetShuttingDownError
        assert [spec.backend for spec in env.specs] == [backend]
        assert env.pool.backend_of(gpu, device) == backend
        assert warnings_in(loguru_caplog) == []

    @pytest.mark.parametrize(("gpu", "device"), [(None, None), ("NVIDIA", "cuda:0")], ids=["cpu", "gpu"])
    def test_a_helper_that_comes_up_after_close_all_is_stopped_not_kept(self, envs, monkeypatch, gpu, device):
        # close_all takes its list of helpers while another thread is still starting one: that helper must not be
        # added to a pool nobody will close again (a WebGPU helper can outlive the app when nothing closes it).
        env = envs()
        real_start = th._start

        def start_then_close(spec, **kwargs):
            helper = real_start(spec, **kwargs)
            env.pool.close_all()
            return helper

        monkeypatch.setattr(th, "_start", start_then_close)
        with pytest.raises(th.TextDetShuttingDownError, match="shutting down"):
            env.pool.detect_boxes(PLANES, gpu=gpu, gpu_device_path=device)
        assert env.pool._helpers == {}
        assert env.procs[0].wait(timeout=10) is not None

    def test_a_request_after_the_app_began_stopping_starts_no_helper(self, envs, monkeypatch):
        env = envs()
        monkeypatch.setattr(th, "is_shutting_down", lambda: True)
        with pytest.raises(th.TextDetShuttingDownError):
            env.pool.detect_boxes(PLANES, gpu="NVIDIA", gpu_device_path="cuda:0")
        assert env.specs == []

    def test_a_request_after_close_all_starts_no_new_helper(self, envs):
        env = envs()
        assert env.pool.detect_boxes(PLANES, gpu=None, gpu_device_path=None) == ANSWER
        env.pool.close_all()
        with pytest.raises(th.TextDetShuttingDownError, match="shutting down"):
            env.pool.detect_boxes(PLANES, gpu=None, gpu_device_path=None)
        with pytest.raises(th.TextDetShuttingDownError, match="shutting down"):
            env.pool.detect_boxes(PLANES, gpu="NVIDIA", gpu_device_path="cuda:0")
        assert len(env.specs) == 1


class TestNoThreadToBeHad:
    """At a process limit ``Thread.start`` raises RuntimeError: a helper must not be left behind, and the request must
    fail as a helper's failure does, so the CPU fallback runs."""

    def _refuse(self, monkeypatch, name: str) -> None:
        real_start = threading.Thread.start

        def start(thread):
            if thread.name == name:
                raise RuntimeError("can't start new thread")
            real_start(thread)

        monkeypatch.setattr(threading.Thread, "start", start)

    def test_a_helper_whose_output_cant_be_read_is_killed(self, monkeypatch, tmp_path):
        self._refuse(monkeypatch, "textdet-helper-out")
        started: list[subprocess.Popen] = []

        def popen(argv, **kwargs):
            started.append(subprocess.Popen(argv, **kwargs))
            return started[-1]

        spec = th.HelperSpec(key="cpu", backend="cpu", pci_bus_id=None, selftest=False, env=None)
        with pytest.raises(th.HelperStartError, match="couldn't start a thread"):
            th._start(spec, command=lambda _: [sys.executable, "-c", "import time; time.sleep(30)"], popen=popen,
                      start_timeout_s=20.0, request_timeout_s=20.0)  # fmt: skip
        assert started[0].returncode == -signal.SIGKILL and started[0].stdin.closed and started[0].stdout.closed

    def test_no_temporary_file_is_a_helper_that_couldnt_be_started(self, monkeypatch):
        def refuse(*args, **kwargs):
            raise OSError(30, "Read-only file system")

        monkeypatch.setattr(th.tempfile, "TemporaryFile", refuse)
        spec = th.HelperSpec(key="cpu", backend="cpu", pci_bus_id=None, selftest=False, env=None)
        with pytest.raises(th.HelperStartError, match="temporary file.*Read-only file system") as raised:
            th._start(spec, command=lambda _: [sys.executable], popen=subprocess.Popen, start_timeout_s=1.0,
                      request_timeout_s=1.0)  # fmt: skip
        assert raised.value.plain == th.NOT_SPAWNED

    def test_a_request_that_cant_be_sent_is_a_helper_failure(self, monkeypatch):
        proc = SimpleNamespace(stdout=io.BytesIO(b""), stdin=io.BytesIO(), poll=lambda: None, wait=lambda timeout: 0)
        helper = th._Helper(proc, io.BytesIO(), 5.0)
        self._refuse(monkeypatch, "textdet-helper-in")
        with pytest.raises(th.HelperError, match="couldn't start a thread"):
            helper.request(np.zeros((1, 2, 3), np.uint8))
        assert helper._writer is None  # nothing for close() to join

    def test_no_reaper_thread_does_not_fail_the_close(self, monkeypatch, loguru_caplog):
        proc = SimpleNamespace(stdout=io.BytesIO(b""), stdin=io.BytesIO(), poll=lambda: None, wait=lambda timeout: 0,
                               pid=4321)  # fmt: skip
        helper = th._Helper(proc, io.BytesIO(), 5.0)
        monkeypatch.setattr(th.os, "killpg", lambda pid, sig: None)
        self._refuse(monkeypatch, "textdet-helper-reaper")
        helper.close(0)
        assert "Couldn't start a thread to collect a text detection helper" in loguru_caplog.text

    def test_a_helper_that_wont_die_is_counted_until_its_reaper_collects_it(self, monkeypatch, loguru_caplog):
        let_go = threading.Event()

        def wait(timeout=None):
            if timeout is None:
                let_go.wait(10)
            return 0

        proc = SimpleNamespace(stdout=io.BytesIO(b""), stdin=io.BytesIO(), poll=lambda: None, wait=wait, pid=4321)
        helper = th._Helper(proc, io.BytesIO(), 5.0)
        monkeypatch.setattr(th.os, "killpg", lambda pid, sig: None)
        helper.close(0)
        reapers = [t for t in threading.enumerate() if t.name == "textdet-helper-reaper"]
        assert bounded_process.stuck_processes("textdet-helper-reaper") == 1
        assert "A text detection helper didn't stop when killed; leaving it to finish on its own" in loguru_caplog.text
        let_go.set()
        for reaper in reapers:
            reaper.join(timeout=10)
        assert bounded_process.stuck_processes("textdet-helper-reaper") == 0
        assert proc.stdin.closed and proc.stdout.closed


@pytest.mark.parametrize(("saved", "expected"), [(0, 0), (1, 1), (6, 6)])
def test_the_app_reads_the_saved_cpu_worker_count(monkeypatch, saved, expected):
    from media_preview_generator.web import settings_manager
    from media_preview_generator.worker_groups import groups_from_legacy

    settings = SimpleNamespace(worker_groups=groups_from_legacy({"cpu_threads": saved}))
    monkeypatch.setattr(settings_manager, "peek_settings_manager", lambda: settings)
    assert th._configured_cpu_workers() == expected


def test_a_saved_count_that_cant_be_read_means_one_cpu_helper(monkeypatch):
    from media_preview_generator.web import settings_manager

    class Broken:
        @property
        def worker_groups(self):
            raise OSError("settings.json unreadable")

    monkeypatch.setattr(settings_manager, "peek_settings_manager", Broken)
    assert th._configured_cpu_workers() == 1


def test_outside_the_app_the_count_is_one_and_no_settings_are_loaded(monkeypatch):
    # The process pool can run with no settings loaded; reading the count mustn't load /config's.
    from media_preview_generator.web import settings_manager

    monkeypatch.setattr(settings_manager, "_settings_manager", None)
    monkeypatch.setattr(settings_manager, "get_settings_manager", lambda *a: pytest.fail("loaded the settings"))
    assert th._configured_cpu_workers() == 1
    assert settings_manager._settings_manager is None


def test_reconciling_the_cpu_helpers_before_any_text_detection_starts_no_pool(monkeypatch):
    monkeypatch.setattr(th, "_pool", None)
    th.reconcile_textdet_cpu_helpers()
    assert th._pool is None


def test_reconciling_the_cpu_helpers_reaches_the_apps_pool(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(th, "_pool", SimpleNamespace(reconcile_cpu_helpers=lambda: calls.append("reconciled")))
    th.reconcile_textdet_cpu_helpers()
    assert calls == ["reconciled"]
