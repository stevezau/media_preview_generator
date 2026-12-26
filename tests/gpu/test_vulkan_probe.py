"""A Vulkan probe FFmpeg never answered is no verdict: it is tried again, and nothing calls it a driver fault."""

from __future__ import annotations

import subprocess
import sys
import threading
from unittest.mock import patch

import pytest
from loguru import logger

from media_preview_generator.gpu import vulkan_check as vc
from media_preview_generator.gpu import vulkan_probe as vp
from media_preview_generator.gpu.vulkan_check import get_vulkan_checks as real_get_vulkan_checks
from media_preview_generator.subprocesses import bounded_process

INTEL_DEVICE = "Intel(R) Iris(R) Xe Graphics (RPL-P) (integrated) (0xa7a0)"
INTEL = {"type": "INTEL", "name": "Iris Xe", "device": "/dev/dri/renderD128", "status": "ok"}
NVIDIA = {"type": "NVIDIA", "name": "RTX 3060", "device": "cuda:0", "status": "ok"}
HWACCELS = "Hardware acceleration methods:\nvaapi\nvulkan\n"


class FakeFFmpeg:
    """Stands in for ``subprocess.run``: ``hwaccels`` and ``init`` are each an exception to raise or a result."""

    def __init__(self):
        self.hwaccels = self.done(stdout=HWACCELS)
        self.init = self.done(stderr=f"[Vulkan @ 0x1] Device 0 selected: {INTEL_DEVICE}\n")
        self.calls: list[str] = []

    @staticmethod
    def done(returncode=0, stdout="", stderr=""):
        return subprocess.CompletedProcess(["ffmpeg"], returncode, stdout, stderr)

    def __call__(self, cmd, **kwargs):
        kind = "hwaccels" if "-hwaccels" in cmd else "init"
        self.calls.append(kind)
        answer = getattr(self, kind)
        if answer == "timeout":
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture
def ffmpeg(monkeypatch):
    fake = FakeFFmpeg()
    monkeypatch.setattr(bounded_process, "run_bounded", fake)
    for finder in (
        "find_nvidia_icd_json",
        "find_nvidia_egl_vendor_json",
        "find_libegl_nvidia",
        "_find_libglx_nvidia",
    ):
        monkeypatch.setattr(vp, finder, lambda: None)
    vp._reset_vulkan_device_cache()
    vc.clear_vulkan_check_cache()
    yield fake
    vp._reset_vulkan_device_cache()
    vc.clear_vulkan_check_cache()


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(vp, "_monotonic", lambda: now[0])
    return now


@pytest.fixture
def warnings():
    messages: list[str] = []
    sink = logger.add(lambda m: messages.append(m.record["message"]), level="WARNING")
    yield messages
    logger.remove(sink)


@pytest.mark.parametrize(
    ("kind", "answer", "reason"),
    [
        ("hwaccels", "timeout", "didn't answer within 30 seconds"),
        ("hwaccels", FakeFFmpeg.done(returncode=1, stderr="a\nno libfoo.so\n"), "exited with code 1: no libfoo.so"),
        ("hwaccels", FakeFFmpeg.done(), "printed nothing"),
        ("hwaccels", FileNotFoundError("no ffmpeg"), "couldn't start: no ffmpeg"),
        ("init", "timeout", "didn't answer within 10 seconds"),
        ("init", FakeFFmpeg.done(returncode=-9), "exited with code -9 and printed nothing"),
        ("init", FileNotFoundError("no ffmpeg"), "couldn't start: no ffmpeg"),
    ],
)
class TestUnanswered:
    def test_is_not_kept_and_a_later_try_finds_the_gpu(self, ffmpeg, clock, warnings, kind, answer, reason):
        healthy = getattr(ffmpeg, kind)
        setattr(ffmpeg, kind, answer)

        first = vp.get_vulkan_device_info()
        assert (first.device, first.is_software, first.failure) == (None, False, reason)
        assert len(warnings) == 1
        assert f"FFmpeg {reason}." in warnings[0]

        setattr(ffmpeg, kind, healthy)
        clock[0] += 60
        second = vp.get_vulkan_device_info()
        assert (second.device, second.failure) == (INTEL_DEVICE, "")

    def test_is_reported_as_unfinished_not_as_a_driver_fault(self, ffmpeg, clock, monkeypatch, kind, answer, reason):
        refused = vc._driver_refused("Intel", {"opened": True}, None, kernel_checked=True)
        monkeypatch.setattr(vc, "_check_render_node", lambda node, vendor, line: refused)
        healthy = getattr(ffmpeg, kind)
        setattr(ffmpeg, kind, answer)

        check = real_get_vulkan_checks([INTEL])[0]
        assert (check.ok, check.cause) == (False, "check_unfinished")
        assert reason in check.why

        setattr(ffmpeg, kind, healthy)
        clock[0] += 60
        assert real_get_vulkan_checks([INTEL])[0].cause == "ready"


class TestRetries:
    def test_back_off_grows_to_fifteen_minutes_and_never_ends(self, ffmpeg, clock, warnings):
        ffmpeg.hwaccels = "timeout"
        vp.get_vulkan_device_info()
        for wait in (60, 300, 900, 900, 900):
            tries = len(ffmpeg.calls)
            clock[0] += wait - 1
            vp.get_vulkan_device_info()
            vp.get_vulkan_env_overrides()
            vp.get_vulkan_debug_buffer()
            assert len(ffmpeg.calls) == tries, f"tried again before {wait}s"
            clock[0] += 1
            vp.get_vulkan_device_info()
            assert len(ffmpeg.calls) == tries + 1
        assert len(warnings) == 1

    @pytest.mark.parametrize(
        ("kind", "answer"),
        [
            ("init", FakeFFmpeg.done(stderr="[Vulkan @ 0x1] Device 0 selected: llvmpipe (software) (0x0)\n")),
            ("init", FakeFFmpeg.done(returncode=1, stderr="Instance creation failure: VK_ERROR_INCOMPATIBLE_DRIVER\n")),
            ("hwaccels", FakeFFmpeg.done(stdout="Hardware acceleration methods:\nvaapi\n")),
        ],
        ids=["software", "driver_refused", "no_vulkan_in_ffmpeg"],
    )
    def test_a_real_answer_is_kept(self, ffmpeg, clock, kind, answer):
        setattr(ffmpeg, kind, answer)
        first = vp.get_vulkan_device_info()
        tries = len(ffmpeg.calls)
        clock[0] += 100_000
        assert vp.get_vulkan_device_info() == first
        assert first.failure == ""
        assert len(ffmpeg.calls) == tries

    def test_a_gpu_rescan_tries_again_at_once(self, ffmpeg, clock):
        healthy, ffmpeg.hwaccels = ffmpeg.hwaccels, "timeout"
        vp.get_vulkan_device_info()
        ffmpeg.hwaccels = healthy
        vc.clear_vulkan_check_cache()
        assert vp.get_vulkan_device_info().device == INTEL_DEVICE

    def test_a_retry_under_way_does_not_hold_up_other_callers(self, ffmpeg, clock, monkeypatch):
        ffmpeg.hwaccels = "timeout"
        vp.get_vulkan_device_info()
        clock[0] += 60
        probing, release = threading.Event(), threading.Event()

        def slow_probe():
            probing.set()
            release.wait(10)
            return INTEL_DEVICE

        monkeypatch.setattr(vp, "_probe_vulkan_device", slow_probe)
        retry = threading.Thread(target=vp.get_vulkan_device_info)
        retry.start()
        try:
            assert probing.wait(5)
            assert vp.get_vulkan_device_info().failure == "didn't answer within 30 seconds"
        finally:
            release.set()
            retry.join(5)
        assert vp.get_vulkan_device_info().device == INTEL_DEVICE

    def test_an_nvidia_retry_that_works_beats_a_first_probe_that_timed_out(self, ffmpeg, monkeypatch):
        nvidia = "NVIDIA GeForce RTX 3060 (discrete) (0x2503)"
        monkeypatch.setattr(vp, "find_nvidia_egl_vendor_json", lambda: "/x/10_nvidia.json")

        def run(env=None):
            if env is None:
                raise vp.FFmpegNoAnswerError("didn't answer within 10 seconds")
            return nvidia, ""

        monkeypatch.setattr(vp, "_run_vulkan_probe", run)
        assert vp.get_vulkan_device_info().device == nvidia

    @pytest.mark.parametrize(
        ("first", "kept"),
        [("llvmpipe (software) (0x0)", None), (None, None), (INTEL_DEVICE, INTEL_DEVICE)],
        ids=["software", "nothing", "intel_hardware"],
    )
    def test_an_nvidia_retry_that_timed_out_is_no_answer_unless_other_hardware_works(
        self, ffmpeg, clock, monkeypatch, first, kept
    ):
        monkeypatch.setattr(vp, "find_nvidia_icd_json", lambda: "/x/nvidia_icd.json")
        calls = []

        def run(env=None):
            calls.append(env)
            if env is None:
                return first, "stderr"
            raise vp.FFmpegNoAnswerError("didn't answer within 10 seconds")

        monkeypatch.setattr(vp, "_run_vulkan_probe", run)
        info = vp.get_vulkan_device_info()
        assert info.device == kept
        assert bool(info.failure) is (kept is None)
        # The diagnostic capture is for a probe FFmpeg answered.
        assert any("VK_LOADER_DEBUG" in (env or {}) for env in calls) is (kept is not None)

        monkeypatch.setattr(vp, "_run_vulkan_probe", lambda env=None: ("NVIDIA RTX 3060", "") if env else (first, ""))
        vc.clear_vulkan_check_cache()
        assert vp.get_vulkan_device_info().device == (kept or "NVIDIA RTX 3060")

    def test_a_rescan_starts_the_waits_over(self, ffmpeg, clock):
        ffmpeg.hwaccels = "timeout"
        vp.get_vulkan_device_info()
        clock[0] += 60
        vp.get_vulkan_device_info()
        vc.clear_vulkan_check_cache()
        vp.get_vulkan_device_info()
        tries = len(ffmpeg.calls)
        clock[0] += 60
        vp.get_vulkan_device_info()
        assert len(ffmpeg.calls) == tries + 1


class TestUnfinishedCheck:
    UNANSWERED = vp.VulkanProbeResult(device=None, is_software=False, failure="didn't answer within 30 seconds")

    def test_a_cause_found_without_ffmpeg_still_wins(self, monkeypatch):
        cant_open = vc.VulkanCheck(False, "cant_open", "The app can't open it", "why", "fix", {"opened": False})
        monkeypatch.setattr(vc, "_check_render_node", lambda node, vendor, line: cant_open)
        assert vc.check_gpus([INTEL], self.UNANSWERED) == [cant_open]

    def test_nvidia_says_unfinished_only_when_its_files_are_all_there(self, monkeypatch):
        complete = {
            "wsl2": False,
            "nvidia_capabilities_has_graphics": True,
            "nvidia_icd_json_path": "/x.json",
            "libnvidia_glvkspirv_found": True,
            "libegl_nvidia_found": True,
        }
        monkeypatch.setattr(vc, "diagnose_nvidia_environment", lambda: complete)
        checks = vc.check_gpus([NVIDIA], self.UNANSWERED)
        assert checks[0].cause == "check_unfinished"
        no_caps = complete | {"nvidia_capabilities_has_graphics": False, "nvidia_icd_json_path": None}
        monkeypatch.setattr(vc, "diagnose_nvidia_environment", lambda: no_caps)
        checks = vc.check_gpus([NVIDIA], self.UNANSWERED)
        assert checks[0].cause == "nvidia_no_graphics_cap"

    def test_ffmpeg_silent_after_an_answered_probe_is_unfinished_and_not_kept(self, ffmpeg, monkeypatch):
        refused = vc._driver_refused("Intel", {"opened": True}, None, kernel_checked=True)
        monkeypatch.setattr(vc, "_check_render_node", lambda node, vendor, line: refused)
        ffmpeg.init = ffmpeg.done(returncode=1, stderr="VK_ERROR_INCOMPATIBLE_DRIVER")
        vp.get_vulkan_device_info()
        healthy, ffmpeg.hwaccels = ffmpeg.hwaccels, "timeout"
        assert real_get_vulkan_checks([INTEL])[0].cause == "check_unfinished"
        ffmpeg.hwaccels = healthy
        assert real_get_vulkan_checks([INTEL])[0].cause == "driver_refused"

    def test_no_bell_card_says_the_gpu_is_broken(self, ffmpeg, monkeypatch):
        from media_preview_generator.gpu import cache, vulkan_diagnosis
        from media_preview_generator.web import notifications
        from media_preview_generator.web.routes import api_vulkan

        monkeypatch.setattr(vc, "get_vulkan_checks", real_get_vulkan_checks)
        for module in (cache, vulkan_diagnosis, api_vulkan):
            monkeypatch.setattr(module, "ensure_gpu_cache", lambda: [INTEL])
        ffmpeg.init = "timeout"
        assert notifications._build_vulkan_software_fallback_notification() is None
        # An answer: the same GPU does get its card.
        ffmpeg.init = ffmpeg.done(stderr="[Vulkan @ 0x1] Device 0 selected: llvmpipe (software) (0x0)\n")
        vc.clear_vulkan_check_cache()
        assert notifications._build_vulkan_software_fallback_notification() is not None

    def test_startup_adds_no_second_warning(self, monkeypatch, warnings):
        unfinished = vc.VulkanCheck(False, "check_unfinished", "t", "w", "f")
        refused = vc.VulkanCheck(False, "driver_refused", "t", "w", "f")
        monkeypatch.setattr(vc, "get_vulkan_checks", lambda gpus: [unfinished, refused])
        vc.log_vulkan_warnings([INTEL, INTEL | {"name": "Arc A380"}])
        assert len(warnings) == 1
        assert "Arc A380" in warnings[0]


def test_the_diagnostic_bundle_says_the_check_did_not_finish(ffmpeg):
    from media_preview_generator.web.routes import api_vulkan

    ffmpeg.hwaccels = "timeout"
    from flask import Flask

    with Flask(__name__).app_context(), patch.object(api_vulkan, "ensure_gpu_cache", return_value=[INTEL]):
        body = api_vulkan.get_vulkan_debug.__wrapped__()[0]
    assert "finished:    no (FFmpeg didn't answer within 30 seconds)" in body
    assert "(empty: the check didn't finish, so there is nothing to show)" in body
    assert "Vulkan either worked" not in body


class TestOneOutcomePerProbe:
    """The probe says once what it ended up with, after every retry."""

    ICD = "/etc/vulkan/icd.d/nvidia_icd.json"

    @pytest.fixture
    def probe(self, monkeypatch):
        """Run the probe on a host with NVIDIA's driver file, every FFmpeg run selecting ``device``; the log lines."""
        monkeypatch.setattr(vp, "is_hwaccel_available", lambda _: True)
        monkeypatch.setattr(vp, "find_nvidia_egl_vendor_json", lambda: None)
        monkeypatch.setattr(vp, "find_libegl_nvidia", lambda: None)
        monkeypatch.setattr(vp, "dv5_no_vulkan_effect", lambda: "Effect.")
        monkeypatch.setattr(vp, "dv5_no_vulkan_fix", lambda: "")

        def run(device: str | None, *, icd: str | None = self.ICD):
            monkeypatch.setattr(vp, "find_nvidia_icd_json", lambda: icd)
            monkeypatch.setattr(vp, "_run_vulkan_probe", lambda env=None: (device, "[Vulkan Loader] trace"))
            vp._reset_vulkan_device_cache()
            lines: list[tuple[str, str]] = []
            sink = logger.add(lambda m: lines.append((m.record["level"].name, m.record["message"])), level="INFO")
            try:
                vp.get_vulkan_device_info()
            finally:
                logger.remove(sink)
                vp._reset_vulkan_device_cache()
            return lines

        return run

    def test_another_vendors_gpu_is_ready_and_only_nvidia_is_warned_about(self, probe):
        intel = "Intel(R) Graphics (RPL-S) (integrated) (0xa780)"

        ready, nvidia = probe(intel)

        assert ready[0] == "INFO" and ready[1].startswith("Vulkan ready")
        assert nvidia[0] == "WARNING"
        assert nvidia[1].startswith("NVIDIA's Vulkan driver is in the container but didn't start")
        assert intel in nvidia[1]

    def test_no_device_is_one_warning_naming_the_fixes_tried(self, probe):
        ((level, message),) = probe(None)

        assert level == "WARNING"
        assert "even after trying NVIDIA-specific fixes. Effect." in message

    def test_a_software_renderer_is_one_warning(self, probe):
        ((level, message),) = probe("llvmpipe (software) (0x0)", icd=None)

        assert level == "WARNING"
        assert message.startswith("Vulkan picked a software rasterizer")


def test_a_byte_that_isnt_utf8_in_the_loader_trace_keeps_the_answer(monkeypatch):
    script = "import sys; sys.stderr.buffer.write(b'\\xff loader\\n[Vulkan @ 0x1] Device 0 selected: AMD Radeon\\n')"
    real_run = bounded_process.run_bounded
    monkeypatch.setattr(
        bounded_process, "run_bounded", lambda cmd, **kwargs: real_run([sys.executable, "-c", script], **kwargs)
    )

    assert vp._run_vulkan_probe()[0] == "AMD Radeon"
