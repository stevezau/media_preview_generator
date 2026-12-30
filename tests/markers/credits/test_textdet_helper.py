"""Which helper a request goes to, GPU failures and CPU fallback, and the command started."""

# ruff: noqa: F811 - imported fixtures

from __future__ import annotations

import os
import signal
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pytest

from media_preview_generator.gpu.vulkan_probe import VulkanProbeResult
from media_preview_generator.markers.credits import textdet_helper as th
from tests.helpers.processes import is_running
from tests.helpers.waiting import wait_for
from tests.markers.credits.textdet_pool_helpers import (  # noqa: F401 - fixtures
    ANSWER,
    HARDWARE,
    NVIDIA_ICD,
    PIN_ENV,
    PLANES,
    SOFTWARE,
    UNANSWERED,
    WORKER_PCI,
    Concurrent,
    _bug_report_details,
    clock,
    envs,
    release,
    run_concurrently,
)
from tests.markers.fakes import infos_in, warnings_in

NO_VULKAN = VulkanProbeResult(device=None, is_software=False)


class TestOpenVino:
    """An Intel GPU that runs through its GuC firmware is read with OpenVINO, and with WebGPU once that fails."""

    ASK = {"gpu": "INTEL", "gpu_device_path": "/dev/dri/renderD128"}
    KEY = "/dev/dri/renderD128"
    # The helper that ran the accuracy check holds what compiling left behind, so another is started to serve.
    CHECKED, SERVES = (KEY, "openvino", True), (KEY, "openvino", False)
    WEBGPU = (KEY, "webgpu", True)

    def test_an_intel_gpu_is_read_with_openvino(self, envs, loguru_caplog):
        env = envs(openvino=True)
        for _ in range(2):
            assert env.pool.detect_boxes(PLANES, **self.ASK) == ANSWER
        assert env.pool.read_text(PLANES, **self.ASK) == [["0 boxes read on openvino"], ["9 boxes read on openvino"]]
        assert env.backends() == [self.CHECKED, self.SERVES]
        assert env.procs[0].wait(timeout=10) == -signal.SIGKILL
        assert env.specs[0].pci_bus_id == "0000:00:02.0"
        assert env.pool.backend_of("INTEL", self.KEY) == "openvino"
        assert env.pool.device_status() == [{"key": self.KEY, "backend": "openvino", "reason": ""}]
        assert f"Credit text detection on {self.KEY}: GPU with OpenVINO (median 9.0 ms" in loguru_caplog.text

    @pytest.mark.parametrize(
        ("gpu", "path", "guc", "installed"),
        [
            ("INTEL", "/dev/dri/renderD128", False, "1.9.0"),
            ("INTEL", "/dev/dri/renderD128", True, None),
            ("AMD", "/dev/dri/renderD128", True, "1.9.0"),
            ("NVIDIA", "cuda:0", True, "1.9.0"),
        ],
        ids=["intel-without-guc", "not-installed", "amd", "nvidia"],
    )
    def test_everything_else_is_read_with_webgpu(self, envs, monkeypatch, gpu, path, guc, installed):
        env = envs(openvino=guc)
        monkeypatch.setattr(th, "_package_version", lambda name: installed)
        assert env.pool.detect_boxes(PLANES, gpu=gpu, gpu_device_path=path) == ANSWER
        assert env.backends() == [(path, "webgpu", True)]

    @pytest.mark.parametrize(
        ("mode", "starts", "why"),
        [
            ("selftest-cpu", [CHECKED], "the GPU got 3 of 31 test pictures wrong"),
            ("session-failed", [CHECKED], "session failed"),
            ("bad-ready", [CHECKED], "hello"),
            (["ok", "session-failed"], [CHECKED, SERVES], "session failed"),
            ("crash-on-request", [CHECKED, SERVES], "the helper exited (9)"),
            ("error-reply", [CHECKED, SERVES], "boom"),
        ],
    )
    def test_openvino_failing_moves_the_gpu_to_webgpu_and_the_request_with_it(
        self, envs, loguru_caplog, mode, starts, why
    ):
        env = envs(openvino=True, modes={"openvino": mode})
        reported: list[str] = []
        for _ in range(2):
            assert env.pool.detect_boxes(PLANES, **self.ASK, on_cpu=reported.append) == ANSWER
        # WebGPU passes an accuracy check of its own, and OpenVINO isn't tried again.
        assert env.backends() == [*starts, self.WEBGPU]
        assert env.pool.backend_of("INTEL", self.KEY) == "webgpu"
        assert reported == []  # no file was read on the CPU
        assert warnings_in(loguru_caplog) == []
        [line] = [text for text in infos_in(loguru_caplog) if "OpenVINO can't be used" in text]
        assert line.startswith(f"Credits on {self.KEY}: OpenVINO can't be used on this GPU, so WebGPU reads them: ")
        assert why in line
        [details] = _bug_report_details(loguru_caplog)
        assert details["engine"] == "openvino" and why in details["error"]
        assert "openvino_ep" in details
        assert bool(details["selftest"]) is (mode == "selftest-cpu")  # what the check got wrong, as for WebGPU

    def test_a_helper_this_machine_couldnt_start_leaves_the_gpu_on_openvino(self, envs, clock, monkeypatch):
        env = envs(openvino=True)
        make, full = th.tempfile.TemporaryFile, [OSError(28, "No space left on device")]

        def once_full(*args, **kwargs):
            if full:
                raise full.pop()
            return make(*args, **kwargs)

        monkeypatch.setattr(th.tempfile, "TemporaryFile", once_full)
        reported: list[str] = []
        assert env.pool.detect_boxes(PLANES, **self.ASK, on_cpu=reported.append) == ANSWER
        assert reported == [
            f"Credits read on the CPU: the GPU {th.NOT_SPAWNED} while starting up. It's tried again shortly."
        ]
        clock.advance(th.GPU_RETRY_BASE_S + 1)
        assert env.pool.detect_boxes(PLANES, **self.ASK) == ANSWER
        assert env.backends() == [("cpu", "cpu", False), self.CHECKED, self.SERVES]
        assert env.pool.backend_of("INTEL", self.KEY) == "openvino"

    def test_both_failing_is_the_gpu_failing(self, envs, clock, loguru_caplog):
        env = envs(openvino=True, modes={"openvino": "crash-on-request", "webgpu": ["crash-on-request", "ok"]})
        reported: list[str] = []
        assert env.pool.detect_boxes(PLANES, **self.ASK, on_cpu=reported.append) == ANSWER
        assert [backend for _, backend, _ in env.backends()] == ["openvino", "openvino", "webgpu", "cpu"]
        assert len(reported) == 1 and "It's tried again shortly" in reported[0]
        assert len(warnings_in(loguru_caplog)) == 1
        clock.advance(th.GPU_RETRY_BASE_S + 1)
        assert env.pool.detect_boxes(PLANES, **self.ASK) == ANSWER
        assert env.pool.backend_of("INTEL", self.KEY) == "webgpu"

    def test_one_that_left_on_its_idle_timer_starts_again_with_openvino(self, envs):
        env = envs(openvino=True, idle_exit_s=0.3)
        assert env.pool.detect_boxes(PLANES, **self.ASK) == ANSWER
        assert env.procs[1].wait(timeout=10) == th.IDLE_EXIT_CODE
        assert env.pool.detect_boxes(PLANES, **self.ASK) == ANSWER
        assert env.backends() == [self.CHECKED, self.SERVES, self.SERVES]

    def test_one_that_comes_up_after_another_failed_doesnt_spare_webgpu_its_accuracy_check(self, envs, loguru_caplog):
        env = envs(openvino=True)
        spec = th.HelperSpec(self.KEY, "openvino", "0000:00:02.0", False, {})
        with env.pool._guard:
            env.pool._state(self.KEY).openvino_off = True  # another failed while this one was starting
        ready = {"backend": "openvino", "selftest": None, "reason": ""}
        assert env.pool._accept_gpu_helper(self.KEY, ready, "INTEL", spec) is True
        assert "GPU with OpenVINO" not in loguru_caplog.text
        assert env.pool.detect_boxes(PLANES, **self.ASK) == ANSWER
        assert env.backends() == [self.WEBGPU]

    @pytest.mark.parametrize(
        ("verdict", "off", "backend", "selftest"),
        [
            (None, False, "openvino", True),
            ("openvino", False, "openvino", False),
            (None, True, "webgpu", True),
            ("webgpu", True, "webgpu", False),
            ("cpu", True, "webgpu", True),  # another failed the check just before this one starts
        ],
    )
    def test_only_the_engine_that_passed_skips_the_accuracy_check(self, envs, verdict, off, backend, selftest):
        env = envs(openvino=True)
        with env.pool._guard:
            state = env.pool._state(self.KEY)
            state.verdict, state.openvino_off = verdict, off
        spec = env.pool._gpu_spec(self.KEY, self.KEY, "INTEL", self.KEY)
        assert (spec.backend, spec.selftest) == (backend, selftest)

    def test_a_helper_that_comes_up_after_the_check_failed_doesnt_serve(self, envs):
        env = envs(openvino=True)
        with env.pool._guard:
            env.pool._state(self.KEY).verdict = "cpu"
        spec = th.HelperSpec(self.KEY, "webgpu", "0000:00:02.0", False, {})
        ready = {"backend": "webgpu", "selftest": None, "reason": ""}
        assert env.pool._accept_gpu_helper(self.KEY, ready, "INTEL", spec) is False
        assert env.pool.backend_of("INTEL", self.KEY) == "cpu"

    def test_openvino_helpers_started_while_one_was_failing_serve_no_more(self, envs):
        env = envs(openvino=True)
        with env.pool._guard:
            state = env.pool._state(self.KEY)
            failed, busy, idle = (state.slots.add() for _ in range(3))
            state.on_openvino |= {failed, busy, idle}
            state.slots.give_back(idle)
        assert env.pool._leave_openvino(self.KEY, failed, th.HelperError("it exited 9")) is True
        assert state.outdated == {busy}
        assert idle not in state.slots.keys

    def test_one_more_that_cant_start_leaves_the_others_on_openvino(self, envs, release):
        env = envs(openvino=True, modes={"openvino": ["ok", "held", "session-failed"]})
        release()
        assert env.pool.detect_boxes(PLANES, **self.ASK) == ANSWER
        release.hold_again()
        state = env.pool._gpus[self.KEY]
        busy = Concurrent(lambda: env.pool.read_text(PLANES, **self.ASK))
        wait_for(lambda: not state.slots.idle)
        second = Concurrent(lambda: env.pool.read_text(PLANES, **self.ASK))
        wait_for(lambda: state.sharing_logged)
        release()
        on_openvino = [["0 boxes read on openvino"], ["9 boxes read on openvino"]]
        assert busy.join() == ([on_openvino], [])
        assert second.join() == ([on_openvino], [])
        assert env.backends() == [self.CHECKED, self.SERVES, self.SERVES]

    def test_the_other_workers_requests_move_too_when_one_helper_crashes(self, envs, release):
        env = envs(openvino=True, modes={"openvino": ["ok", "held", "crash-on-request"]})
        release()
        assert env.pool.detect_boxes(PLANES, **self.ASK) == ANSWER
        release.hold_again()
        state = env.pool._gpus[self.KEY]
        busy = Concurrent(lambda: env.pool.read_text(PLANES, **self.ASK))
        wait_for(lambda: not state.slots.idle)
        crashed = Concurrent(lambda: env.pool.read_text(PLANES, **self.ASK))
        wait_for(lambda: state.openvino_off)
        release()
        # What the busy OpenVINO helper answers after the crash isn't used either.
        on_webgpu = ["0 boxes read on webgpu"], ["9 boxes read on webgpu"]
        assert busy.join() == ([[*on_webgpu]], [])
        assert crashed.join() == ([[*on_webgpu]], [])
        assert env.backends()[:4] == [self.CHECKED, self.SERVES, self.SERVES, self.WEBGPU]
        assert env.pool.backend_of("INTEL", self.KEY) == "webgpu"
        assert state.on_openvino == set()
        with env.pool._guard:
            assert state.may_start_another()  # OpenVINO's crash doesn't limit WebGPU to fewer helpers


class TestRouting:
    def test_a_cpu_worker_uses_the_cpu_helper(self, envs):
        env = envs()
        assert env.pool.detect_boxes(PLANES, gpu=None, gpu_device_path=None) == ANSWER
        assert env.backends() == [("cpu", "cpu", False)]
        assert env.specs[0].pci_bus_id is None
        assert "VK_DRIVER_FILES" not in env.started[0]["env"]
        assert "DRI_PRIME" not in env.started[0]["env"]

    def test_an_nvidia_worker_starts_one_webgpu_helper_with_the_vulkan_env_and_keeps_it(self, envs, loguru_caplog):
        env = envs()
        for _ in range(3):
            assert env.pool.detect_boxes(PLANES, gpu="NVIDIA", gpu_device_path="cuda:0") == ANSWER
        assert env.backends() == [("cuda:0", "webgpu", True)]
        assert env.specs[0].pci_bus_id == "0000:02:00.0"
        started = env.started[0]["env"]
        assert started["VK_DRIVER_FILES"] == NVIDIA_ICD
        assert started["DRI_PRIME"] == "pci-0000_02_00_0"
        assert started["MESA_VK_DEVICE_SELECT_FORCE_DEFAULT_DEVICE"] == "1"
        assert env.pool.backend_of("NVIDIA", "cuda:0") == "webgpu"
        assert (
            "Credit text detection on cuda:0: GPU with WebGPU (median 9.0 ms per frame, CPU 18.0 ms; GPU/CPU 0.5 per round), "
            "pinned to 0000:02:00.0" in loguru_caplog.text
        )

    @pytest.mark.parametrize(
        ("guc", "intel_debug"),
        [(False, "sync"), (True, None), (None, None)],
        ids=["i915-execlists", "i915-guc", "not-i915"],
    )
    def test_an_intel_gpu_without_guc_waits_for_each_batch_when_reading_credits(
        self, envs, monkeypatch, loguru_caplog, guc, intel_debug
    ):
        # #403: on i915 without GuC submission the credit models read wrong unless each batch is waited on.
        asked: list[str | None] = []
        env = envs()
        monkeypatch.setattr(th, "i915_guc_submission", lambda pci: asked.append(pci) or guc)
        assert env.pool.detect_boxes(PLANES, gpu="INTEL", gpu_device_path="/dev/dri/renderD128") == ANSWER
        assert asked == ["0000:00:02.0"]
        assert env.specs[0].selftest is True  # the self-test runs the way the GPU will be used
        assert env.started[0]["env"].get("INTEL_DEBUG") == intel_debug
        assert env.started[0]["env"]["DRI_PRIME"] == "pci-0000_00_02_0"
        assert ("runs without GuC" in loguru_caplog.text) is (guc is False)

    def test_a_helper_started_again_after_the_verdict_still_waits_and_the_line_is_logged_once(
        self, envs, monkeypatch, loguru_caplog
    ):
        # The later helper serves without a self-test, so it must run exactly as the self-tested one did.
        env = envs(idle_exit_s=0.3)
        monkeypatch.setattr(th, "i915_guc_submission", lambda pci: False)
        assert env.pool.detect_boxes(PLANES, gpu="INTEL", gpu_device_path="/dev/dri/renderD128") == ANSWER
        assert env.procs[0].wait(timeout=10) == th.IDLE_EXIT_CODE
        assert env.pool.detect_boxes(PLANES, gpu="INTEL", gpu_device_path="/dev/dri/renderD128") == ANSWER
        assert [spec.selftest for spec in env.specs] == [True, False]
        assert [started["env"].get("INTEL_DEBUG") for started in env.started] == ["sync", "sync"]
        assert loguru_caplog.text.count("runs without GuC") == 1

    def test_a_gpu_that_keeps_failing_to_start_logs_the_wait_line_once(self, envs, clock, monkeypatch, loguru_caplog):
        env = envs(modes={"webgpu": "crash-on-request"})
        monkeypatch.setattr(th, "i915_guc_submission", lambda pci: False)
        for _ in range(3):
            env.pool.detect_boxes(PLANES, gpu="INTEL", gpu_device_path="/dev/dri/renderD128")
            clock.advance(th.GPU_RETRY_MAX_S + 1)
        assert len([s for s in env.specs if s.backend == "webgpu"]) == 3
        assert loguru_caplog.text.count("runs without GuC") == 1

    @pytest.mark.parametrize("gpu", ["INTEL", "AMD"])
    def test_a_vaapi_worker_gets_no_nvidia_overrides(self, envs, gpu):
        env = envs()
        assert env.pool.detect_boxes(PLANES, gpu=gpu, gpu_device_path="/dev/dri/renderD128") == ANSWER
        assert env.backends() == [("/dev/dri/renderD128", "webgpu", True)]
        started = env.started[0]["env"]
        assert "VK_DRIVER_FILES" not in started
        assert started["DRI_PRIME"] == "pci-0000_00_02_0"
        assert started["MESA_VK_DEVICE_SELECT_FORCE_DEFAULT_DEVICE"] == "1"

    @pytest.mark.parametrize(("gpu", "path"), [("VIDEOCORE", "/dev/dri/renderD128"), ("ARM", "/dev/dri/renderD128")])
    def test_gpus_without_a_webgpu_path_use_the_cpu(self, envs, gpu, path):
        env = envs()
        assert env.pool.detect_boxes(PLANES, gpu=gpu, gpu_device_path=path) == ANSWER
        assert env.backends() == [("cpu", "cpu", False)]
        assert env.pool.backend_of(gpu, path) == "cpu"

    @pytest.mark.parametrize("vulkan", [NO_VULKAN, SOFTWARE, UNANSWERED], ids=["none", "software", "unanswered"])
    def test_an_apple_gpu_reads_on_the_gpu_whatever_vulkan_says(self, envs, vulkan):
        # WebGPU runs on Metal on a Mac, which has no Vulkan of its own.
        env = envs(vulkan=vulkan)
        reported: list[str] = []
        ask = {"gpu": "APPLE", "gpu_device_path": "videotoolbox", "on_cpu": reported.append}
        assert env.pool.detect_boxes(PLANES, **ask) == ANSWER
        assert env.backends() == [("videotoolbox", "webgpu", True)]
        assert env.pool.backend_of("APPLE", "videotoolbox") == "webgpu"
        assert reported == []

    def test_other_scripts_read_on_the_cpu_are_logged_and_the_gpu_still_serves(self, envs, loguru_caplog):
        env = envs(modes={"webgpu": "scripts-on-cpu"})
        assert env.pool.detect_boxes(PLANES, gpu="NVIDIA", gpu_device_path="cuda:0") == ANSWER
        assert env.pool.backend_of("NVIDIA", "cuda:0") == "webgpu"
        assert (
            "Credit text on cuda:0: the other scripts' models read on the CPU: RuntimeError: EP_FAIL"
            in loguru_caplog.text
        )

    @pytest.mark.parametrize(("vulkan", "why"), [(SOFTWARE, "software"), (NO_VULKAN, "no device at all")])
    def test_software_vulkan_never_starts_a_gpu_helper(self, envs, loguru_caplog, vulkan, why):
        env = envs(vulkan=vulkan)
        assert env.pool.detect_boxes(PLANES, gpu="NVIDIA", gpu_device_path="cuda:0") == ANSWER
        assert env.backends() == [("cpu", "cpu", False)], why
        assert "Credit text detection on cuda:0: CPU (Vulkan reports no hardware GPU)" in loguru_caplog.text

    @pytest.mark.parametrize(("gpu", "device", "kept"), [("NVIDIA", "cuda:0", False), ("INTEL", "cuda:0", True)])
    def test_an_nvidia_helper_on_the_cpu_without_an_address_is_tried_again(self, envs, monkeypatch, gpu, device, kept):
        # One failed nvidia-smi read: with several display devices the helper can't choose one, which says nothing
        # about the card. Another vendor's address comes from sysfs, and its CPU answer stands.
        env = envs(modes={"webgpu": ["software-adapter", "ok"]})
        monkeypatch.setattr(th, "worker_pci_bus_id", lambda gpu, path: None)
        assert env.pool.detect_boxes(PLANES, gpu=gpu, gpu_device_path=device) == ANSWER
        env.pool._gpus[device].retry_at = 0.0  # the back-off is over

        assert env.pool.detect_boxes(PLANES, gpu=gpu, gpu_device_path=device) == ANSWER

        assert env.pool.backend_of(gpu, device) == ("cpu" if kept else "webgpu")

    def test_the_verdict_line_names_the_pin_even_when_there_is_no_address(self, envs, monkeypatch, loguru_caplog):
        env = envs()
        monkeypatch.setattr(th, "worker_pci_bus_id", lambda gpu, path: None)
        assert env.pool.detect_boxes(PLANES, gpu="NVIDIA", gpu_device_path="cuda:0") == ANSWER
        assert "pinned to no address (unpinned)" in loguru_caplog.text

    def test_backend_of_answers_before_any_request(self, envs):
        env = envs()
        assert env.pool.backend_of(None, None) == "cpu"  # a CPU worker never has anything else
        assert env.pool.backend_of("NVIDIA", "cuda:0") is None  # not started yet

    def test_two_gpu_workers_get_a_helper_each(self, envs):
        env = envs()
        assert env.pool.detect_boxes(PLANES, gpu="NVIDIA", gpu_device_path="cuda:0") == ANSWER
        assert env.pool.detect_boxes(PLANES, gpu="NVIDIA", gpu_device_path="cuda:1") == ANSWER
        assert env.backends() == [("cuda:0", "webgpu", True), ("cuda:1", "webgpu", True)]
        assert env.pool.backend_of("NVIDIA", "cuda:1") == "webgpu"
        # Only the environment puts a helper on its own card, so the two must differ.
        assert [k["env"]["DRI_PRIME"] for k in env.started] == ["pci-0000_02_00_0", "pci-0000_65_00_0"]


class TestGpuVerdicts:
    """What keeps a GPU worker's text detection on the CPU for good: only a GPU that can't run it, or wrong boxes."""

    def test_a_gpu_that_finds_other_boxes_than_the_cpu_moves_to_the_cpu_for_good_with_a_warning(
        self, envs, clock, loguru_caplog
    ):
        env = envs(modes={"webgpu": "selftest-cpu"})
        for _ in range(2):
            assert env.pool.detect_boxes(PLANES, gpu="NVIDIA", gpu_device_path="cuda:0") == ANSWER
        clock.advance(th.IDLE_EXIT_S / 2)  # past every short back-off: a verdict has none to wait out
        assert env.pool.detect_boxes(PLANES, gpu="NVIDIA", gpu_device_path="cuda:0") == ANSWER
        assert env.backends() == [("cuda:0", "webgpu", True), ("cpu", "cpu", False)]
        assert env.procs[0].wait(timeout=10) is not None  # the GPU helper was closed
        assert env.pool.backend_of("NVIDIA", "cuda:0") == "cpu"
        warnings = warnings_in(loguru_caplog)
        assert len(warnings) == 1
        assert "cuda:0" in warnings[0]
        assert "read on the CPU until the app restarts" in warnings[0]
        assert "the GPU got 3 of 31 test pictures wrong" in warnings[0]
        assert "GPU HANG" not in warnings[0]  # a small difference, not a blank one: no driver hint

    def test_a_software_adapter_moves_the_device_to_the_cpu_for_good_without_a_warning(
        self, envs, clock, loguru_caplog
    ):
        # llvmpipe isn't a GPU: the CPU is right there, and nothing is wrong with the install's GPU worker.
        env = envs(modes={"webgpu": "software-adapter"})
        assert env.pool.detect_boxes(PLANES, gpu="INTEL", gpu_device_path="/dev/dri/renderD128") == ANSWER
        clock.advance(th.IDLE_EXIT_S / 2)
        assert env.pool.detect_boxes(PLANES, gpu="INTEL", gpu_device_path="/dev/dri/renderD128") == ANSWER
        assert env.backends() == [("/dev/dri/renderD128", "webgpu", True), ("cpu", "cpu", False)]
        assert env.pool.backend_of("INTEL", "/dev/dri/renderD128") == "cpu"
        assert warnings_in(loguru_caplog) == []
        assert (
            "Credit text detection on /dev/dri/renderD128: CPU (WebGPU would run on llvmpipe (LLVM 19.1.1, 256 bits), "
            "a software renderer, not on this GPU)" in infos_in(loguru_caplog)
        )


class TestGpuFailures:
    """A GPU helper failing costs that request, not the device: the GPU is tried again after a short back-off that
    doubles with failures in a row (capped, never given up on), as previews keep trying the GPU on later files."""

    def _detect(self, env, **kwargs):
        return env.pool.detect_boxes(PLANES, gpu="NVIDIA", gpu_device_path="cuda:0", **kwargs)

    @pytest.mark.parametrize(
        ("mode", "timeouts", "self_tested"),
        [
            ("crash-on-request", {}, True),
            ("hang-on-request", {"request_timeout_s": 0.5}, True),  # a request that times out
            ("error-reply", {}, True),
            ("hang-start", {"start_timeout_s": 1.0}, False),
            ("bad-ready", {}, False),
            ("session-failed", {}, False),
        ],
    )
    def test_a_failing_gpu_helper_hands_that_request_to_the_cpu_and_the_gpu_is_tried_after_the_back_off(
        self, envs, monkeypatch, loguru_caplog, mode, timeouts, self_tested
    ):
        monkeypatch.setattr(
            th, "EXIT_CODE_WAIT_S", 0.5
        )  # a helper that is still running after its failure is waited on
        env = envs(modes={"webgpu": [mode, "ok"]}, **timeouts)
        failure_windows = []
        real_failed = env.pool._gpu_failed

        def gpu_failed(key, exc):
            before = time.monotonic()
            result = real_failed(key, exc)
            failure_windows.append((key, before, env.pool._gpus[key].retry_at, time.monotonic()))
            return result

        monkeypatch.setattr(env.pool, "_gpu_failed", gpu_failed)
        assert self._detect(env) == ANSWER
        ((key, before, retry_at, after),) = failure_windows
        assert key == "cuda:0"
        assert before + th.GPU_RETRY_BASE_S <= retry_at <= after + th.GPU_RETRY_BASE_S
        assert env.backends() == [("cuda:0", "webgpu", True), ("cpu", "cpu", False)]
        assert env.procs[0].wait(timeout=10) is not None  # killed, not left running
        assert env.pool.backend_of("NVIDIA", "cuda:0") == "cpu"
        # Inside the first back-off the next request stays on the CPU: one file's back-to-back requests don't each pay
        # a failing helper's start, hang or crash.
        # Place the recorded deadline clearly before/after real time. Advancing a real-clock offset to within
        # 0.5 s of it makes slow helper IPC expire the back-off under load. Subprocess timeout clocks stay untouched.
        env.pool._gpus["cuda:0"].retry_at = time.monotonic() + 60
        assert self._detect(env) == ANSWER
        assert len(env.gpu_starts()) == 1
        env.pool._gpus["cuda:0"].retry_at = time.monotonic() - 1
        assert self._detect(env) == ANSWER
        # A helper whose self-test had answered restarts without one; one that never got that far self-tests again.
        assert env.backends()[-1] == ("cuda:0", "webgpu", not self_tested)
        assert env.pool.backend_of("NVIDIA", "cuda:0") == "webgpu"
        (warning,) = warnings_in(loguru_caplog)
        assert warning.startswith("Credits on cuda:0: the GPU ")
        assert "(None)" not in warning and "GPU HANG" in warning
        assert f"the GPU is tried again in {th.GPU_RETRY_BASE_S:g} s" in warning
        assert "back on the GPU after 1 failed request" in " ".join(infos_in(loguru_caplog))

    def test_the_back_off_doubles_with_failures_in_a_row_and_stops_at_the_cap(self, envs, clock):
        env = envs(modes={"webgpu": "crash-on-request"})
        expected = []
        back_off = th.GPU_RETRY_BASE_S
        while True:
            expected.append(back_off)
            if back_off >= th.GPU_RETRY_MAX_S:
                break
            back_off = min(back_off * 2, th.GPU_RETRY_MAX_S)
        expected.append(th.GPU_RETRY_MAX_S)  # and stays there
        waited = []
        for failure, back_off in enumerate(expected, start=1):
            assert self._detect(env) == ANSWER
            assert len(env.gpu_starts()) == failure
            clock.advance(back_off - 0.5)
            assert self._detect(env) == ANSWER  # still inside this back-off: the CPU
            assert len(env.gpu_starts()) == failure
            assert env.pool.backend_of("NVIDIA", "cuda:0") == "cpu"
            clock.advance(0.5)
            waited.append(back_off)
        assert waited[:4] == [5.0, 10.0, 20.0, 40.0] and waited[-2:] == [600.0, 600.0]
        assert th.GPU_RETRY_BASE_S == 5.0 and th.GPU_RETRY_MAX_S == 600.0

    def test_a_success_resets_the_back_off(self, envs, clock):
        # Fail, fail (a 10 s back-off), succeed, then fail again: the back-off starts over at 5 s.
        env = envs(modes={"webgpu": ["crash-on-request", "crash-on-request", "crash-after-reply", "crash-on-request"]})
        assert self._detect(env) == ANSWER
        clock.advance(th.GPU_RETRY_BASE_S)
        assert self._detect(env) == ANSWER
        clock.advance(th.GPU_RETRY_BASE_S * 2)
        assert self._detect(env) == ANSWER  # the third helper answers on the GPU
        assert env.pool.backend_of("NVIDIA", "cuda:0") == "webgpu"
        assert len(env.gpu_starts()) == 3
        assert self._detect(env) == ANSWER  # it exited after its answer: a failure, read on the CPU
        clock.advance(th.GPU_RETRY_BASE_S - 0.5)
        assert self._detect(env) == ANSWER
        assert len(env.gpu_starts()) == 3
        clock.advance(1)
        assert self._detect(env) == ANSWER
        assert len(env.gpu_starts()) == 4  # 5 s after, not 20 s: the success reset the count

    def test_failures_in_a_row_keep_trying_the_gpu_and_warn_once_per_streak(self, envs, clock, loguru_caplog):
        # crash ×3 (one streak), a reply then an exit (the recovery, then a new streak), crash, ok.
        modes = ["crash-on-request"] * 3 + ["crash-after-reply", "crash-on-request", "ok"]
        env = envs(modes={"webgpu": modes})
        for request in range(1, 8):
            assert self._detect(env) == ANSWER, request
            clock.advance(100)  # past any back-off of these streaks, well inside a helper's idle time
        # Every request but the one that found the helper gone started a GPU helper: never given up on.
        assert len(env.gpu_starts()) == 6
        assert env.pool.backend_of("NVIDIA", "cuda:0") == "webgpu"
        warnings = warnings_in(loguru_caplog)
        assert len(warnings) == 2  # the first failure of each streak
        assert warnings[0].startswith("Credits on cuda:0: the GPU crashed (exit code 9) while reading credits.")
        assert all(w.startswith("Credits on cuda:0: the GPU ") for w in warnings)
        recoveries = [m for m in infos_in(loguru_caplog) if "back on the GPU" in m]
        assert recoveries == [
            "Credit text detection on cuda:0: back on the GPU after 3 failed requests",
            "Credit text detection on cuda:0: back on the GPU after 2 failed requests",
        ]

    def test_a_gpu_helper_that_restarts_on_the_cpu_is_a_failure_not_a_verdict(self, envs, clock, loguru_caplog):
        # It ran on this GPU before: coming back on the CPU after an idle exit is the driver failing this time.
        env = envs(modes={"webgpu": ["ok", "software-adapter", "ok"]}, idle_exit_s=0.3)
        assert self._detect(env) == ANSWER
        assert env.procs[0].wait(timeout=10) == th.IDLE_EXIT_CODE
        assert self._detect(env) == ANSWER
        assert env.backends() == [("cuda:0", "webgpu", True), ("cuda:0", "webgpu", False), ("cpu", "cpu", False)]
        assert env.pool.backend_of("NVIDIA", "cuda:0") == "cpu"
        clock.advance(th.GPU_RETRY_BASE_S + 1)
        assert self._detect(env) == ANSWER
        assert env.backends()[-1] == ("cuda:0", "webgpu", False)
        assert env.pool.backend_of("NVIDIA", "cuda:0") == "webgpu"
        assert any("couldn't start its GPU session while starting up" in m for m in warnings_in(loguru_caplog))
        (details,) = _bug_report_details(loguru_caplog)
        assert "came up on the CPU" in details["error"] and "software renderer" in details["error"]


class TestCpuFallbackOnTheWorkerRow:
    """A GPU worker's text detection read on the CPU says so on the worker's row, as its other CPU fallbacks do."""

    @pytest.mark.parametrize(
        ("gpu", "modes", "requests", "reason"),
        [
            (
                "NVIDIA",
                {"webgpu": ["crash-on-request", "ok"]},
                1,
                "the GPU crashed (exit code 9) while reading credits",
            ),
            ("NVIDIA", {"webgpu": ["bad-ready", "ok"]}, 2, "the GPU gave an unreadable answer while starting up"),
            ("NVIDIA", {"webgpu": "selftest-cpu"}, 2, "failed its accuracy check"),  # the verdict, every request
            ("APPLE", {"webgpu": "selftest-cpu"}, 2, "failed its accuracy check"),
        ],
        ids=["request-failed", "start-failed-then-cool-down", "boxes-differ", "boxes-differ-on-a-mac"],
    )
    def test_a_gpu_workers_request_read_on_the_cpu_is_reported(self, envs, gpu, modes, requests, reason):
        kept = th.CREDITS_KEPT_ON_CPU_PREFIX if reason == "failed its accuracy check" else None
        env = envs(modes=modes)
        reported: list[str] = []
        device = "cuda:0" if gpu == "NVIDIA" else "videotoolbox"
        for _ in range(requests):
            assert env.pool.detect_boxes(PLANES, gpu=gpu, gpu_device_path=device, on_cpu=reported.append) == ANSWER
        assert len(reported) == requests
        assert all(r.startswith("Credits read on the CPU") and reason in r for r in reported)
        # A standing verdict says "until restart"; a failure that is retried (crash, cool-down) must not.
        assert all(
            r.startswith(f"{kept}: ") if kept else not r.startswith(th.CREDITS_KEPT_ON_CPU_PREFIX) for r in reported
        )

    def test_a_gpu_the_app_cant_use_for_credits_doesnt_promise_that_a_restart_helps(self, envs):
        env = envs()
        reported: list[str] = []
        for _ in range(2):
            env.pool.detect_boxes(PLANES, gpu="ARM", gpu_device_path="/dev/dri/renderD128", on_cpu=reported.append)
        assert reported == [th.CREDITS_GPU_UNSUPPORTED] * 2
        assert th.CREDITS_GPU_UNSUPPORTED == (
            "Credits read on the CPU: this app can't read credits on this type of GPU. Previews still use the GPU."
        )

    def test_a_gpu_with_software_vulkan_is_reported_as_kept_on_the_cpu(self, envs):
        env = envs(vulkan=SOFTWARE)
        reported: list[str] = []
        env.pool.detect_boxes(PLANES, gpu="INTEL", gpu_device_path="/dev/dri/renderD128", on_cpu=reported.append)
        assert len(reported) == 1
        assert reported[0].startswith(f"{th.CREDITS_KEPT_ON_CPU_PREFIX}: Vulkan reports no hardware GPU")

    def test_an_unfinished_vulkan_check_sends_only_that_request_to_the_cpu(self, envs):
        env = envs(vulkan=UNANSWERED)
        reported: list[str] = []
        ask = {"gpu": "INTEL", "gpu_device_path": "/dev/dri/renderD128", "on_cpu": reported.append}
        assert env.pool.detect_boxes(PLANES, **ask) == ANSWER
        assert reported == [th.CREDITS_VULKAN_UNKNOWN]
        assert env.gpu_starts() == []

        env.pool._vulkan_info = lambda: HARDWARE
        assert env.pool.detect_boxes(PLANES, **ask) == ANSWER
        assert len(reported) == 1
        assert len(env.gpu_starts()) == 1

    def test_a_slow_vulkan_probe_does_not_hold_up_the_devices_other_workers(self, envs):
        env = envs()
        answered: list = []

        def probe():
            env.pool._vulkan_info = lambda: HARDWARE  # the other worker's own probe answers at once
            other = Concurrent(lambda: env.pool.detect_boxes(PLANES, **INTEL))
            answered.append(other.join())
            return HARDWARE

        env.pool._vulkan_info = probe
        env.pool.detect_boxes(PLANES, **INTEL)
        assert answered == [([ANSWER], [])]

    def test_a_request_read_on_the_gpu_or_by_a_cpu_worker_reports_nothing(self, envs):
        env = envs()
        reported: list[str] = []
        assert env.pool.detect_boxes(PLANES, gpu="NVIDIA", gpu_device_path="cuda:0", on_cpu=reported.append) == ANSWER
        assert env.pool.detect_boxes(PLANES, gpu=None, gpu_device_path=None, on_cpu=reported.append) == ANSWER
        assert reported == []


class TestFallback:
    def test_a_failing_cpu_helper_is_unavailable_and_the_next_call_starts_a_new_one(self, envs):
        env = envs(modes={"cpu": "crash-on-request"})
        with pytest.raises(th.TextDetUnavailableError, match="Text detection failed"):
            env.pool.detect_boxes(PLANES, gpu=None, gpu_device_path=None)
        env.modes["cpu"] = "ok"
        assert env.pool.detect_boxes(PLANES, gpu=None, gpu_device_path=None) == ANSWER
        assert env.backends() == [("cpu", "cpu", False), ("cpu", "cpu", False)]

    def test_a_cpu_helper_that_went_idle_is_started_again(self, envs, loguru_caplog):
        env = envs(idle_exit_s=0.3)
        assert env.pool.detect_boxes(PLANES, gpu=None, gpu_device_path=None) == ANSWER
        assert env.procs[0].wait(timeout=10) == th.IDLE_EXIT_CODE
        assert env.pool.detect_boxes(PLANES, gpu=None, gpu_device_path=None) == ANSWER
        assert env.backends() == [("cpu", "cpu", False), ("cpu", "cpu", False)]
        assert not [r for r in loguru_caplog.records if r.levelname == "WARNING"]

    def test_a_cpu_helper_that_exits_between_requests_is_started_again(self, envs):
        env = envs(modes={"cpu": "crash-after-reply"})
        for _ in range(2):
            assert env.pool.detect_boxes(PLANES, gpu=None, gpu_device_path=None) == ANSWER
            env.procs[-1].wait(timeout=10)
        assert env.backends() == [("cpu", "cpu", False), ("cpu", "cpu", False)]

    def test_an_idle_exit_as_a_request_arrives_starts_the_helper_again_on_the_gpu(self, envs, loguru_caplog):
        env = envs(modes={"webgpu": ["idle-exit-on-request", "ok"]})
        assert env.pool.detect_boxes(PLANES, gpu="NVIDIA", gpu_device_path="cuda:0") == ANSWER
        assert env.procs[0].wait(timeout=10) == th.IDLE_EXIT_CODE
        assert env.backends() == [("cuda:0", "webgpu", True), ("cuda:0", "webgpu", False)]
        assert not [r for r in loguru_caplog.records if r.levelname == "WARNING"]

    def test_a_helper_still_leaving_on_its_idle_timer_is_not_taken_for_a_crash(self, envs, loguru_caplog):
        env = envs(modes={"webgpu": ["idle-exit-slow-shutdown", "ok"]})
        assert env.pool.detect_boxes(PLANES, gpu="NVIDIA", gpu_device_path="cuda:0") == ANSWER
        assert env.procs[0].wait(timeout=10) == th.IDLE_EXIT_CODE
        assert env.backends() == [("cuda:0", "webgpu", True), ("cuda:0", "webgpu", False)]
        assert env.pool.backend_of("NVIDIA", "cuda:0") == "webgpu"
        assert not [r for r in loguru_caplog.records if r.levelname == "WARNING"]

    @pytest.mark.parametrize(("gpu", "device"), [(None, None), ("NVIDIA", "cuda:0")], ids=["cpu", "gpu"])
    def test_a_helper_that_left_on_its_idle_timer_is_reaped_without_another_request(self, envs, gpu, device):
        # Its device may get no credit text to look for again for hours; until something reaps it, the helper
        # sits in the container's process list as <defunct>. The test never waits on it, so only the app can.
        env = envs(idle_exit_s=0.3)
        assert env.pool.detect_boxes(PLANES, gpu=gpu, gpu_device_path=device) == ANSWER
        proc = env.procs[0]
        wait_for(lambda: proc.returncode is not None, what="the app to reap the idle helper")
        assert proc.returncode == th.IDLE_EXIT_CODE
        assert not Path(f"/proc/{proc.pid}").exists()

    def test_a_helper_close_to_its_idle_exit_is_replaced_before_a_request(self, envs):
        env = envs()
        assert env.pool.detect_boxes(PLANES, gpu="NVIDIA", gpu_device_path="cuda:0") == ANSWER
        helper = env.pool._helpers["cuda:0"]
        helper.last_used -= th.IDLE_EXIT_S
        assert env.pool.detect_boxes(PLANES, gpu="NVIDIA", gpu_device_path="cuda:0") == ANSWER
        assert env.backends() == [("cuda:0", "webgpu", True), ("cuda:0", "webgpu", False)]
        assert env.procs[0].wait(timeout=10) is not None

    def test_a_helper_whose_pipe_outlives_the_kill_never_blocks_the_worker(self, envs, monkeypatch, tmp_path):
        pid_file = tmp_path / "holder.pid"
        monkeypatch.setenv("FAKE_HOLDER_PID_FILE", str(pid_file))
        env = envs(modes={"cpu": "hold-stdin"}, request_timeout_s=0.5)
        big = np.zeros((20, 180, 320), np.uint8)  # more than a pipe buffer: the write blocks
        started = time.monotonic()
        try:
            with pytest.raises(th.TextDetUnavailableError, match="didn't read a request"):
                env.pool.detect_boxes(big, gpu=None, gpu_device_path=None)
            assert time.monotonic() - started < 0.5 + th.KILL_WAIT_S + th.EXIT_CODE_WAIT_S + 3
            assert env.procs[0].poll() is not None
        finally:
            if pid_file.exists():
                os.kill(int(pid_file.read_text()), signal.SIGKILL)

    def test_a_hung_helper_is_killed_with_everything_it_started(self, envs, monkeypatch, tmp_path):
        # A driver or runtime can leave worker processes of its own under the helper. The helper runs in its own
        # session and its whole process group is killed; killing only the helper would leave those running.
        pid_file = tmp_path / "child.pid"
        monkeypatch.setenv("FAKE_CHILD_PID_FILE", str(pid_file))
        monkeypatch.setattr(th, "EXIT_CODE_WAIT_S", 0.5)
        env = envs(modes={"cpu": "hang-with-child"}, request_timeout_s=0.5)
        try:
            with pytest.raises(th.TextDetUnavailableError, match="no answer within"):
                env.pool.detect_boxes(PLANES, gpu=None, gpu_device_path=None)
            child = int(pid_file.read_text())
            wait_for(lambda: not is_running(child), what="the helper's child to be killed")
            assert env.started[0]["start_new_session"] is True  # what gives the helper a group of its own
        finally:
            if pid_file.exists() and is_running(int(pid_file.read_text())):
                os.kill(int(pid_file.read_text()), signal.SIGKILL)

    def test_an_idle_exit_starts_the_helper_again_without_a_new_self_test(self, envs, loguru_caplog):
        env = envs(idle_exit_s=0.3)
        assert env.pool.detect_boxes(PLANES, gpu="NVIDIA", gpu_device_path="cuda:0") == ANSWER
        assert env.procs[0].wait(timeout=10) == th.IDLE_EXIT_CODE
        assert env.pool.detect_boxes(PLANES, gpu="NVIDIA", gpu_device_path="cuda:0") == ANSWER
        assert env.backends() == [("cuda:0", "webgpu", True), ("cuda:0", "webgpu", False)]
        assert not [r for r in loguru_caplog.records if r.levelname == "WARNING"]


NVIDIA = {"gpu": "NVIDIA", "gpu_device_path": "cuda:0"}
INTEL = {"gpu": "INTEL", "gpu_device_path": "/dev/dri/renderD128"}


class TestOneHelperPerGpuWorker:
    """Workers of one GPU that read at the same time each get a helper of their own; where another has no room, they
    take turns with the ones there are."""

    SHARES = "take turns with 1 text reader:"

    @staticmethod
    def _busy(env, release, *, device=NVIDIA, told=None):
        """A GPU whose first helper has answered before, and is now held on a request; returns that request."""
        release()
        assert env.pool.detect_boxes(PLANES, **device) == ANSWER
        release.hold_again()
        request = Concurrent(
            lambda: env.pool.detect_boxes(PLANES, **device, on_cpu=None if told is None else told.append)
        )
        wait_for(lambda: not env.pool._gpus[device["gpu_device_path"]].slots.idle)
        return request

    @pytest.mark.parametrize("device", [NVIDIA, INTEL], ids=["nvidia", "intel"])
    def test_each_worker_reading_at_the_same_time_gets_its_own(self, envs, device):
        env = envs(modes={"webgpu": "slow"})
        results = run_concurrently(lambda: env.pool.detect_boxes(PLANES, **device), threads=3, each=5)
        assert results == ([ANSWER] * 15, [])
        key = device["gpu_device_path"]
        # Only the first checks the GPU's accuracy. All are pinned to that GPU.
        assert env.backends() == [(key, "webgpu", True), (key, "webgpu", False), (key, "webgpu", False)]
        assert {s.pci_bus_id for s in env.specs} == {WORKER_PCI[key]}
        assert len(set(env.pool._gpus[key].slots.keys)) == 3

    def test_workers_taking_turns_use_one(self, envs):
        env = envs()
        for _ in range(6):
            assert env.pool.detect_boxes(PLANES, **NVIDIA) == ANSWER
        assert len(env.gpu_starts()) == 1

    def test_there_are_never_more_than_requests_at_once(self, envs):
        env = envs()
        results, errors = run_concurrently(lambda: env.pool.detect_boxes(PLANES, **NVIDIA), threads=4, each=15)
        assert errors == [] and results == [ANSWER] * 60
        assert 1 <= len(env.gpu_starts()) <= 4
        assert [s.selftest for s in env.specs].count(True) == 1

    def test_the_next_starts_only_after_the_last_answered(self, envs, release):
        # A helper's memory use shows once it has answered: started together, all would find the same memory free.
        env = envs(modes={"webgpu": ["held", "held"]})
        first = self._busy(env, release)
        others = Concurrent(lambda: env.pool.detect_boxes(PLANES, **NVIDIA), threads=3)
        wait_for(lambda: len(env.gpu_starts()) == 2)
        time.sleep(0.3)  # the other two have asked by now
        assert len(env.gpu_starts()) == 2
        release()
        assert (first.join(), others.join()) == (([ANSWER], []), ([ANSWER] * 3, []))

    @pytest.mark.parametrize(
        ("mode", "verdict"), [("selftest-cpu", "cpu"), ("crash-on-request", "cpu"), ("ok", "webgpu")]
    )
    def test_no_second_one_starts_before_the_firsts_first_answer(self, envs, monkeypatch, mode, verdict, clock):
        # selftest-cpu gives the GPU its CPU verdict, and crash-on-request a wait: both hold for the workers waiting.
        env = envs(modes={"webgpu": mode})
        checking, finish = threading.Event(), threading.Event()
        real_start = th._start

        def slow_start(spec, **kwargs):
            if spec.backend == "webgpu":
                checking.set()
                finish.wait(20)
            return real_start(spec, **kwargs)

        monkeypatch.setattr(th, "_start", slow_start)
        requests = Concurrent(lambda: env.pool.detect_boxes(PLANES, **NVIDIA), threads=3)
        assert checking.wait(20)
        time.sleep(0.3)  # the other two are asking for this GPU by now
        assert len(env.pool._gpus["cuda:0"].slots.keys) == 1
        finish.set()
        assert requests.join() == ([ANSWER] * 3, [])
        assert env.backends()[0] == ("cuda:0", "webgpu", True)
        assert env.pool.backend_of("NVIDIA", "cuda:0") == verdict
        if verdict == "cpu":
            assert len(env.gpu_starts()) == 1

    @pytest.mark.parametrize("mode", ["bad-ready", "session-failed", "hang-start"])
    def test_one_that_cant_start_shares_the_others_and_the_gpu_isnt_blamed(
        self, envs, release, loguru_caplog, mode, clock
    ):
        env = envs(modes={"webgpu": ["held", mode, "ok"]}, start_timeout_s=2.0)
        told: list[str] = []
        first = self._busy(env, release, told=told)
        second = Concurrent(lambda: env.pool.detect_boxes(PLANES, **NVIDIA, on_cpu=told.append))
        wait_for(lambda: self.SHARES in loguru_caplog.text)
        release()
        assert (first.join(), second.join()) == (([ANSWER], []), ([ANSWER], []))
        assert (told, env.cpu_starts(), warnings_in(loguru_caplog)) == ([], [], [])
        assert env.pool.backend_of("NVIDIA", "cuda:0") == "webgpu"

    def test_another_is_tried_again_only_after_a_while_and_said_once(self, envs, release, clock, loguru_caplog):
        env = envs(modes={"webgpu": ["held", "bad-ready"]})
        first = self._busy(env, release)
        second = Concurrent(lambda: env.pool.detect_boxes(PLANES, **NVIDIA))
        wait_for(lambda: self.SHARES in loguru_caplog.text)
        release()
        assert (first.join(), second.join()) == (([ANSWER], []), ([ANSWER], []))
        run_concurrently(lambda: env.pool.detect_boxes(PLANES, **NVIDIA), threads=3, each=5)
        assert len(env.gpu_starts()) == 2
        for _ in range(2):  # in steps, so that the one there is stays in use and isn't due its idle exit
            clock.advance(th.EXTRA_HELPER_RETRY_S / 2)
            assert env.pool.detect_boxes(PLANES, **NVIDIA) == ANSWER
        first = self._busy(env, release)
        second = Concurrent(lambda: env.pool.detect_boxes(PLANES, **NVIDIA))
        wait_for(lambda: len(env.gpu_starts()) == 3)
        release()
        assert (first.join(), second.join()) == (([ANSWER], []), ([ANSWER], []))
        said = [r for r in loguru_caplog.records if "take turns" in r.getMessage() and r.levelname == "INFO"]
        assert len(said) == 1

    @pytest.mark.parametrize("device", [NVIDIA, INTEL], ids=["nvidia", "intel"])
    @pytest.mark.parametrize(("reason", "helpers"), [("900 MB of memory is free", 1), (None, 2)], ids=["none", "room"])
    def test_a_gpu_without_room_gets_no_more(self, envs, release, monkeypatch, loguru_caplog, reason, helpers, device):
        env = envs(modes={"webgpu": "held"})
        asked: list = []
        monkeypatch.setattr(th, "no_room_reason", lambda gpu, pci, running: asked.append((gpu, pci, running)) or reason)
        first = self._busy(env, release, device=device)
        assert asked == []  # never for the first one, which has to start whatever is free
        second = Concurrent(lambda: env.pool.detect_boxes(PLANES, **device))
        wait_for(lambda: len(env.gpu_starts()) == 2 or f"{self.SHARES} {reason}" in loguru_caplog.text)
        release()
        assert (first.join(), second.join()) == (([ANSWER], []), ([ANSWER], []))
        assert len(env.gpu_starts()) == helpers
        assert asked == [(device["gpu"], WORKER_PCI[device["gpu_device_path"]], 1)]

    @pytest.mark.parametrize("why", ["no-room", "bad-ready"])
    def test_ones_that_left_on_their_idle_timer_dont_count(self, envs, monkeypatch, loguru_caplog, why):
        # With none running, the next is the GPU's first again: it starts whatever memory is free, and one that can't
        # start is the GPU failing. Counted, each idle key would be tried in turn before the request got to the CPU.
        env = envs(modes={"webgpu": ["slow", "slow", "bad-ready" if why == "bad-ready" else "ok"]}, idle_exit_s=1.0)
        run_concurrently(lambda: env.pool.detect_boxes(PLANES, **NVIDIA), threads=2, each=4)
        assert len(env.procs) == 2
        for proc in env.procs:
            assert proc.wait(timeout=10) == th.IDLE_EXIT_CODE
        monkeypatch.setattr(th, "no_room_reason", lambda gpu, pci, running: "none")
        told: list[str] = []
        assert env.pool.detect_boxes(PLANES, **NVIDIA, on_cpu=told.append) == ANSWER
        assert len(env.gpu_starts()) == 3
        assert len(told) == len(warnings_in(loguru_caplog)) == (1 if why == "bad-ready" else 0)
        assert "take turns" not in loguru_caplog.text

    def test_no_room_beside_ones_that_have_left_since_isnt_the_gpu_failing(self, envs, monkeypatch, loguru_caplog):
        env = envs()
        others = iter([1, 0, 0])  # one beside it when it asks for room, none when it is told there is none, nor after
        monkeypatch.setattr(env.pool, "_gpu_others", lambda device: next(others))
        monkeypatch.setattr(th, "no_room_reason", lambda gpu, pci, running: "none")
        told: list[str] = []
        assert env.pool.detect_boxes(PLANES, **NVIDIA, on_cpu=told.append) == ANSWER
        assert (told, warnings_in(loguru_caplog), len(env.gpu_starts())) == ([], [], 1)

    def test_after_a_failed_request_what_the_others_answer_isnt_used(self, envs, release, clock):
        # A GPU that hung can keep giving the helpers left wrong results without an error (issue #403).
        env = envs(modes={"webgpu": ["held", "crash-on-request", "ok"]})
        told: list[str] = []
        first = self._busy(env, release, told=told)
        assert env.pool.detect_boxes(PLANES, **NVIDIA, on_cpu=told.append) == ANSWER
        assert len(told) == 1 and "crashed" in told[0]
        release()
        assert first.join() == ([ANSWER], [])
        assert len(told) == 2  # its GPU answer was dropped, and the GPU is being waited for: read on the CPU
        assert env.procs[0].wait(timeout=10) is not None
        clock.advance(th.GPU_RETRY_BASE_S)
        assert env.pool.detect_boxes(PLANES, **NVIDIA, on_cpu=told.append) == ANSWER
        assert len(told) == 2 and len(env.gpu_starts()) == 3
        assert env.pool.backend_of("NVIDIA", "cuda:0") == "webgpu"

    def test_a_failed_request_stops_the_idle_ones_and_leaves_one_fewer(self, envs, monkeypatch, clock):
        env = envs(modes={"webgpu": ["slow", "slow", "slow"]})
        run_concurrently(lambda: env.pool.detect_boxes(PLANES, **NVIDIA), threads=2, each=4)
        assert len(env.procs) == 2
        state = env.pool._gpus["cuda:0"]
        next_up = env.pool._helpers[state.slots.idle[-1]]

        def fail(planes, *, read):
            raise th.HelperError("no answer in 60 s", plain="didn't answer")

        monkeypatch.setattr(next_up, "request", fail)
        monkeypatch.setattr(th, "EXIT_CODE_WAIT_S", 0.1)
        # Stopping one on a hung driver can take seconds: the GPU has to be known as failing by then.
        failing_when_stopped: list[bool] = []
        stop = env.pool._stop_helpers
        monkeypatch.setattr(
            env.pool,
            "_stop_helpers",
            lambda helpers: (failing_when_stopped.append(state.on_cpu_now()) if helpers else None, stop(helpers)),
        )
        assert env.pool.detect_boxes(PLANES, **NVIDIA) == ANSWER
        assert state.slots.keys == [] and failing_when_stopped == [True]
        assert all(proc.wait(timeout=10) is not None for proc in env.procs[:2])

        # A GPU too small for two would otherwise fail again as soon as the second is back.
        clock.advance(th.GPU_RETRY_BASE_S)
        run_concurrently(lambda: env.pool.detect_boxes(PLANES, **NVIDIA), threads=2, each=3)
        assert len(env.gpu_starts()) == 3

    def test_workers_try_a_failing_gpu_one_at_a_time(self, envs, clock):
        env = envs(modes={"webgpu": ["ok", "crash-on-request"]})
        assert env.pool.detect_boxes(PLANES, **NVIDIA) == ANSWER
        env.pool._gpus["cuda:0"].failures = 1
        env.pool._helpers["cuda:0"].proc.kill()
        env.pool._helpers["cuda:0"].proc.wait(10)
        env.pool._drop("cuda:0")
        requests = Concurrent(lambda: env.pool.detect_boxes(PLANES, **NVIDIA), threads=4)
        assert requests.join() == ([ANSWER] * 4, [])
        assert len(env.gpu_starts()) == 2  # the first, and one that found the GPU still failing

    def test_failures_at_the_same_moment_count_as_one(self, envs, clock, loguru_caplog):
        env = envs()
        assert env.pool.detect_boxes(PLANES, **NVIDIA) == ANSWER
        for _ in range(3):
            env.pool._gpu_failed("cuda:0", th.HelperError("no answer in 60 s", plain="didn't answer"))
        assert env.pool._gpus["cuda:0"].retry_at == clock() + th.GPU_RETRY_BASE_S
        assert len(warnings_in(loguru_caplog)) == 1

    def test_a_cancelled_job_stops_waiting_for_one(self, envs, release, clock, loguru_caplog):
        env = envs(modes={"webgpu": ["held", "bad-ready"]})
        cancelled = threading.Event()
        first = self._busy(env, release)
        second = Concurrent(lambda: env.pool.detect_boxes(PLANES, **NVIDIA, cancel_check=cancelled.is_set))
        wait_for(lambda: self.SHARES in loguru_caplog.text)  # it waits for the first one's helper now
        cancelled.set()
        results, errors = second.join()
        assert results == [] and [type(e) for e in errors] == [th.TextDetCancelledError]
        release()
        assert first.join() == ([ANSWER], [])

    def test_closing_the_pool_wakes_a_waiting_worker(self, envs, release, monkeypatch, loguru_caplog):
        monkeypatch.setattr(th, "CLOSE_GRACE_S", 0.2)
        env = envs(modes={"webgpu": ["held", "bad-ready"]})
        first = self._busy(env, release)
        second = Concurrent(lambda: env.pool.detect_boxes(PLANES, **NVIDIA))
        wait_for(lambda: self.SHARES in loguru_caplog.text)
        env.pool.close_all()
        for request in (first, second):
            results, errors = request.join()
            assert results == [] and [type(e) for e in errors] == [th.TextDetShuttingDownError]


def test_close_all_kills_a_helper_that_hangs_at_exit(envs, monkeypatch):
    monkeypatch.setattr(th, "CLOSE_GRACE_S", 0.5)
    env = envs(modes={"cpu": "hang-on-exit"})
    env.pool.detect_boxes(PLANES, gpu=None, gpu_device_path=None)
    started = time.monotonic()
    env.pool.close_all()
    assert env.procs[0].poll() is not None and time.monotonic() - started < 10


class TestGpuPinning:
    """Only the helper's environment puts it on a physical GPU."""

    def test_an_nvidia_worker_without_a_known_address_is_not_pinned(self, envs, monkeypatch):
        env = envs()
        monkeypatch.setattr(th, "worker_pci_bus_id", lambda gpu, path: None)
        assert env.pool.detect_boxes(PLANES, gpu="NVIDIA", gpu_device_path="cuda:0") == ANSWER
        started = env.started[0]["env"]
        assert started["VK_DRIVER_FILES"] == NVIDIA_ICD
        assert "DRI_PRIME" not in started
        assert "MESA_VK_DEVICE_SELECT_FORCE_DEFAULT_DEVICE" not in started

    @pytest.mark.parametrize("gpu", ["NVIDIA", "INTEL"])
    def test_an_inherited_selection_never_outranks_this_helpers_pin(self, envs, monkeypatch, gpu):
        env = envs()
        monkeypatch.setenv("MESA_VK_DEVICE_SELECT", "10005:0")  # would send Dawn to llvmpipe
        monkeypatch.setenv("NODEVICE_SELECT", "1")  # would turn the selection layer off entirely
        monkeypatch.setenv("DRI_PRIME", "pci-0000_99_00_0")  # another GPU's tag
        path = "cuda:0" if gpu == "NVIDIA" else "/dev/dri/renderD128"
        assert env.pool.detect_boxes(PLANES, gpu=gpu, gpu_device_path=path) == ANSWER
        started = env.started[0]["env"]
        assert "MESA_VK_DEVICE_SELECT" not in started
        assert "NODEVICE_SELECT" not in started
        assert started["DRI_PRIME"] == f"pci-{WORKER_PCI[path].replace(':', '_').replace('.', '_')}"

    def test_the_cpu_helper_inherits_no_gpu_selection(self, envs, monkeypatch):
        env = envs()
        monkeypatch.setenv("DRI_PRIME", "pci-0000_99_00_0")
        monkeypatch.setenv("MESA_VK_DEVICE_SELECT", "10005:0")
        assert env.pool.detect_boxes(PLANES, gpu=None, gpu_device_path=None) == ANSWER
        assert not [name for name in PIN_ENV if name in env.started[0]["env"]]


class TestCommand:
    """The argv the pool really starts (the fake replaces it everywhere else)."""

    @pytest.mark.parametrize(
        ("gpu", "path", "expected"),
        [
            (None, None, "cpu"),
            (None, "cuda:0", "cpu"),
            ("NVIDIA", "cuda:1", "cuda:1"),
            ("APPLE", None, "APPLE"),
            ("cpu", None, "gpu:cpu"),  # a GPU type or path spelt "cpu" must not share the CPU helper's key
            ("NVIDIA", "cpu", "gpu:cpu"),
            ("NVIDIA", "cpu#2", "gpu:cpu#2"),  # nor one spelt like another CPU helper's
        ],
    )
    def test_device_key(self, gpu, path, expected):
        assert th.device_key(gpu, path) == expected

    def test_a_gpu_helper_is_started_with_its_device_and_the_self_test(self, monkeypatch, tmp_path):
        monkeypatch.setenv(th.MODEL_ENV, str(tmp_path / "m.onnx"))
        monkeypatch.setenv(th.REC_MODEL_ENV, str(tmp_path / "r.onnx"))
        monkeypatch.setenv(th.SCRIPT_DIR_ENV, str(tmp_path))
        spec = th.HelperSpec("cuda:0", "webgpu", "0000:02:00.0", True, {})
        assert th.helper_command(spec) == [
            sys.executable, "-m", th.MODULE, "--backend", "webgpu", "--model", str(tmp_path / "m.onnx"),
            "--rec-model", str(tmp_path / "r.onnx"), "--script-dir", str(tmp_path), "--threads", str(th.THREADS), "--idle-exit-s",
            f"{th.IDLE_EXIT_S:g}", "--pci-bus-id", "0000:02:00.0",
        ]  # fmt: skip

    def test_the_recognition_model_defaults_to_the_images_copy(self, monkeypatch):
        monkeypatch.delenv(th.REC_MODEL_ENV, raising=False)
        assert th.rec_model_path() == "/app/models/latin_PP-OCRv5_rec_mobile.onnx"

    def test_a_restart_without_an_address_asks_for_no_self_test(self, monkeypatch, tmp_path):
        monkeypatch.setenv(th.MODEL_ENV, str(tmp_path / "m.onnx"))
        command = th.helper_command(th.HelperSpec("cpu", "cpu", None, False, {}))
        assert command[3:5] == ["--backend", "cpu"]
        assert "--pci-bus-id" not in command
        assert command[-1] == "--no-selftest"


def test_a_helper_that_goes_idle_on_every_request_is_not_restarted_forever(envs):
    env = envs(modes={"cpu": "idle-exit-on-request"})
    with pytest.raises(th.TextDetUnavailableError, match="went idle twice in a row"):
        env.pool.detect_boxes(PLANES, gpu=None, gpu_device_path=None)
    assert env.backends() == [("cpu", "cpu", False), ("cpu", "cpu", False)]


def test_get_textdet_pool_is_one_pool_for_the_process_closed_at_exit(monkeypatch):
    monkeypatch.setattr(th, "_pool", None)
    registered: list = []
    monkeypatch.setattr(th.atexit, "register", lambda func, *args, **kwargs: registered.append(func))
    on_stop: list = []
    monkeypatch.setattr(th, "on_shutdown", lambda func, *, name=None: on_stop.append((name, func)))
    pool = th.get_textdet_pool()
    assert th.get_textdet_pool() is pool
    assert registered == [pool.close_all]
    assert on_stop == [("text detection helpers", pool.close_all)]
    # The app's pool sizes its CPU helpers by the saved CPU worker count.
    assert pool._cpu_limit is th._cpu_limit and th._cpu_limit_source is None
