"""GPU detection end to end, hwaccel tests, FFmpeg's version and the VA-API driver probe."""

import logging
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.gpu import (
    detect,
    detect_all_gpus,
    enumeration,
    ffmpeg_capabilities,
)
from media_preview_generator.gpu.detect import (
    _build_gpu_error_detail,
    _test_acceleration_method,
    _test_hwaccel_functionality,
)
from media_preview_generator.gpu.ffmpeg_capabilities import get_ffmpeg_hwaccels, is_hwaccel_available
from media_preview_generator.gpu.vaapi_probe import _probe_vaapi_driver, format_driver_label
from media_preview_generator.subprocesses import bounded_process
from tests.helpers.gpu_host import _no_host_commands  # noqa: F401 - fixtures

NODE = "/dev/dri/renderD128"


@pytest.fixture
def vaapi_only_ffmpeg(monkeypatch):
    """An FFmpeg with VAAPI and no CUDA, so nvidia-smi isn't asked."""
    monkeypatch.setattr(ffmpeg_capabilities, "get_ffmpeg_hwaccels", lambda: ["vaapi"])


def _warnings(caplog):
    return [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]


class TestDetectAllGPUs:
    """Test comprehensive GPU detection."""

    @pytest.mark.usefixtures("vaapi_only_ffmpeg")
    @patch("media_preview_generator.gpu.detect._test_acceleration_method")
    @patch("media_preview_generator.gpu.detect.get_gpu_devices")
    @patch("media_preview_generator.gpu.detect.get_gpu_name")
    @patch("platform.system", return_value="Linux")
    def test_detect_all_gpus_amd(self, mock_platform, mock_name, mock_devices, mock_test):
        """Test AMD VAAPI GPU detection."""
        mock_devices.return_value = [("card0", "/dev/dri/renderD128", "amdgpu")]
        mock_test.return_value = True
        mock_name.return_value = "AMD Radeon RX 6800 XT"

        gpus = detect_all_gpus()

        # Should detect AMD GPU via VAAPI
        amd_gpus = [g for g in gpus if g[0] == "AMD"]
        assert len(amd_gpus) > 0
        assert "/dev/dri/renderD128" in amd_gpus[0][1]
        assert amd_gpus[0][2]["acceleration"] == "VAAPI"

    @pytest.mark.usefixtures("vaapi_only_ffmpeg")
    @patch("media_preview_generator.gpu.detect._test_acceleration_method")
    @patch("media_preview_generator.gpu.detect.get_gpu_devices")
    @patch("media_preview_generator.gpu.detect.get_gpu_name")
    @patch("platform.system", return_value="Linux")
    def test_detect_all_gpus_intel(self, mock_platform, mock_name, mock_devices, mock_test):
        """Test Intel VAAPI GPU detection."""
        mock_devices.return_value = [("card0", "/dev/dri/renderD128", "i915")]
        mock_test.return_value = True
        mock_name.return_value = "Intel UHD Graphics 770"

        gpus = detect_all_gpus()

        # Should detect Intel GPU via VAAPI
        intel_gpus = [g for g in gpus if g[0] == "INTEL"]
        assert len(intel_gpus) > 0
        assert intel_gpus[0][1] == "/dev/dri/renderD128"
        assert intel_gpus[0][2]["acceleration"] == "VAAPI"

    def test_no_gpu_and_no_cuda_in_ffmpeg_lists_nothing_and_never_asks_nvidia_smi(self, monkeypatch):
        smi = MagicMock(return_value=[{"index": "0", "name": "RTX 3080", "uuid": ""}])
        monkeypatch.setattr(detect, "enumerate_nvidia_gpus_via_smi", smi)
        monkeypatch.setattr(detect, "get_gpu_devices", lambda: [])
        monkeypatch.setattr(detect, "scan_dev_dri_render_devices", lambda: [])
        monkeypatch.setattr(detect.platform, "system", lambda: "Linux")
        monkeypatch.setattr(ffmpeg_capabilities, "get_ffmpeg_hwaccels", lambda: [])

        assert detect_all_gpus() == []
        smi.assert_not_called()


class TestNvidiaDeviceWithoutDriver:
    """Issue #419: /dev/nvidia* passed with --device but no NVIDIA runtime leaves the GPU undetected and unexplained."""

    @pytest.mark.parametrize(
        ("control_node", "smi", "warns"),
        [
            pytest.param(True, None, True, id="device-without-driver"),
            pytest.param(True, "/usr/bin/nvidia-smi", False, id="runtime-in-use"),
            pytest.param(False, None, False, id="no-nvidia-gpu"),
        ],
    )
    def test_warns_to_add_the_nvidia_runtime_only_when_the_device_is_there_without_the_driver(
        self, control_node, smi, warns, tmp_path, monkeypatch, loguru_caplog
    ):
        nvidiactl = tmp_path / "nvidiactl"
        if control_node:
            nvidiactl.touch()
        monkeypatch.setattr(detect, "NVIDIA_CONTROL_NODE", str(nvidiactl))
        monkeypatch.setattr(detect.shutil, "which", lambda name: smi if name == "nvidia-smi" else None)
        with (
            patch.object(detect, "is_hwaccel_available", return_value=False),
            patch.object(detect, "get_gpu_devices", return_value=[]),
            patch.object(detect, "scan_dev_dri_render_devices", return_value=[]),
        ):
            assert detect._detect_linux_gpus() == []

        messages = _warnings(loguru_caplog)
        hits = [m for m in messages if "passed into this container" in m]
        assert len(hits) == (1 if warns else 0), messages
        if warns:
            assert "runtime: nvidia" in hits[0]
            assert "--runtime=nvidia or --gpus all" in hits[0]
            assert "NVIDIA_DRIVER_CAPABILITIES=all" in hits[0]


class TestHwaccelAvailability:
    """Test hardware acceleration availability checking."""

    @patch("media_preview_generator.gpu.ffmpeg_capabilities.get_ffmpeg_hwaccels")
    def test_is_hwaccel_available_cuda(self, mock_hwaccels):
        """Test CUDA availability check."""
        mock_hwaccels.return_value = ["cuda", "vaapi"]

        assert is_hwaccel_available("cuda") is True
        assert is_hwaccel_available("d3d11va") is False

    @patch("media_preview_generator.gpu.ffmpeg_capabilities.get_ffmpeg_hwaccels")
    def test_is_hwaccel_available_none(self, mock_hwaccels):
        """Test when no hwaccels are available."""
        mock_hwaccels.return_value = []

        assert is_hwaccel_available("cuda") is False
        assert is_hwaccel_available("vaapi") is False


class TestHwaccelFunctionality:
    """Test hardware acceleration functionality testing."""

    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_test_hwaccel_functionality_cuda_success(self, mock_run):
        """Test CUDA functionality test success.

        Also pins the FFmpeg cmd structure built by the SUT — without this,
        a regression that drops ``-hwaccel`` (and thus silently falls back
        to software decode that "succeeds") would be undetectable.
        """
        mock_run.return_value = MagicMock(returncode=0)

        result = _test_hwaccel_functionality("cuda")
        assert result is True

        cmd = mock_run.call_args.args[0]
        assert cmd[0].endswith("ffmpeg"), f"expected the job FFmpeg binary as argv[0], got {cmd[0]!r}"
        assert "-hwaccel" in cmd, f"-hwaccel missing from cmd: {cmd!r}"
        assert cmd[cmd.index("-hwaccel") + 1] == "cuda", (
            f"-hwaccel must be followed by 'cuda'; got {cmd[cmd.index('-hwaccel') + 1]!r}"
        )
        # Generic CUDA (no index) must NOT add -hwaccel_device.
        assert "-hwaccel_device" not in cmd
        assert "-i" in cmd, f"-i (input) missing from cmd: {cmd!r}"

    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_test_hwaccel_functionality_cuda_failure(self, mock_run):
        """Test CUDA functionality test failure.

        Pins cmd shape on the failure path too so a regression that builds
        the wrong cmd, fails for the wrong reason, and returns False isn't
        masked.
        """
        mock_run.return_value = MagicMock(returncode=1, stderr=b"Error")

        result = _test_hwaccel_functionality("cuda")
        assert result is False

        cmd = mock_run.call_args.args[0]
        assert cmd[0].endswith("ffmpeg")
        assert "-hwaccel" in cmd and cmd[cmd.index("-hwaccel") + 1] == "cuda"

    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_cuda_dev_null_error_points_at_the_nvidia_container_toolkit(self, mock_run, loguru_caplog):
        """A container without the NVIDIA runtime fails with "Operation not permitted" on /dev/null."""
        mock_run.return_value = MagicMock(
            returncode=255,
            stderr=b"Error opening output file /dev/null.\nError opening output files: Operation not permitted",
        )

        assert _test_hwaccel_functionality("cuda") is False

        (advice,) = [m for m in _warnings(loguru_caplog) if "NVIDIA Container Toolkit" in m]
        assert detect.NVIDIA_DRIVER_MISSING_FIX in advice

    @patch("os.access")
    @patch("os.path.exists")
    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_test_hwaccel_functionality_vaapi_success(self, mock_run, mock_exists, mock_access):
        """Test VAAPI functionality test success.

        Pins the cmd shape: ``-hwaccel vaapi -vaapi_device <path>`` adjacency.
        Without this, a regression that drops ``-vaapi_device`` would silently
        pass with ``result is True``.
        """
        mock_exists.return_value = True  # Device exists
        mock_access.return_value = True  # Device is accessible
        mock_run.return_value = MagicMock(returncode=0)

        result = _test_hwaccel_functionality("vaapi", "/dev/dri/renderD128")
        assert result is True

        cmd = mock_run.call_args.args[0]
        assert cmd[0].endswith("ffmpeg")
        assert "-hwaccel" in cmd and cmd[cmd.index("-hwaccel") + 1] == "vaapi"
        assert "-vaapi_device" in cmd, f"VAAPI cmd missing -vaapi_device: {cmd!r}"
        assert cmd[cmd.index("-vaapi_device") + 1] == "/dev/dri/renderD128", (
            f"-vaapi_device must be followed by the device path; got {cmd[cmd.index('-vaapi_device') + 1]!r}"
        )

    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded", return_value=MagicMock(returncode=0))
    def test_a_missing_vaapi_device_is_not_tried_and_not_warned_about(self, mock_run, loguru_caplog):
        """A missing node is expected (another vendor's GPU), unlike a node the app may not open."""
        real_exists = detect.os.path.exists

        with patch("os.path.exists", side_effect=lambda path: path != NODE and real_exists(path)):
            assert _test_hwaccel_functionality("vaapi", NODE) is False

        mock_run.assert_not_called()
        assert _warnings(loguru_caplog) == []

    @pytest.mark.parametrize(
        ("groups", "says"),
        [
            pytest.param([1000], "Device is owned by group 105", id="not-in-the-group"),
            pytest.param(
                [105], "permission denied even though the container is in the device's group (105)", id="in-it"
            ),
        ],
    )
    def test_a_vaapi_device_the_app_may_not_open_is_not_tried_and_names_its_group(
        self, groups, says, monkeypatch, loguru_caplog
    ):
        mock_run = MagicMock(return_value=MagicMock(returncode=0))
        real_stat, real_exists = detect.os.stat, detect.os.path.exists
        node_stat = SimpleNamespace(st_gid=105, st_uid=0, st_mode=0o020660)
        monkeypatch.setattr(bounded_process, "run_bounded", mock_run)
        monkeypatch.setattr(detect.os.path, "exists", lambda path: path == NODE or real_exists(path))
        monkeypatch.setattr(detect.os, "access", lambda *_: False)
        monkeypatch.setattr(
            detect.os, "stat", lambda path, **kwargs: node_stat if path == NODE else real_stat(path, **kwargs)
        )
        monkeypatch.setattr(detect.os, "getgroups", lambda: groups, raising=False)
        monkeypatch.setattr(detect.os, "getuid", lambda: 1000, raising=False)

        assert _test_hwaccel_functionality("vaapi", NODE) is False

        mock_run.assert_not_called()
        (warning,) = _warnings(loguru_caplog)
        assert says in warning
        assert NODE in warning

    @patch("os.access", return_value=True)
    @patch("os.path.exists", return_value=True)
    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_vaapi_permission_denied_from_ffmpeg_adds_the_device_advice(
        self, mock_run, _exists, _access, loguru_caplog
    ):
        mock_run.return_value = MagicMock(
            returncode=1,
            stderr=b"Failed to initialize VAAPI connection\n\nvaapi: permission denied",
        )

        assert _test_hwaccel_functionality("vaapi", NODE) is False

        warnings = _warnings(loguru_caplog)
        # FFmpeg's own lines, blank ones left out.
        assert [w.strip() for w in warnings[1:3]] == [
            "Failed to initialize VAAPI connection",
            "vaapi: permission denied",
        ]
        assert "--device /dev/dri:/dev/dri" in warnings[3]

    @patch("os.access", return_value=True)
    @patch("os.path.exists", return_value=True)
    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_a_hung_vaapi_test_names_the_device_and_the_vainfo_command(self, mock_run, _exists, _access, loguru_caplog):
        mock_run.side_effect = subprocess.TimeoutExpired("ffmpeg", 20)

        assert _test_hwaccel_functionality("vaapi", NODE) is False

        warnings = _warnings(loguru_caplog)
        assert f"timed out after 20s on {NODE}" in warnings[0]
        assert f"vainfo --display drm --device {NODE}" in warnings[-1]

    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_test_hwaccel_functionality_sigpipe(self, mock_run):
        """Test SIGPIPE handling (exit code 141 is acceptable)."""
        mock_run.return_value = MagicMock(returncode=141)

        result = _test_hwaccel_functionality("cuda")
        assert result is True


class TestGetFFmpegHwaccels:
    """Test FFmpeg hwaccel enumeration."""

    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_get_ffmpeg_hwaccels(self, mock_run):
        """Test getting list of available hwaccels."""
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="""Hardware acceleration methods:
cuda
vaapi
d3d11va
""",
        )

        hwaccels = get_ffmpeg_hwaccels()

        assert "cuda" in hwaccels
        assert "vaapi" in hwaccels
        assert "Hardware acceleration methods:" not in hwaccels

    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_get_ffmpeg_hwaccels_failure(self, mock_run):
        """A failed ``-hwaccels`` is no answer, not an empty list."""
        from media_preview_generator.gpu.ffmpeg_capabilities import FFmpegNoAnswerError

        mock_run.return_value = MagicMock(returncode=1, stderr="")

        with pytest.raises(FFmpegNoAnswerError, match="exited with code 1"):
            get_ffmpeg_hwaccels()


class TestFFmpegVersion:
    """Test FFmpeg version detection."""

    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_get_ffmpeg_version_parse_error(self, mock_run):
        """Test FFmpeg version parsing with invalid output."""
        from media_preview_generator.gpu.ffmpeg_capabilities import _get_ffmpeg_version

        mock_run.return_value = MagicMock(returncode=0, stdout="Invalid version output")

        result = _get_ffmpeg_version()
        assert result is None

    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_get_ffmpeg_version_error(self, mock_run):
        """Test FFmpeg version with subprocess error."""
        from media_preview_generator.gpu.ffmpeg_capabilities import _get_ffmpeg_version

        mock_run.side_effect = Exception("Command failed")

        result = _get_ffmpeg_version()
        assert result is None

    @patch("media_preview_generator.gpu.ffmpeg_capabilities._get_ffmpeg_version")
    def test_check_ffmpeg_version_none(self, mock_get_version):
        """Test check FFmpeg version when version is None."""
        from media_preview_generator.gpu.ffmpeg_capabilities import check_ffmpeg_version

        mock_get_version.return_value = None

        result = check_ffmpeg_version()
        # Should return True to not fail if version can't be determined
        assert result is True


class TestLogSystemInfo:
    """Test system info logging."""

    @patch("media_preview_generator.gpu.enumeration.platform.python_version")
    @patch("media_preview_generator.gpu.enumeration.platform.platform")
    @patch("media_preview_generator.gpu.enumeration.logger")
    def test_log_system_info(self, mock_logger, mock_platform, mock_python_version, monkeypatch):
        """log_system_info must funnel the mocked platform.platform() and
        platform.python_version() values into actual debug calls — not just
        emit literal labels from a format string.

        Earlier versions of this test mocked ``platform.system`` and
        ``platform.release``, but the SUT (``enumeration.py``) calls
        ``platform.platform()`` and ``platform.python_version()``. The test
        passed solely because the assertion accepted the literal label
        ``"Platform"`` from the SUT's format string, regardless of whether
        any mocked value flowed through.
        """
        from media_preview_generator.gpu.enumeration import log_system_info

        monkeypatch.setattr(ffmpeg_capabilities, "check_ffmpeg_version", lambda: True)
        monkeypatch.setattr(ffmpeg_capabilities, "get_ffmpeg_hwaccels", lambda: [])
        monkeypatch.setattr(enumeration, "get_gpu_devices", lambda: [])

        platform_sentinel = "Linux-99.99.99-test-sentinel"
        python_sentinel = "9.99.99-test-sentinel"
        mock_platform.return_value = platform_sentinel
        mock_python_version.return_value = python_sentinel

        log_system_info()

        # Render every debug call by interpolating the loguru-style ``{}``
        # placeholders with the trailing args (this is what the user actually
        # sees in the log).  At least one rendered line must contain the
        # platform sentinel and one must contain the python sentinel —
        # proving the SUT actually consumed the mocked return values.
        rendered = []
        for call in mock_logger.debug.call_args_list:
            if not call.args:
                continue
            template = str(call.args[0])
            try:
                rendered.append(template.format(*call.args[1:]))
            except (IndexError, KeyError):
                rendered.append(template + " " + " ".join(str(a) for a in call.args[1:]))

        assert any(platform_sentinel in line for line in rendered), (
            f"platform.platform() sentinel not found in any debug line; got {rendered!r}"
        )
        assert any(python_sentinel in line for line in rendered), (
            f"platform.python_version() sentinel not found in any debug line; got {rendered!r}"
        )
        # Each was emitted in its own debug call (not concatenated into one).
        assert mock_platform.called, "SUT must call platform.platform()"
        assert mock_python_version.called, "SUT must call platform.python_version()"


class TestAccelerationMethodTesting:
    """Test acceleration method testing.

    GPU_ACCELERATION_MAP keys are upper-case ("NVIDIA"/"AMD"/"INTEL");
    earlier versions of these tests passed lower-case vendor names which
    silently took the unknown-vendor branch instead of exercising the
    hwaccel-functionality mock.
    """

    @patch("media_preview_generator.gpu.detect.is_hwaccel_available", return_value=True)
    @patch("media_preview_generator.gpu.detect._test_hwaccel_functionality", return_value=False)
    def test_test_acceleration_method_cuda_failure(self, mock_test, _mock_avail):
        """When the CUDA functional test fails, the wrapper returns False AND
        delegates to ``_test_hwaccel_functionality('cuda')`` (not the AMD/VAAPI path)."""
        result = _test_acceleration_method("NVIDIA", "CUDA", None)
        assert result is False
        mock_test.assert_called_once_with("cuda")

    @patch("media_preview_generator.gpu.detect.is_hwaccel_available", return_value=True)
    @patch("media_preview_generator.gpu.detect._test_hwaccel_functionality", return_value=False)
    def test_test_acceleration_method_vaapi_failure(self, mock_test, _mock_avail):
        """When the VAAPI functional test fails, the wrapper returns False AND
        forwarded the device path to the inner test."""
        result = _test_acceleration_method("AMD", "VAAPI", "/dev/dri/renderD128")
        assert result is False
        mock_test.assert_called_once_with("vaapi", "/dev/dri/renderD128")

    @patch("media_preview_generator.gpu.detect._test_hwaccel_functionality", return_value=True)
    @patch("media_preview_generator.gpu.detect.is_hwaccel_available", return_value=False)
    def test_test_acceleration_method_returns_false_when_hwaccel_unavailable(self, _mock_avail, mock_test):
        """When FFmpeg lacks the hwaccel entirely, return False without probing."""
        assert _test_acceleration_method("NVIDIA", "CUDA", None) is False
        mock_test.assert_not_called()

    @patch("media_preview_generator.gpu.detect._test_hwaccel_functionality", return_value=True)
    @patch("media_preview_generator.gpu.detect.is_hwaccel_available", return_value=True)
    def test_test_acceleration_method_unknown_vendor(self, _mock_avail, mock_test):
        """A vendor missing from the acceleration map (here lower-case) is not tried."""
        assert _test_acceleration_method("nvidia", "CUDA", None) is False
        mock_test.assert_not_called()


class TestBuildGpuErrorDetail:
    """Test _build_gpu_error_detail error messages."""

    @patch("os.getgroups", return_value=[1000])
    @patch("os.stat")
    @patch("os.access", return_value=False)
    @patch("os.path.exists", return_value=True)
    def test_vaapi_permission_denied_no_group_add_advice(self, _exists, _access, mock_stat, _groups):
        """Error detail must not suggest --group-add (it doesn't work through gosu)."""
        mock_stat.return_value = MagicMock(st_gid=105)

        error, detail = _build_gpu_error_detail("VAAPI", "/dev/dri/renderD128")
        assert "permission denied" in error.lower()
        assert "--group-add" not in detail
        assert "auto-detect" in detail.lower()

    @patch("os.getgroups", return_value=[105])
    @patch("os.stat")
    @patch("os.access", return_value=False)
    @patch("os.path.exists", return_value=True)
    def test_vaapi_permission_denied_in_group(self, _exists, _access, mock_stat, _groups):
        """When already in the device group, suggest checking host permissions."""
        mock_stat.return_value = MagicMock(st_gid=105)

        error, detail = _build_gpu_error_detail("VAAPI", "/dev/dri/renderD128")
        assert "permission denied" in error.lower()
        assert "host device permissions" in detail.lower()

    @patch("os.stat", side_effect=OSError("no device"))
    @patch("os.access", return_value=False)
    @patch("os.path.exists", return_value=True)
    def test_vaapi_permission_denied_stat_fails(self, _exists, _access, _stat):
        """Fallback message when stat() fails must not suggest --group-add."""
        error, detail = _build_gpu_error_detail("VAAPI", "/dev/dri/renderD128")
        assert "permission denied" in error.lower()
        assert "--group-add" not in detail

    @patch("os.access", return_value=False)
    @patch("os.path.exists", return_value=False)
    def test_vaapi_device_not_found(self, _exists, _access):
        """Missing device should suggest --device flag."""
        error, detail = _build_gpu_error_detail("VAAPI", "/dev/dri/renderD128")
        assert "not found" in error.lower()
        assert "--device" in detail

    @patch("media_preview_generator.gpu.detect._check_device_access", return_value=(True, "accessible"))
    def test_vaapi_device_accessible(self, _access):
        """A device the app can open failed in FFmpeg, so the advice is about the driver, not permissions."""
        error, detail = _build_gpu_error_detail("VAAPI", "/dev/dri/renderD128")
        assert error == "VAAPI test failed on /dev/dri/renderD128 (device accessible)"
        assert "vainfo --display drm --device /dev/dri/renderD128" in detail

    def test_cuda_points_at_the_nvidia_runtime(self):
        error, detail = _build_gpu_error_detail("CUDA", "cuda:0")
        assert error == "CUDA acceleration test failed"
        assert "NVIDIA_DRIVER_CAPABILITIES=all" in detail

    def test_any_other_method_is_named_and_points_at_the_log(self):
        error, detail = _build_gpu_error_detail("VIDEOTOOLBOX", "videotoolbox")
        assert error == "VIDEOTOOLBOX acceleration test failed"
        assert "container logs" in detail


class TestCheckFFmpegVersion:
    """Test FFmpeg version validation."""

    @patch("media_preview_generator.gpu.ffmpeg_capabilities._get_ffmpeg_version")
    def test_version_meets_minimum(self, mock_version):
        from media_preview_generator.gpu.ffmpeg_capabilities import check_ffmpeg_version

        mock_version.return_value = (7, 1, 1)
        assert check_ffmpeg_version() is True

    @patch("media_preview_generator.gpu.ffmpeg_capabilities._get_ffmpeg_version")
    def test_version_below_minimum(self, mock_version):
        from media_preview_generator.gpu.ffmpeg_capabilities import check_ffmpeg_version

        mock_version.return_value = (4, 0, 0)
        assert check_ffmpeg_version() is False


class TestGetFFmpegVersionParsing:
    """Test FFmpeg version parsing edge cases."""

    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_date_based_git_build(self, mock_run):
        from media_preview_generator.gpu.ffmpeg_capabilities import _get_ffmpeg_version

        mock_run.return_value = MagicMock(returncode=0, stdout="ffmpeg version 2025-10-12-git-abcdef")
        assert _get_ffmpeg_version() is None

    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_two_part_version(self, mock_run):
        from media_preview_generator.gpu.ffmpeg_capabilities import _get_ffmpeg_version

        mock_run.return_value = MagicMock(returncode=0, stdout="ffmpeg version 8.0 Copyright")
        assert _get_ffmpeg_version() == (8, 0, 0)

    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_version_with_suffix(self, mock_run):
        from media_preview_generator.gpu.ffmpeg_capabilities import _get_ffmpeg_version

        mock_run.return_value = MagicMock(returncode=0, stdout="ffmpeg version 7.1.1-1ubuntu1.2 Copyright")
        assert _get_ffmpeg_version() == (7, 1, 1)

    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_ffmpeg_not_found(self, mock_run):
        from media_preview_generator.gpu.ffmpeg_capabilities import _get_ffmpeg_version

        mock_run.return_value = MagicMock(returncode=1, stderr="command not found")
        assert _get_ffmpeg_version() is None


class TestDetectAllGPUsEdgeCases:
    """Test edge cases in detect_all_gpus."""

    @patch("media_preview_generator.gpu.detect.is_macos")
    @patch("media_preview_generator.gpu.detect.platform.system")
    @patch("media_preview_generator.gpu.detect._test_acceleration_method")
    @patch("media_preview_generator.gpu.detect.get_gpu_name")
    def test_detect_all_gpus_macos_videotoolbox(
        self,
        mock_gpu_name,
        mock_test,
        mock_platform_system,
        mock_is_macos,
    ):
        """Test macOS VideoToolbox detection."""
        mock_is_macos.return_value = True
        mock_platform_system.return_value = "Darwin"
        mock_test.return_value = True
        mock_gpu_name.return_value = "Apple M1 Max"

        gpus = detect_all_gpus()

        # Should detect Apple GPU
        apple_gpus = [g for g in gpus if g[0] == "APPLE"]
        assert len(apple_gpus) > 0
        assert "M1 Max" in apple_gpus[0][2]["name"]

    @pytest.mark.parametrize(
        ("mode", "where"),
        [
            ("", "Settings → Processing options → GPU device tuning"),
            ("node", "this node's Overview tab on the app's Nodes page"),
        ],
    )
    @patch("media_preview_generator.gpu.detect._test_acceleration_method", return_value=False)
    def test_a_failed_gpu_test_points_at_the_screen_that_shows_it(
        self, _mock_test, monkeypatch, loguru_caplog, mode, where
    ):
        # A node's log pointed at the app's GPU settings, a screen the node doesn't have.
        monkeypatch.setenv("MODE", mode)

        detect._detect_macos_gpus()

        warnings = _warnings(loguru_caplog)
        assert any(w.endswith(f"See {where} for details.") for w in warnings), warnings

    def test_an_nvidia_card_in_sysfs_is_used_when_nvidia_smi_lists_none(self, monkeypatch):
        monkeypatch.setattr(detect.platform, "system", lambda: "Linux")
        monkeypatch.setattr(detect, "get_gpu_devices", lambda: [("card0", NODE, "nvidia")])
        monkeypatch.setattr(detect, "is_hwaccel_available", lambda hwaccel: True)
        monkeypatch.setattr(detect, "enumerate_nvidia_gpus_via_smi", lambda: [])
        monkeypatch.setattr(detect, "_test_acceleration_method", lambda *_: True)
        monkeypatch.setattr(detect, "get_gpu_name", lambda *_: "NVIDIA GPU")

        ((vendor, device, info),) = detect_all_gpus()

        assert (vendor, device) == ("NVIDIA", "cuda")
        assert (info["card"], info["acceleration"], info["status"]) == ("card0", "CUDA", "ok")


class TestProbeVaapiDriver:
    """Test the vainfo probe that identifies the user-space VA-API driver.

    The probe lets the GPU detection log line distinguish between the
    kernel DRM driver (``i915``/``xe``) and the VA-API backend
    (``iHD``/``i965``) so users do not mistake one for the other (see
    issue #216).
    """

    @pytest.fixture(autouse=True)
    def _clear_probe_cache(self):
        """Reset the lru_cache between tests so each test sees a fresh
        subprocess invocation rather than a value cached from an earlier
        test that used the same render device path.
        """
        _probe_vaapi_driver.cache_clear()
        yield
        _probe_vaapi_driver.cache_clear()

    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_probe_returns_driver_version_on_success(self, mock_run):
        """Probe extracts the Driver version line from vainfo stdout."""
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout=(
                "libva info: VA-API version 1.23.0\n"
                "vainfo: VA-API version: 1.23 (libva 2.12.0)\n"
                "vainfo: Driver version: "
                "Intel iHD driver for Intel(R) Gen Graphics - 25.3.4 ()\n"
            ),
        )
        result = _probe_vaapi_driver("/dev/dri/renderD128")
        assert result == "Intel iHD driver for Intel(R) Gen Graphics - 25.3.4 ()"
        assert mock_run.call_args.args[0] == ["vainfo", "--display", "drm", "--device", "/dev/dri/renderD128"]

    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_probe_returns_none_when_vainfo_missing(self, mock_run):
        """FileNotFoundError from subprocess.run collapses to None."""
        mock_run.side_effect = FileNotFoundError("vainfo not installed")
        assert _probe_vaapi_driver("/dev/dri/renderD128") is None

    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_probe_returns_none_on_timeout(self, mock_run):
        """TimeoutExpired from subprocess.run collapses to None."""
        mock_run.side_effect = subprocess.TimeoutExpired(cmd="vainfo", timeout=5)
        assert _probe_vaapi_driver("/dev/dri/renderD128") is None

    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_probe_returns_none_when_driver_line_absent(self, mock_run):
        """stdout that lacks a Driver version: line yields None."""
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="libva info: VA-API version 1.23.0\n",
        )
        assert _probe_vaapi_driver("/dev/dri/renderD128") is None

    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_probe_returns_none_when_driver_line_is_empty(self, mock_run):
        """An empty Driver version: value yields None rather than ''."""
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="vainfo: Driver version:   \n",
        )
        assert _probe_vaapi_driver("/dev/dri/renderD128") is None


class TestFormatDriverLabel:
    """Test the driver label formatter used in GPU detection log lines.

    For Intel GPUs the label combines the kernel driver and the VA-API
    driver. For other vendors (or when vainfo is unavailable) the label
    falls back to the legacy ``driver: <kernel_driver>`` format so
    nothing regresses on systems without ``vainfo``.
    """

    @patch("media_preview_generator.gpu.vaapi_probe._probe_vaapi_driver")
    def test_intel_label_includes_both_drivers(self, mock_probe):
        """i915 + successful vainfo probe produces a two-driver label."""
        mock_probe.return_value = "Intel iHD driver for Intel(R) Gen Graphics - 25.3.4"
        label = format_driver_label("/dev/dri/renderD128", "i915")
        assert label == ("kernel driver: i915, va-api driver: Intel iHD driver for Intel(R) Gen Graphics - 25.3.4")

    @patch("media_preview_generator.gpu.vaapi_probe._probe_vaapi_driver")
    def test_xe_driver_is_treated_as_intel(self, mock_probe):
        """xe (new Intel DRM driver) also triggers the vainfo probe."""
        mock_probe.return_value = "Intel iHD driver for Intel(R) Gen Graphics - 25.3.4"
        label = format_driver_label("/dev/dri/renderD128", "xe")
        assert label.startswith("kernel driver: xe, va-api driver: Intel iHD")
        mock_probe.assert_called_once_with("/dev/dri/renderD128")

    @patch("media_preview_generator.gpu.vaapi_probe._probe_vaapi_driver")
    def test_intel_falls_back_to_legacy_when_probe_fails(self, mock_probe):
        """Missing vainfo must not regress the log format on Intel."""
        mock_probe.return_value = None
        label = format_driver_label("/dev/dri/renderD128", "i915")
        assert label == "driver: i915"

    @patch("media_preview_generator.gpu.vaapi_probe._probe_vaapi_driver")
    def test_non_intel_driver_never_probes(self, mock_probe):
        """nvidia/amdgpu GPUs produce the legacy label and skip vainfo."""
        label = format_driver_label("/dev/dri/renderD128", "nvidia")
        assert label == "driver: nvidia"
        mock_probe.assert_not_called()

        label = format_driver_label("/dev/dri/renderD128", "amdgpu")
        assert label == "driver: amdgpu"
        assert mock_probe.call_count == 0


class TestHwaccelCudaDeviceIndex:
    """_test_hwaccel_functionality passes -hwaccel_device when a CUDA index is given."""

    @patch("os.path.exists", return_value=True)
    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_cuda_index_flag_added(self, mock_run, _mock_exists):
        mock_run.return_value = MagicMock(returncode=0)

        assert _test_hwaccel_functionality("cuda", cuda_device_index="1") is True

        called_cmd = mock_run.call_args.args[0]
        assert "-hwaccel" in called_cmd
        assert called_cmd[called_cmd.index("-hwaccel") + 1] == "cuda"
        assert "-hwaccel_device" in called_cmd
        assert called_cmd[called_cmd.index("-hwaccel_device") + 1] == "1"
