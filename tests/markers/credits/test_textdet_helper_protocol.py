"""What crosses the helper's pipe, reading a card, and what the user is told of a device."""

# ruff: noqa: F811 - imported fixtures

from __future__ import annotations

import fcntl
import io
import json
import os
import resource
import subprocess
import sys
import time
from types import SimpleNamespace

import numpy as np
import pytest

from media_preview_generator.markers.credits import textdet_helper as th
from tests.markers.credits.textdet_pool_helpers import (  # noqa: F401 - fixtures
    ANSWER,
    PLANES,
    SOFTWARE,
    UNANSWERED,
    _bug_report_details,
    clock,
    envs,
)
from tests.markers.fakes import warnings_in


def _byte_helper(reply: bytes) -> th._Helper:
    """A real ``_Helper`` over byte streams: ``reply`` is what its process writes."""
    proc = SimpleNamespace(stdout=io.BytesIO(reply), stdin=io.BytesIO(), poll=lambda: None, wait=lambda timeout: 0)
    return th._Helper(proc, io.BytesIO(), 5.0)


class TestProtocol:
    """The wire between helper and parent carries each frame's own boxes, not just how many."""

    PLANES = np.stack([np.zeros((2, 3), np.uint8), np.full((2, 3), 9, np.uint8)])
    BOXES = [((1, 2, 3, 4), (5, 6, 7, 8)), ()]

    def test_the_helper_writes_each_frames_boxes_and_the_parent_reads_them_back(self, monkeypatch):
        request = json.dumps({"id": 1, "frames": 2, "height": 2, "width": 3}).encode()
        read_fd, write_fd = os.pipe()
        os.write(write_fd, request + b"\n" + self.PLANES.tobytes())
        os.close(write_fd)
        stdin = os.fdopen(read_fd, "rb", buffering=0)
        monkeypatch.setattr(th, "sys", SimpleNamespace(stdin=SimpleNamespace(buffer=stdin)))
        answered: list[np.ndarray] = []
        detector = SimpleNamespace(detect=lambda planes: answered.append(planes) or self.BOXES)
        written = io.BytesIO()

        assert th._serve(detector, written, idle_exit_s=5.0) == 0
        assert np.array_equal(answered[0], self.PLANES)
        assert json.loads(written.getvalue()) == {"id": 1, "boxes": [[[1, 2, 3, 4], [5, 6, 7, 8]], []]}

        helper = _byte_helper(written.getvalue())
        assert helper.request(self.PLANES) == self.BOXES
        sent = helper.proc.stdin.getvalue()
        assert json.loads(sent.split(b"\n", 1)[0]) == {"id": 1, "frames": 2, "height": 2, "width": 3}

    def _serve_stdin(self, monkeypatch, read_fd: int, idle_exit_s: float) -> tuple[int, bytes]:
        written = io.BytesIO()
        detector = SimpleNamespace(detect=lambda planes: self.BOXES)
        with os.fdopen(read_fd, "rb", buffering=0) as stdin:
            monkeypatch.setattr(th, "sys", SimpleNamespace(stdin=SimpleNamespace(buffer=stdin)))
            code = th._serve(detector, written, idle_exit_s=idle_exit_s)
        return code, written.getvalue()

    def _serve_bytes(self, monkeypatch, engine, sent: bytes) -> tuple[int, list[dict]]:
        read_fd, write_fd = os.pipe()
        os.write(write_fd, sent)
        os.close(write_fd)
        written = io.BytesIO()
        with os.fdopen(read_fd, "rb") as stdin:
            monkeypatch.setattr(th, "sys", SimpleNamespace(stdin=SimpleNamespace(buffer=stdin)))
            code = th._serve(engine, written, idle_exit_s=5.0)
        return code, [json.loads(line) for line in written.getvalue().splitlines()]

    def test_an_engine_that_raises_answers_an_error_and_keeps_serving(self, monkeypatch):
        outcomes: list = [RuntimeError("the device was lost"), self.BOXES]

        def detect(planes):
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        sent = b"".join(
            json.dumps({"id": n, "frames": 2, "height": 2, "width": 3}).encode() + b"\n" + self.PLANES.tobytes()
            for n in (1, 2)
        )
        code, replies = self._serve_bytes(monkeypatch, SimpleNamespace(detect=detect), sent)

        assert code == 0
        assert replies == [
            {"id": 1, "error": "RuntimeError: the device was lost"},
            {"id": 2, "boxes": [[[1, 2, 3, 4], [5, 6, 7, 8]], []]},
        ]

    def test_a_request_cut_short_ends_the_helper_without_an_answer(self, monkeypatch):
        header = json.dumps({"id": 1, "frames": 2, "height": 2, "width": 3}).encode() + b"\n"
        engine = SimpleNamespace(detect=lambda planes: pytest.fail("served half a request"))

        assert self._serve_bytes(monkeypatch, engine, header + self.PLANES.tobytes()[:5]) == (0, [])

    def test_the_helper_serves_a_stdin_numbered_past_1024_when_many_files_are_open(self, monkeypatch):
        # select() can't watch a descriptor at or above FD_SETSIZE (1024) and raises ValueError instead.
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        if soft <= 1100:
            if hard != resource.RLIM_INFINITY and hard <= 1100:
                pytest.skip("the open-file limit is too low to number a descriptor past 1024")
            resource.setrlimit(
                resource.RLIMIT_NOFILE, (4096 if hard == resource.RLIM_INFINITY else min(hard, 4096), hard)
            )
        try:
            request = json.dumps({"id": 1, "frames": 2, "height": 2, "width": 3}).encode()
            read_fd, write_fd = os.pipe()
            os.write(write_fd, request + b"\n" + self.PLANES.tobytes())
            os.close(write_fd)
            high_fd = fcntl.fcntl(read_fd, fcntl.F_DUPFD, 1024)
            os.close(read_fd)

            code, written = self._serve_stdin(monkeypatch, high_fd, idle_exit_s=5.0)
        finally:
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))

        assert high_fd >= 1024
        assert code == 0
        assert json.loads(written) == {"id": 1, "boxes": [[[1, 2, 3, 4], [5, 6, 7, 8]], []]}

    def test_the_helper_exits_idle_when_no_request_arrives_in_time(self, monkeypatch):
        read_fd, write_fd = os.pipe()
        try:
            started = time.monotonic()
            code, written = self._serve_stdin(monkeypatch, read_fd, idle_exit_s=0.2)
            waited = time.monotonic() - started
        finally:
            os.close(write_fd)

        assert code == th.IDLE_EXIT_CODE
        assert written == b""
        assert 0.15 <= waited < 5.0

    def test_a_hung_helper_stops_when_the_app_is_killed(self):
        # Stuck in the GPU driver it never sees its stdin close, and a Mac node has no container whose end stops it.
        helper = (
            "import time\n"
            f"import {th.MODULE} as th\n"
            "th.PARENT_CHECK_S = 0.1\n"
            "def hang(*_):\n"
            "    print('hung', flush=True)\n"
            "    time.sleep(60)\n"
            "th._start_detector = hang\n"
            "th.main([])\n"
        )
        app = "import subprocess, sys; subprocess.run([sys.executable, '-c', sys.argv[1]], start_new_session=True)"
        proc = subprocess.Popen(
            [sys.executable, "-c", app, helper], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0
        )
        assert b"hung\n" in proc.stdout  # reads up to that line: ONNX Runtime may print a warning of its own first
        proc.kill()
        proc.communicate(timeout=20)  # its output ends only when the helper, which shares it, is gone too

    def test_the_helper_exits_0_when_the_parent_closes_stdin(self, monkeypatch):
        read_fd, write_fd = os.pipe()
        os.close(write_fd)

        code, written = self._serve_stdin(monkeypatch, read_fd, idle_exit_s=5.0)

        assert code == 0
        assert written == b""

    @pytest.mark.parametrize(
        ("boxes", "why"),
        [
            ([2, 0], "counts, as helpers before positions answered"),
            ([[[1, 2, 3]], []], "three numbers in a box"),
            ([[["left", 2, 3, 4]], []], "a corner that isn't a number"),
            ([[1, 2, 3, 4], []], "one frame's boxes flattened into the frame's own list"),
        ],
    )
    def test_an_answer_that_is_not_four_numbers_per_box_is_refused(self, boxes, why):
        # Taken as rows, any of these would reach the roll rule as a frame whose boxes it can't read; the request fails
        # instead, which moves the device to the CPU helper (a GPU) or fails the run (the CPU helper).
        helper = _byte_helper(json.dumps({"id": 1, "boxes": boxes}).encode() + b"\n")
        with pytest.raises(th.HelperError, match="bad answer"):
            helper.request(self.PLANES)

    def test_an_answer_for_the_wrong_number_of_frames_is_refused(self):
        helper = _byte_helper(json.dumps({"id": 1, "boxes": [[]]}).encode() + b"\n")
        with pytest.raises(th.HelperError, match="bad answer"):
            helper.request(self.PLANES)


class TestReadingACard:
    """``read_text``: a card at a credits start is read by the same helper, on the same device, with the same
    fallback, as its boxes are found."""

    def test_a_gpu_workers_card_is_read_by_its_gpu_helper(self, envs):
        env = envs()
        assert env.pool.read_text(PLANES, gpu="NVIDIA", gpu_device_path="cuda:0") == [
            ["0 boxes read on webgpu"],
            ["9 boxes read on webgpu"],
        ]
        # The same helper serves the boxes afterwards: one GPU helper, started once, with its self-test.
        assert env.pool.detect_boxes(PLANES, gpu="NVIDIA", gpu_device_path="cuda:0") == ANSWER
        assert env.backends() == [("cuda:0", "webgpu", True)]

    def test_a_cpu_workers_card_is_read_by_a_cpu_helper(self, envs):
        env = envs()
        assert env.pool.read_text(PLANES, gpu=None, gpu_device_path=None) == [
            ["0 boxes read on cpu"],
            ["9 boxes read on cpu"],
        ]
        assert env.backends() == [("cpu", "cpu", False)]

    def test_a_failing_gpu_helper_hands_the_read_to_the_cpu_and_says_so(self, envs, clock):
        env = envs(modes={"webgpu": "crash-on-request"})
        reasons = []
        text = env.pool.read_text(PLANES, gpu="NVIDIA", gpu_device_path="cuda:0", on_cpu=reasons.append)
        assert text == [["0 boxes read on cpu"], ["9 boxes read on cpu"]]
        assert len(reasons) == 1
        assert reasons[0].startswith("Credits read on the CPU: the GPU crashed")
        assert "(None)" not in reasons[0]
        assert env.pool.backend_of("NVIDIA", "cuda:0") == "cpu"  # waiting out the back-off, as for boxes

    def test_a_gpu_that_fails_its_self_test_has_its_card_reads_done_on_the_cpu_for_good(self, envs):
        env = envs(modes={"webgpu": "selftest-cpu"})
        assert env.pool.read_text(PLANES, gpu="NVIDIA", gpu_device_path="cuda:0")[1] == ["9 boxes read on cpu"]
        assert env.pool.backend_of("NVIDIA", "cuda:0") == "cpu"

    @pytest.mark.parametrize(
        "reply",
        [
            {"text": [["a"]]},  # one frame's text for two frames
            {"text": [["a"], [1]]},  # a line that isn't a string
            {"text": [["a"], "b"]},  # a frame's text that isn't a list
            {"boxes": [[], []]},  # boxes for a read
            {"error": "boom"},
        ],
    )
    def test_a_read_answered_with_anything_but_each_frames_lines_is_a_bad_answer(self, reply):
        helper = _byte_helper(json.dumps({"id": 1, **reply}).encode() + b"\n")
        with pytest.raises(th.HelperError, match="bad answer"):
            helper.request(PLANES, read=True)

    def test_a_read_request_says_so_in_its_header(self):
        helper = _byte_helper(json.dumps({"id": 1, "text": [[], ["A LINE."]]}).encode() + b"\n")
        assert helper.request(PLANES, read=True) == [[], ["A LINE."]]
        header = json.loads(helper.proc.stdin.getvalue().split(b"\n", 1)[0])
        assert header == {"id": 1, "frames": 2, "height": 180, "width": 320, "read": True}


def test_the_helper_process_serves_a_read_request_with_its_words(monkeypatch):
    class Engine:
        def detect(self, planes):
            raise AssertionError("a read asks for words, not boxes")

        def read(self, planes):
            return [[f"{planes.shape[1]}x{planes.shape[2]}"] for _ in planes]

    header = json.dumps({"id": 7, "frames": 2, "height": 4, "width": 6, "read": True}).encode() + b"\n"
    stdin_r, stdin_w = os.pipe()
    os.write(stdin_w, header + bytes(2 * 4 * 6))
    os.close(stdin_w)
    monkeypatch.setattr(th.sys, "stdin", SimpleNamespace(buffer=os.fdopen(stdin_r, "rb")))
    out = io.BytesIO()
    assert th._serve(Engine(), out, 5.0) == 0
    assert json.loads(out.getvalue()) == {"id": 7, "text": [["4x6"], ["4x6"]]}


def _debugs_in(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelname == "DEBUG"]


class TestWhatTheUserSees:
    """The plain-English reasons, hints and the public read of a device's self-test verdict."""

    def test_a_crashed_gpu_helper_is_reported_in_plain_words_with_the_technical_text_at_info(self, envs, loguru_caplog):
        env = envs(modes={"webgpu": "crash-on-request"})
        reasons: list[str] = []
        assert env.pool.detect_boxes(PLANES, gpu="NVIDIA", gpu_device_path="cuda:0", on_cpu=reasons.append) == ANSWER
        assert reasons == [
            "Credits read on the CPU: the GPU crashed (exit code 9) while reading credits. It's tried again shortly."
        ]
        (warning,) = warnings_in(loguru_caplog)
        assert "(None)" not in warning and "exited" not in warning
        assert 'check the host\'s kernel log for "GPU HANG"' in warning
        assert "the GPU is tried again in 5 s" in warning
        # What a bug report needs is at INFO, so it is in the log a user attaches without debug logging.
        (details,) = _bug_report_details(loguru_caplog)
        assert details["device"] == "cuda:0"
        assert details["failed"] == "crashed (exit code 9) while reading credits"
        assert details["error"].startswith("the helper exited (9)")
        assert {"vulkan", "kernel", "onnxruntime", "webgpu_ep"} <= details.keys()
        assert "intel_guc" not in details  # not an Intel render node

    @pytest.mark.parametrize("guc", [False, True])
    def test_an_intel_gpus_details_say_whether_it_runs_with_guc(self, envs, monkeypatch, loguru_caplog, guc):
        monkeypatch.setattr(
            th, "drm_pci_bus_id", lambda node: "0000:00:02.0" if node == "/dev/dri/renderD128" else None
        )
        env = envs(modes={"webgpu": "crash-on-request"})
        monkeypatch.setattr(th, "i915_guc_submission", lambda pci: guc if pci == "0000:00:02.0" else None)
        env.pool.detect_boxes(PLANES, gpu="INTEL", gpu_device_path="/dev/dri/renderD128")
        (details,) = _bug_report_details(loguru_caplog)
        assert details["device"] == "/dev/dri/renderD128"
        assert details["intel_guc"] is guc

    def test_only_the_first_failure_in_a_row_logs_the_details_the_rest_go_to_debug(self, envs, clock, loguru_caplog):
        env = envs(modes={"webgpu": "crash-on-request"})
        env.pool.detect_boxes(PLANES, gpu="NVIDIA", gpu_device_path="cuda:0")
        clock.advance(th.GPU_RETRY_BASE_S + 1)
        env.pool.detect_boxes(PLANES, gpu="NVIDIA", gpu_device_path="cuda:0")
        assert len(_bug_report_details(loguru_caplog)) == 1
        assert "Credit text GPU error on cuda:0: the helper exited (9)" in _debugs_in(loguru_caplog)

    def test_a_helper_killed_by_a_signal_names_the_signal(self):
        assert th._exit_plain(-9) == "crashed (killed by SIGKILL)"
        assert th._exit_plain(-999) == "crashed (killed by 999)"
        assert th._exit_plain(3) == "crashed (exit code 3)"
        assert th._exit_plain(0) == "exited"
        assert th._exit_plain(None) == "stopped answering"

    def test_a_helper_that_ends_its_output_just_before_it_is_reaped_still_gets_its_exit_code(self, tmp_path):
        # The race behind #403's "(None)": the output ends while poll() still says the process runs.
        proc = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.exit(9)"], stdin=subprocess.PIPE, stdout=subprocess.PIPE
        )
        proc.poll = lambda: None
        with open(tmp_path / "stderr", "w+b") as stderr:
            helper = th._Helper(proc, stderr, 5.0)
            with pytest.raises(th.HelperError) as caught:
                helper.read_message(5.0)
        assert caught.value.plain == "crashed (exit code 9)"
        assert str(caught.value).startswith("the helper exited (9)")
        assert caught.value.waited_for_exit

    def test_a_helper_that_exited_between_requests_is_named_plainly(self, envs):
        env = envs(modes={"webgpu": ["crash-after-reply", "ok"]})
        reasons: list[str] = []
        assert env.pool.detect_boxes(PLANES, gpu="NVIDIA", gpu_device_path="cuda:0", on_cpu=reasons.append) == ANSWER
        assert env.procs[0].wait(timeout=10) is not None
        assert env.pool.detect_boxes(PLANES, gpu="NVIDIA", gpu_device_path="cuda:0", on_cpu=reasons.append) == ANSWER
        assert len(reasons) == 1 and "the GPU crashed (exit code" in reasons[0], reasons

    def test_a_helper_that_cant_be_spawned_gets_no_driver_hint(self, loguru_caplog):
        pool = th.TextDetectorPool(cpu_limit=lambda: 1, vulkan_info=lambda: None)
        pool._gpu_failed("cuda:0", th.HelperStartError("couldn't start: [Errno 2] no python", plain=th.NOT_SPAWNED))
        (warning,) = warnings_in(loguru_caplog)
        assert "couldn't be started while starting up" in warning and "GPU HANG" not in warning
        pool._gpu_failed("cuda:1", th.HelperError("the helper exited (-6)", plain="crashed (killed by SIGABRT)"))
        assert 'kernel log for "GPU HANG"' in warnings_in(loguru_caplog)[-1]

    def test_secrets_in_a_helpers_error_are_masked_in_the_bug_report_line(self, loguru_caplog):
        pool = th.TextDetectorPool(cpu_limit=lambda: 1, vulkan_info=lambda: None)
        pool._gpu_failed("cuda:0", th.HelperError("the helper exited (1): X-Plex-Token=abcdef123456", plain="x"))
        (details,) = _bug_report_details(loguru_caplog)
        assert "abcdef123456" not in details["error"]

    def test_a_gpu_that_returns_nothing_where_the_cpu_found_text_points_to_the_driver(self, envs, loguru_caplog):
        env = envs(modes={"webgpu": "selftest-blank"})
        reasons: list[str] = []
        assert env.pool.detect_boxes(PLANES, gpu="NVIDIA", gpu_device_path="cuda:0", on_cpu=reasons.append) == ANSWER
        assert reasons == [
            "Credits read on the CPU until restart: this GPU failed its accuracy check. Previews still use the GPU."
        ]
        (warning,) = warnings_in(loguru_caplog)
        assert "read on the CPU until the app restarts" in warning
        assert "the GPU got 2 of 31 test pictures wrong (it found no text in both)" in warning
        assert 'for "GPU HANG"' in warning and "Previews still use the GPU." in warning
        (details,) = _bug_report_details(loguru_caplog)
        assert details["device"] == "cuda:0" and details["selftest"]["wrong"] == 2
        assert details["selftest"]["examples"]
        assert env.pool.credits_on_cpu() == [
            {
                "key": "cuda:0",
                "reason": "the GPU got 2 of 31 test pictures wrong (it found no text in both)",
                "driver_suspect": True,
                "selftest": {
                    "gpu_ms": 9.0,
                    "cpu_ms": 18.0,
                    "ratio": 0.5,
                    "same_boxes": False,
                    "pictures": 31,
                    "wrong": 2,
                    "blank": 2,
                    "examples": [{"size": "320x180", "frame": 0, "gpu": "()", "cpu": "((40, 30, 120, 44),)"}],
                },
            }
        ]

    def test_a_mac_gets_no_linux_kernel_log_hint(self, envs, monkeypatch, loguru_caplog):
        monkeypatch.setattr(th, "_HAS_LINUX_KERNEL_LOG", False)
        env = envs(modes={"webgpu": "selftest-blank"})
        env.pool.detect_boxes(PLANES, gpu="APPLE", gpu_device_path="videotoolbox")
        env.pool._gpu_failed("videotoolbox", th.HelperError("the helper exited (-6)", plain="crashed"))
        verdict, failure = warnings_in(loguru_caplog)
        assert "read on the CPU until the app restarts" in verdict and "the GPU crashed" in failure
        assert "kernel log" not in verdict + failure

    def test_a_gpu_that_finds_other_boxes_gets_the_wrong_place_hint_not_the_driver_one(self, envs, loguru_caplog):
        env = envs(modes={"webgpu": "selftest-cpu"})
        env.pool.detect_boxes(PLANES, gpu="NVIDIA", gpu_device_path="cuda:0")
        (warning,) = warnings_in(loguru_caplog)
        assert "GPU HANG" not in warning
        assert "could put credits markers in the wrong place" in warning
        (device,) = env.pool.credits_on_cpu()
        assert (device["key"], device["driver_suspect"]) == ("cuda:0", False)

    def test_only_a_self_test_verdict_is_listed(self, envs):
        env = envs(modes={"webgpu": "software-adapter"})
        env.pool.detect_boxes(PLANES, gpu="NVIDIA", gpu_device_path="cuda:0")
        env.pool.detect_boxes(PLANES, gpu="ARM", gpu_device_path="/dev/dri/renderD128")
        assert env.pool.backend_of("NVIDIA", "cuda:0") == "cpu"
        assert env.pool.credits_on_cpu() == []

    def test_the_module_function_reads_the_pool_without_creating_one(self, monkeypatch):
        monkeypatch.setattr(th, "_pool", None)
        assert th.credits_on_cpu_devices() == []
        assert th._pool is None
        monkeypatch.setattr(th, "_pool", SimpleNamespace(credits_on_cpu=lambda: [{"key": "cuda:0"}]))
        assert th.credits_on_cpu_devices() == [{"key": "cuda:0"}]


class TestDeviceStatusForTheBundle:
    def test_follows_a_device_from_the_gpu_to_the_cpu_and_back(self, envs, clock, monkeypatch):
        env = envs(modes={"webgpu": ["ok", "crash-on-request", "ok"]}, idle_exit_s=0.3)
        key = "cuda:0"
        monkeypatch.setattr(th, "_pool", env.pool)
        on_gpu = [{"key": key, "backend": "webgpu", "reason": ""}]

        env.pool.detect_boxes(PLANES, gpu="NVIDIA", gpu_device_path=key)
        assert env.pool.device_status() == on_gpu
        assert th.credits_text_devices() == on_gpu

        assert env.procs[0].wait(timeout=10) == th.IDLE_EXIT_CODE  # the next start gets the crashing mode
        env.pool.detect_boxes(PLANES, gpu="NVIDIA", gpu_device_path=key)
        reason = "the GPU crashed (exit code 9) while reading credits. It's tried again shortly."
        assert env.pool.device_status() == [{"key": key, "backend": "cpu", "reason": reason}]

        clock.advance(th.GPU_RETRY_BASE_S + 1)
        assert env.pool.device_status() == on_gpu  # the back-off is over: no stale reason

    def test_a_device_whose_vulkan_check_gave_no_answer_is_untested(self, envs):
        env = envs(vulkan=UNANSWERED)
        env.pool.detect_boxes(PLANES, gpu="NVIDIA", gpu_device_path="cuda:0")
        assert env.pool.device_status() == [{"key": "cuda:0", "backend": "untested", "reason": ""}]

    def test_lists_backend_and_reason_per_device(self, envs):
        env = envs(vulkan=SOFTWARE)
        env.pool.detect_boxes(PLANES, gpu="INTEL", gpu_device_path="/dev/dri/renderD128")
        assert env.pool.device_status() == [
            {"key": "/dev/dri/renderD128", "backend": "cpu", "reason": "Vulkan reports no hardware GPU"}
        ]

    def test_the_module_function_reads_the_pool_without_creating_one(self, monkeypatch):
        monkeypatch.setattr(th, "_pool", None)
        assert th.credits_text_devices() == []
        assert th._pool is None
