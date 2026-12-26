"""FFmpeg's progress and error output: parsing, diagnosis, failure logs and failure records."""

import os
import time
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.processing import failures as failures_mod
from media_preview_generator.processing.failures import clear_failures, failure_scope, get_failures, record_failure
from media_preview_generator.processing.ffmpeg_exits import (
    _detect_codec_error,
    _detect_hwaccel_runtime_error,
    diagnose_ffmpeg_exit_code,
)
from media_preview_generator.processing.ffmpeg_output import (
    parse_ffmpeg_progress_line,
    save_ffmpeg_failure_log,
    verify_tmp_folder_health,
)
from media_preview_generator.processing.hdr_detection import (
    detect_dolby_vision_rpu_error as _detect_dolby_vision_rpu_error,
)
from media_preview_generator.processing.hdr_detection import (
    detect_zscale_colorspace_error as _detect_zscale_colorspace_error,
)
from tests.helpers.ffprobe_through_run import ffprobe_through_run  # noqa: F401 - a fixture
from tests.helpers.scripted_ffmpeg import _safe_keyframe_probe  # noqa: F401 - fixtures

pytestmark = pytest.mark.usefixtures("ffprobe_through_run")


class TestFFmpegProgressParsing:
    """Test FFmpeg progress line parsing."""

    def test_parse_ffmpeg_progress_line_duration(self):
        """Test parsing Duration line from FFmpeg."""
        line = "  Duration: 01:23:45.67, start: 0.000000, bitrate: 8000 kb/s"
        duration = parse_ffmpeg_progress_line(line, 0.0)

        # 1 hour + 23 minutes + 45.67 seconds
        expected = 3600 + (23 * 60) + 45.67
        assert abs(duration - expected) < 0.1

    # The size unit changed: "kB" up to FFmpeg 6, "KiB" since 7.
    @pytest.mark.parametrize(
        ("line", "expected"),
        [
            (
                "frame= 1234 fps=45.6 q=28.0 size=  12345kB time=00:12:34.56 bitrate= 123.4kbits/s speed=1.23x",
                (41.9, 754.56, 1800.0, "1.23x", pytest.approx(849.95, abs=0.01)),
            ),
            (
                "frame=   10 fps=0.0 q=4.0 size=    1024KiB time=00:15:00.00 bitrate=N/A speed= 100x elapsed=0:00:09.00",
                (50.0, 900.0, 1800.0, "100x", 9.0),
            ),
            # No speed yet: the time left is the video's own, as at 1x.
            (
                "frame=    1 fps=0.0 q=4.0 size=N/A time=00:15:00.00 bitrate=N/A speed=N/A",
                (50.0, 900.0, 1800.0, None, 900.0),
            ),
            (
                "frame= 9 fps=1.0 q=4.0 size=N/A time=00:31:00.00 bitrate=N/A speed=2.0x",
                (100.0, 1860.0, 1800.0, "2.0x", 0),
            ),
        ],
        ids=["ffmpeg-6", "ffmpeg-7", "no-speed-yet", "past-the-stated-length"],
    )
    def test_progress_line_reports_position_speed_and_time_left(self, line, expected):
        calls = []

        assert parse_ffmpeg_progress_line(line, 1800.0, lambda *values: calls.append(values)) == 1800.0

        assert calls == [expected]

    def test_progress_without_a_known_length_reports_the_position(self):
        calls = []

        parse_ffmpeg_progress_line("frame=1 time=00:00:10.00 speed=1.0x", None, lambda *values: calls.append(values))

        assert calls == [(0, 10.0, None, "1.0x", 0)]

    @pytest.mark.parametrize("line", ["frame=1 time=N/A speed=N/A", "[mjpeg @ 0x1] Warning"], ids=["no-time", "other"])
    def test_a_line_without_a_position_reports_nothing(self, line):
        calls = []

        parse_ffmpeg_progress_line(line, 100.0, lambda *values: calls.append(values))

        assert calls == []

    def test_parse_ffmpeg_progress_line_no_callback(self):
        """Test parsing without callback doesn't crash."""
        line = "frame= 100 fps=30.0 q=28.0 size=  1000kB time=00:00:10.00 bitrate= 800.0kbits/s speed=1.0x"
        result = parse_ffmpeg_progress_line(line, 100.0, None)
        assert result == 100.0


class TestDetectCodecError:
    """Test codec error detection for CPU fallback."""

    @pytest.mark.parametrize(
        "line",
        [
            "Unknown decoder 'av1'",
            "Decoder not found for codec",
            "No decoder for codec av1",
            "[hevc @ 0x55] No support for codec hevc profile 4.",
            "[AVHWDeviceContext @ 0x55] Unsupported codec id: 225",
            "[matroska @ 0x55] Could not find codec parameters for stream 0 (Video: hevc, none): unspecified size",
            "HARDWARE IS LACKING REQUIRED CAPABILITIES",
        ],
    )
    def test_detect_codec_error_stderr_patterns(self, line):
        assert _detect_codec_error(1, ["Input #0, matroska,webm, from 'a.mkv':", line]) is True

    @pytest.mark.parametrize(
        "lines",
        [
            [
                "[mov @ 0x55] Could not find codec parameters for stream 1 (Audio: none (av3a / 0x61337661)): unknown codec"
            ],
            ["[matroska @ 0x55] Could not find codec parameters for stream 2 (Subtitle: hdmv_pgs_subtitle (pgssub))"],
            # Two lines that would read as one phrase if they were joined.
            ["Error: could not find codec", "parameters for stream 0 (Video: hevc)"],
        ],
        ids=["audio", "subtitle", "split-over-two-lines"],
    )
    def test_a_line_about_another_stream_is_no_codec_error(self, lines):
        assert _detect_codec_error(1, lines) is False

    def test_detect_codec_error_exit_code_69(self):
        """Test detection via exit code 69 (max error rate)."""
        stderr_lines = ["Some generic error message"]
        result = _detect_codec_error(69, stderr_lines)
        assert result is True

    def test_detect_codec_error_exit_code_minus22(self):
        """Test detection via exit code -22 (EINVAL)."""
        stderr_lines = ["Some error"]
        result = _detect_codec_error(-22, stderr_lines)
        assert result is True

    def test_detect_codec_error_exit_code_234(self):
        """Test detection via exit code 234 (wrapped -22 on Unix)."""
        stderr_lines = ["Some error"]
        result = _detect_codec_error(234, stderr_lines)
        assert result is True

    def test_detect_codec_error_no_match(self):
        """Test that non-codec errors are not detected."""
        stderr_lines = ["File not found", "Permission denied"]
        result = _detect_codec_error(1, stderr_lines)
        assert result is False

    def test_detect_codec_error_success_exit_no_codec_error(self):
        """Test that success exit code doesn't trigger detection when no codec error in stderr."""
        stderr_lines = ["File processed successfully"]
        result = _detect_codec_error(0, stderr_lines)
        assert result is False


class TestDetectHwaccelRuntimeError:
    """Test GPU hardware accelerator runtime error detection."""

    def test_detect_vaapi_surface_sync_error(self):
        """Test detection of VAAPI surface sync failures (the exact crash from issue)."""
        stderr_lines = [
            "[AVHWFramesContext @ 0x146e00045d00] Failed to sync surface 0: 23 (internal decoding error).",
            "[h264 @ 0x55a542e23fc0] Failed to transfer data to output frame: -5.",
        ]
        assert _detect_hwaccel_runtime_error(stderr_lines) is True

    def test_detect_transfer_data_error(self):
        """Test detection of hw frame transfer failure."""
        stderr_lines = ["[h264 @ 0x55a5] Failed to transfer data to output frame: -5."]
        assert _detect_hwaccel_runtime_error(stderr_lines) is True

    def test_detect_avhwframescontext_error(self):
        """Test detection of generic AVHWFramesContext messages."""
        stderr_lines = ["[AVHWFramesContext @ 0xabc] Some unexpected error occurred"]
        assert _detect_hwaccel_runtime_error(stderr_lines) is True

    def test_no_match_on_avhwframescontext_debug_chatter(self):
        """A working VAAPI run at -loglevel debug names AVHWFramesContext on every surface it creates."""
        stderr_lines = [
            "[AVHWFramesContext @ 0x55d0c8a1b2c0] Created surface 0x4000000.",
            "[AVHWFramesContext @ 0x55d0c8a1b2c0] Direct mapping possible.",
            "[in @ 0x55d0c8a1c100] Error reading input: Input/output error",
        ]
        assert _detect_hwaccel_runtime_error(stderr_lines) is False

    def test_detect_cuda_error(self):
        """Test detection of CUDA decode errors."""
        stderr_lines = ["CUDA error: out of memory"]
        assert _detect_hwaccel_runtime_error(stderr_lines) is True

    def test_detect_cuvid_error(self):
        """Test detection of cuvid decode errors."""
        stderr_lines = ["cuvid decode error on frame 1234"]
        assert _detect_hwaccel_runtime_error(stderr_lines) is True

    def test_detect_failed_to_create_surface(self):
        """Test detection of surface creation failures."""
        stderr_lines = ["[vaapi @ 0x55a5] Failed to create surface"]
        assert _detect_hwaccel_runtime_error(stderr_lines) is True

    def test_detect_hwaccel_init_error(self):
        """Test detection of hwaccel initialisation errors."""
        stderr_lines = ["hwaccel initialisation returned error"]
        assert _detect_hwaccel_runtime_error(stderr_lines) is True

    @pytest.mark.parametrize(
        "line",
        [
            "[vist#0:0/h264 @ 0x630c] [dec:h264 @ 0x630c] Hardware device setup failed for decoder: Generic error in an "
            "external library",
            "Device setup failed for decoder on input stream #0:0 : Generic error in an external library",
        ],
        ids=["ffmpeg-7-and-later", "older-ffmpeg"],
    )
    def test_detect_a_gpu_that_cant_start_the_decode(self, line):
        """A container that lost its GPU: the decoder's GPU device can't be set up, and nothing decodes."""
        assert _detect_hwaccel_runtime_error([line]) is True

    def test_no_match_on_normal_errors(self):
        """Test that non-hwaccel errors are not detected."""
        stderr_lines = [
            "File not found",
            "Permission denied",
            "Conversion failed!",
            "Error while processing the decoded data",
        ]
        assert _detect_hwaccel_runtime_error(stderr_lines) is False

    def test_no_match_on_empty_lines(self):
        """Test that empty input returns False."""
        assert _detect_hwaccel_runtime_error([]) is False
        assert _detect_hwaccel_runtime_error(None) is False

    def test_case_insensitive_matching(self):
        """Test that patterns are matched case-insensitively."""
        stderr_lines = ["FAILED TO SYNC SURFACE 0: 23"]
        assert _detect_hwaccel_runtime_error(stderr_lines) is True

    @pytest.mark.parametrize(
        "line",
        [
            "[tonemap @ 0x55a5] Failed to enqueue kernel: -5.",
            "[hwmap @ 0x55a5] Failed to create CL image from surface 0x3 plane 0: -34.",
            "[AVHWDeviceContext @ 0x55a5] OpenCL error -5 while mapping frame",
            "FAILED TO ENQUEUE KERNEL: -5",
        ],
        ids=["enqueue-kernel", "cl-image", "opencl-error", "upper-case"],
    )
    def test_detect_opencl_filter_errors(self, line):
        """Intel and AMD tone-map Dolby Vision in OpenCL: its kernel and image errors are GPU errors (often exit
        251)."""
        assert _detect_hwaccel_runtime_error([line]) is True

    def test_no_match_on_opencl_debug_chatter(self):
        """At -loglevel debug a working OpenCL run names OpenCL on many lines; none of them is an error."""
        stderr_lines = [
            "[OpenCL @ 0x5617a0] 1 OpenCL platforms found.",
            '[OpenCL @ 0x5617a0] 1 OpenCL devices found on platform "Intel(R) OpenCL Graphics".',
            "[OpenCL @ 0x5617a0] 0.0: Intel(R) OpenCL Graphics / Intel(R) Arc(TM) A380 Graphics",
            "[OpenCL @ 0x5617a0] The cl_intel_va_api_media_sharing extension is required for QSV to OpenCL mapping.",
            "[OpenCL @ 0x5617a0] Maximum supported image size 16384x16384.",
            "Filter 'Parsed_tonemap_opencl_2' formats:",
            "  out[0] 'default': opencl",
            "[tonemap_opencl @ 0x7f3a10] Filter input: opencl, 3840x2160 (0).",
        ]
        assert _detect_hwaccel_runtime_error(stderr_lines) is False


class TestDetectZscaleColorspaceError:
    """Test zscale colorspace error detection in stderr."""

    def test_detects_no_path_between_colorspaces(self) -> None:
        lines = [
            "[Parsed_zscale_1 @ 0x55eb] code 3074: no path between colorspaces",
            "Last message repeated 31 times",
        ]
        assert _detect_zscale_colorspace_error(lines) is True

    def test_detects_generic_error_from_zscale(self) -> None:
        lines = [
            "[vf#0:0 @ 0x55eb] Error while filtering: Generic error in an external library",
            "zscale: Generic error in an external library",
        ]
        assert _detect_zscale_colorspace_error(lines) is True

    def test_detects_bracketed_parsed_zscale_filter(self) -> None:
        """FFmpeg logs [Parsed_zscale_1 @ 0x...] without bare 'zscale:' prefix."""
        lines = [
            "[Parsed_zscale_1 @ 0x55eb] Generic error in an external library",
        ]
        assert _detect_zscale_colorspace_error(lines) is True

    def test_detects_bracketed_vf_zscale_filter(self) -> None:
        """FFmpeg logs [vf#0:0/zscale @ 0x...] variant."""
        lines = [
            "[vf#0:0/zscale @ 0x5f3a928] Generic error in an external library",
        ]
        assert _detect_zscale_colorspace_error(lines) is True

    def test_no_match_on_unrelated_error(self) -> None:
        lines = ["Permission denied", "No such file or directory"]
        assert _detect_zscale_colorspace_error(lines) is False

    def test_empty_lines(self) -> None:
        assert _detect_zscale_colorspace_error([]) is False
        assert _detect_zscale_colorspace_error(None) is False


class TestDetectDolbyVisionRPUError:
    """Unit tests for _detect_dolby_vision_rpu_error."""

    def test_detects_multiple_rpus(self) -> None:
        lines = ["Multiple Dolby Vision RPUs found in one AU"]
        assert _detect_dolby_vision_rpu_error(lines) is True

    def test_detects_multiple_rpus_with_skipping(self) -> None:
        lines = ["multiple dolby vision rpus found in one au. skipping previous."]
        assert _detect_dolby_vision_rpu_error(lines) is True

    def test_case_insensitive(self) -> None:
        lines = ["MULTIPLE DOLBY VISION RPUS FOUND IN ONE AU"]
        assert _detect_dolby_vision_rpu_error(lines) is True

    def test_no_match_on_unrelated(self) -> None:
        lines = ["Codec error: unsupported codec"]
        assert _detect_dolby_vision_rpu_error(lines) is False

    def test_empty_input(self) -> None:
        assert _detect_dolby_vision_rpu_error([]) is False
        assert _detect_dolby_vision_rpu_error(None) is False


class TestSaveFFmpegFailureLog:
    """Unit tests for save_ffmpeg_failure_log."""

    def test_creates_log_file(self, tmp_path, monkeypatch) -> None:
        """Log file is created with expected content."""
        log_dir = str(tmp_path)
        monkeypatch.setenv("CONFIG_DIR", log_dir)

        save_ffmpeg_failure_log("/media/test.mkv", 187, ["error line 1", "error line 2"])

        ffmpeg_log_dir = tmp_path / "logs" / "ffmpeg_failures"
        log_files = list(ffmpeg_log_dir.glob("*.log"))
        assert len(log_files) == 1

        content = log_files[0].read_text(encoding="utf-8")
        assert "file: /media/test.mkv" in content
        assert "exit_code: 187" in content
        assert "signal_killed: False" in content
        assert "exit_diagnosis: high_exit_non_signal" in content
        assert "error line 1" in content
        assert "error line 2" in content

    def test_caps_at_500_files(self, tmp_path, monkeypatch) -> None:
        """The oldest log goes, so the folder keeps 500."""
        monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
        ffmpeg_log_dir = tmp_path / "logs" / "ffmpeg_failures"
        ffmpeg_log_dir.mkdir(parents=True)
        an_hour_ago = time.time() - 3600
        for i in range(500):
            log = ffmpeg_log_dir / f"old_{i:04d}.log"
            log.write_text("old")
            os.utime(log, (an_hour_ago + i, an_hour_ago + i))

        save_ffmpeg_failure_log("/media/new.mkv", 1, ["new error"])

        names = {log.name for log in ffmpeg_log_dir.glob("*.log")}
        assert len(names) == 500
        assert "old_0000.log" not in names
        assert "old_0001.log" in names
        assert any("new" in name for name in names - {f"old_{i:04d}.log" for i in range(500)})

    def test_handles_oserror_gracefully(self, monkeypatch, tmp_path) -> None:
        """OSError during directory creation is swallowed."""
        blocker = tmp_path / "blocker"
        blocker.write_text("a file, so no directory can be created beneath it")
        monkeypatch.setenv("CONFIG_DIR", str(blocker / "config"))

        save_ffmpeg_failure_log("/media/test.mkv", 1, ["error"])

        assert blocker.read_text() == "a file, so no directory can be created beneath it"
        assert not (blocker / "config").exists()


class TestDiagnoseFFmpegExitCode:
    """Unit tests for diagnose_ffmpeg_exit_code."""

    @pytest.mark.parametrize(
        ("returncode", "expected"),
        [
            (0, "success"),
            (129, "signal:SIGHUP"),
            (130, "signal:SIGINT"),
            (137, "signal:SIGKILL"),
            (143, "signal:SIGTERM"),
            (251, "io_error"),
            (187, "high_exit_non_signal"),
            (-15, "signal:SIGTERM"),
            (1, "error"),
        ],
    )
    def test_classifies_exit_codes(self, returncode: int, expected: str) -> None:
        assert diagnose_ffmpeg_exit_code(returncode) == expected


class TestVerifyTmpFolderHealth:
    """Unit tests for verify_tmp_folder_health."""

    def test_returns_healthy_for_writable_directory(self, tmp_path) -> None:
        ok, messages = verify_tmp_folder_health(str(tmp_path))
        assert ok is True
        assert messages == []

    def test_returns_error_for_unwritable_directory(self, tmp_path) -> None:
        with patch("builtins.open", side_effect=OSError("read-only")):
            ok, messages = verify_tmp_folder_health(str(tmp_path))
        assert ok is False
        assert messages
        assert "not writable" in messages[0].lower()

    def test_warns_when_disk_space_low(self, tmp_path) -> None:
        with patch("shutil.disk_usage") as mock_usage:
            mock_usage.return_value = MagicMock(free=0)
            ok, messages = verify_tmp_folder_health(str(tmp_path), min_free_mb=1)
        assert ok is True
        assert messages
        assert "low free space" in messages[0].lower()


class TestFailureScope:
    """Per-job failure scoping — verifies concurrent jobs can't cross-contaminate
    each other's failure summaries.
    """

    def test_record_outside_scope_is_dropped(self, loguru_caplog):
        """Records written with no active scope are logged and discarded."""
        before = {job: list(records) for job, records in failures_mod._failures_by_job.items()}

        record_failure("/tmp/stray.mkv", 1, "noise", worker_type="GPU")

        assert failures_mod._failures_by_job == before
        assert any(r.levelname == "WARNING" and "/tmp/stray.mkv" in r.message for r in loguru_caplog.records)

    def test_scope_isolates_records_per_job(self):
        """Records written inside scope A must not appear inside scope B."""
        with failure_scope("job-A"):
            record_failure("/tmp/a.mkv", 1, "A failure", worker_type="GPU")
            assert [f["file"] for f in get_failures()] == ["/tmp/a.mkv"]
            clear_failures()

        with failure_scope("job-B"):
            assert get_failures() == []
            record_failure("/tmp/b.mkv", 2, "B failure", worker_type="CPU")
            assert [f["file"] for f in get_failures()] == ["/tmp/b.mkv"]
            clear_failures()

    def test_concurrent_scopes_in_different_threads(self):
        """Two threads inside two scopes never see each other's records.

        Simulates the real bug: job A's worker thread records failures
        concurrently with job B's job-runner thread calling ``get_failures``.
        """
        import threading

        ready_a = threading.Event()
        ready_b = threading.Event()
        proceed = threading.Event()
        results: dict = {}

        def thread_a():
            with failure_scope("job-A"):
                record_failure("/tmp/a.mkv", 1, "A failure")
                ready_a.set()
                proceed.wait()
                results["A"] = get_failures()
                clear_failures()

        def thread_b():
            with failure_scope("job-B"):
                record_failure("/tmp/b.mkv", 2, "B failure")
                ready_b.set()
                proceed.wait()
                results["B"] = get_failures()
                clear_failures()

        ta = threading.Thread(target=thread_a)
        tb = threading.Thread(target=thread_b)
        ta.start()
        tb.start()
        ready_a.wait()
        ready_b.wait()
        proceed.set()
        ta.join()
        tb.join()

        assert [f["file"] for f in results["A"]] == ["/tmp/a.mkv"]
        assert [f["file"] for f in results["B"]] == ["/tmp/b.mkv"]

    def test_scope_nested_same_job_shares_bucket(self):
        """Re-entering the same job_id on a different call site (e.g. a
        worker thread vs the dispatcher thread) must operate on the same
        shared bucket so the dispatcher's ``get_failures`` sees what the
        worker recorded.
        """
        import threading

        def worker():
            with failure_scope("job-X"):
                record_failure("/tmp/x.mkv", 99, "worker-side", worker_type="GPU")

        with failure_scope("job-X"):
            t = threading.Thread(target=worker)
            t.start()
            t.join()
            failures = get_failures()
            assert [f["file"] for f in failures] == ["/tmp/x.mkv"]
            clear_failures()

    def test_clear_failures_only_drops_current_scope(self):
        """clear_failures must only drop the current scope's bucket,
        leaving records for other concurrently-tracked jobs intact.
        """
        with failure_scope("job-keep"):
            record_failure("/tmp/keep.mkv", 1, "keep me")

        with failure_scope("job-drop"):
            record_failure("/tmp/drop.mkv", 1, "drop me")
            clear_failures()
            assert get_failures() == []

        with failure_scope("job-keep"):
            assert [f["file"] for f in get_failures()] == ["/tmp/keep.mkv"]
            clear_failures()
