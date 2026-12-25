"""BIF packing, FFmpeg command lines, progress parsing, HDR detection and the retry tiers of
``processing/generator.py`` and ``processing/ffmpeg_runner.py``."""

import contextlib
import itertools
import json
import os
import shutil
import signal
import struct
import subprocess
import time
import xml.etree.ElementTree as ET
from typing import NamedTuple
from unittest.mock import MagicMock, patch

import pytest
from loguru import logger

from media_preview_generator.gpu import VulkanProbeResult
from media_preview_generator.processing import failures as failures_mod
from media_preview_generator.processing import generator
from media_preview_generator.processing.bif_writer import generate_bif
from media_preview_generator.processing.failures import clear_failures, failure_scope, get_failures, record_failure
from media_preview_generator.processing.ffmpeg_exits import (
    FFMPEG_STALL_TIMEOUT_SEC,
    STALL_WATCHDOG_LINE,
    CancellationError,
    CodecNotSupportedError,
    _detect_codec_error,
    _detect_hwaccel_runtime_error,
    diagnose_ffmpeg_exit_code,
)
from media_preview_generator.processing.ffmpeg_output import (
    parse_ffmpeg_progress_line,
    save_ffmpeg_failure_log,
    verify_tmp_folder_health,
)
from media_preview_generator.processing.filter_chain import (
    DV5_PATH_APPLE_VIDEOTOOLBOX,
    DV5_PATH_INTEL_OPENCL,
    DV5_PATH_LIBPLACEBO,
    DV5_PATH_NVIDIA_CUDA,
    DV5_PATH_VAAPI_VULKAN,
    build_dv5_vf,
)
from media_preview_generator.processing.generator import generate_images
from media_preview_generator.processing.hdr_detection import (
    detect_dolby_vision_rpu_error as _detect_dolby_vision_rpu_error,
)
from media_preview_generator.processing.hdr_detection import (
    detect_zscale_colorspace_error as _detect_zscale_colorspace_error,
)
from media_preview_generator.processing.hdr_detection import dynamic_range, is_hdr_transfer
from media_preview_generator.processing.hdr_detection import is_dolby_vision as _is_dolby_vision
from media_preview_generator.processing.keyframes import video_duration_seconds
from media_preview_generator.processing.media_details import _video_details_from_ffprobe, read_media_info
from tests.helpers.ffprobe_through_run import ffprobe_through_run  # noqa: F401 - a fixture
from tests.helpers.skips import needs_ffmpeg

pytestmark = pytest.mark.usefixtures("ffprobe_through_run")


@pytest.fixture(autouse=True)
def _safe_keyframe_probe(monkeypatch):
    """Patch the issue-#238 keyframe probe + duplicate-check to safe
    no-op defaults for the duration of every test in this file.

    The probe and the post-extract validator were added in the fix for
    duplicate-thumbnail bugs on files whose keyframe spacing exceeds
    the user's thumbnail interval.  In production they call ffprobe
    and hash JPGs on disk; in these tests neither is realistic — the
    video path is fake and ``subprocess.run`` is a blanket MagicMock.
    Letting the real probe run here would always return ``None``
    (unsafe) and force the no-skip-frame retry path, breaking every
    assertion about the first attempt's command shape.

    The dedicated probe behaviour itself is covered in
    ``test_processing_keyframe_probe.py``.
    """
    from media_preview_generator.processing import generator as _gen

    monkeypatch.setattr(_gen, "probe_max_keyframe_gap", lambda *_a, **_kw: 0.5)
    monkeypatch.setattr(_gen, "has_duplicate_thumbnails", lambda *_a, **_kw: False)


_HARDWARE_VULKAN = VulkanProbeResult(device="Quadro P4000 (NVIDIA)", is_software=False)


class FfmpegRun(NamedTuple):
    """One scripted FFmpeg run."""

    returncode: int | None = 0  # None: it never exits on its own, so only the app can end it
    stderr: str = ""
    frames: int | None = None  # None: one thumbnail when it exits 0, none otherwise
    waits: tuple = ()  # what each proc.wait() does, when a test needs one to time out


class Generated(NamedTuple):
    """What one ``generate_images`` call did."""

    result: object  # its return value, or the CancellationError or CodecNotSupportedError it raised
    commands: list[list[str]]
    popen_kwargs: list[dict]
    processes: list[MagicMock]
    messages: list[str]  # "LEVEL - message", DEBUG and up
    thumbnails: list[str]  # the .jpg names left in the output folder
    tonemap_cuda_probe: MagicMock

    @property
    def vf(self) -> str:
        """The first run's filter chain."""
        return _after(self.commands[0], "-vf")


def _after(args: list[str], flag: str) -> str:
    return args[args.index(flag) + 1]


def generate(
    mock_config,
    output_folder: str,
    *,
    gpu: str | None = None,
    device: str | None = None,
    video: str = "/test/video.mkv",
    hdr_format: str | None = None,
    transfer: str | None = None,
    duration_ms: int = 5_000,  # one thumbnail's worth, so a fast pass that makes one isn't short
    runs: tuple[FfmpegRun, ...] = (FfmpegRun(),),
    matrix: tuple[int, ...] | None = None,
    turn_probes: list | None = None,
    vulkan: VulkanProbeResult = _HARDWARE_VULKAN,
    tonemap_cuda: bool = False,
    tonemap_videotoolbox: bool = False,
    patches: dict[str, object] | None = None,
    progress_callback=None,
    cancel_check=None,
    cancel_after_runs: int | None = None,
    pause_check=None,
) -> Generated:
    """Run the real ``generate_images`` and FFmpeg runner with a fake ``Popen`` that plays ``runs`` in turn.

    The fake writes each run's thumbnails and stderr where the real FFmpeg would. Runs past the end of ``runs``
    behave as its last one.

    Args:
        matrix: The display matrix ffprobe answers with; ``turn_probes`` collects the commands that asked for it.
        patches: Return values for ``processing.generator`` functions, by name.
        cancel_after_runs: ``cancel_check`` turns True once this many FFmpeg runs have started.
    """
    commands: list[list[str]] = []
    popen_kwargs: list[dict] = []
    processes: list[MagicMock] = []

    def popen(args, **kwargs):
        run = runs[min(len(commands), len(runs) - 1)]
        commands.append(args)
        popen_kwargs.append(kwargs)
        frames = run.frames if run.frames is not None else int(run.returncode == 0)
        for i in range(1, frames + 1):
            with open(os.path.join(output_folder, f"img-{i:06d}.jpg"), "wb") as fh:
                fh.write(b"\xff\xd8\xff")
        kwargs["stderr"].write(run.stderr)
        kwargs["stderr"].flush()
        proc = MagicMock(pid=4242, returncode=-9 if run.returncode is None else run.returncode)
        proc.poll.return_value = run.returncode
        if run.waits:
            proc.wait.side_effect = list(run.waits)
        processes.append(proc)
        return proc

    def probe(cmd, *_args, **_kwargs):
        stdout = ""
        if "stream_side_data=displaymatrix" in cmd:
            stdout = _ffprobe_side_data(matrix)
            if turn_probes is not None:
                turn_probes.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout)

    if cancel_after_runs is not None:

        def cancel_check():
            return len(commands) >= cancel_after_runs

    # MaxCLL taken as the tone mapper's npl made thumbnails dark, so every track here states one.
    track = MagicMock(
        hdr_format=hdr_format,
        transfer_characteristics=transfer,
        duration=duration_ms,
        maximum_content_light_level="1000",
    )
    messages: list[str] = []
    sink = logger.add(messages.append, format="{level} - {message}", level="DEBUG")
    extra = contextlib.ExitStack()
    try:
        with (
            extra,
            patch("media_preview_generator.processing.media_details.MediaInfo") as mediainfo,
            patch("subprocess.Popen", side_effect=popen),
            patch("subprocess.run", side_effect=probe),
            patch("media_preview_generator.gpu.vulkan_probe.get_vulkan_device_info", return_value=vulkan),
            patch("media_preview_generator.gpu.vulkan_probe.get_vulkan_env_overrides", return_value={}),
            patch(
                "media_preview_generator.gpu.ffmpeg_capabilities.ffmpeg_has_tonemap_cuda_dovi",
                return_value=tonemap_cuda,
            ) as cuda_probe,
            patch(
                "media_preview_generator.gpu.ffmpeg_capabilities.ffmpeg_has_tonemap_videotoolbox_dovi",
                return_value=tonemap_videotoolbox,
            ),
        ):
            for name, value in (patches or {}).items():
                extra.enter_context(patch(f"{generator.__name__}.{name}", return_value=value))
            mediainfo.parse.return_value = MagicMock(video_tracks=[track])
            try:
                result = generate_images(
                    video,
                    output_folder,
                    gpu,
                    device,
                    mock_config,
                    progress_callback,
                    cancel_check=cancel_check,
                    pause_check=pause_check,
                )
            except (CancellationError, CodecNotSupportedError) as exc:
                result = exc
    finally:
        logger.remove(sink)
    thumbnails = sorted(name for name in os.listdir(output_folder) if name.endswith(".jpg"))
    return Generated(result, commands, popen_kwargs, processes, messages, thumbnails, cuda_probe)


class TestBIFGeneration:
    """Test BIF file generation."""

    def test_generate_bif_creates_valid_structure(self, tmp_path):
        """Test that BIF file has correct binary structure."""
        # Create test thumbnails
        for i in range(3):
            timestamp = i * 5
            img_path = os.path.join(str(tmp_path), f"{timestamp:010d}.jpg")
            with open(img_path, "wb") as f:
                f.write(b"\xff\xd8\xff")

        # Generate BIF
        bif_path = os.path.join(str(tmp_path), "test.bif")
        generate_bif(bif_path, str(tmp_path), frame_interval=5)

        # Verify BIF file exists
        assert os.path.exists(bif_path)

        # Verify BIF magic bytes
        with open(bif_path, "rb") as f:
            magic = list(f.read(8))
            assert magic == [0x89, 0x42, 0x49, 0x46, 0x0D, 0x0A, 0x1A, 0x0A]

            # Check version
            version = struct.unpack("<I", f.read(4))[0]
            assert version == 0

            # Check image count
            image_count = struct.unpack("<I", f.read(4))[0]
            assert image_count == 3

            # Check frame interval (5 seconds = 5000ms)
            frame_interval = struct.unpack("<I", f.read(4))[0]
            assert frame_interval == 5000

    def test_generate_bif_index_table(self, tmp_path):
        """Test that BIF index table has correct offsets."""
        # Create thumbnails with known sizes
        thumbnail_sizes = []
        for i in range(5):
            timestamp = i * 5
            img_path = os.path.join(str(tmp_path), f"{timestamp:010d}.jpg")
            data = b"\xff\xd8\xff" + (b"X" * (100 * (i + 1)))
            with open(img_path, "wb") as f:
                f.write(data)
            thumbnail_sizes.append(len(data))

        bif_path = os.path.join(str(tmp_path), "test.bif")
        generate_bif(bif_path, str(tmp_path), frame_interval=5)

        # Verify index table
        with open(bif_path, "rb") as f:
            f.seek(64)  # Start of index table

            # Check each index entry
            expected_offset = 64 + (8 * 6)  # Header + index table (5 entries + end marker)
            for timestamp in range(5):
                ts = struct.unpack("<I", f.read(4))[0]
                offset = struct.unpack("<I", f.read(4))[0]

                assert ts == timestamp
                assert offset == expected_offset
                expected_offset += thumbnail_sizes[timestamp]

            # Check end marker
            end_ts = struct.unpack("<I", f.read(4))[0]
            end_offset = struct.unpack("<I", f.read(4))[0]
            assert end_ts == 0xFFFFFFFF
            assert end_offset == expected_offset

    def test_generate_bif_embedded_images(self, tmp_path):
        """Test that actual image data is embedded in BIF."""
        # Create thumbnail with recognizable content
        test_data = b"\xff\xd8\xff" + b"TEST_IMAGE_DATA_12345"
        img_path = os.path.join(str(tmp_path), "0000000000.jpg")
        with open(img_path, "wb") as f:
            f.write(test_data)

        bif_path = os.path.join(str(tmp_path), "test.bif")
        generate_bif(bif_path, str(tmp_path), frame_interval=5)

        # Verify image data is embedded
        with open(bif_path, "rb") as f:
            content = f.read()
            assert b"TEST_IMAGE_DATA_12345" in content
            assert test_data in content

    def test_generate_bif_empty_directory(self, tmp_path):
        """No thumbnails, no BIF: Plex and Emby would take an empty one as a finished preview."""
        bif_path = os.path.join(str(tmp_path), "empty.bif")
        with pytest.raises(ValueError, match="no thumbnails"):
            generate_bif(bif_path, str(tmp_path), frame_interval=5)

        assert not os.path.exists(bif_path)

    def test_generate_bif_frame_interval(self, tmp_path):
        """Test that frame interval is correctly converted to milliseconds."""
        img_path = os.path.join(str(tmp_path), "0000000000.jpg")
        with open(img_path, "wb") as f:
            f.write(b"\xff\xd8\xff")

        bif_path = os.path.join(str(tmp_path), "test.bif")
        generate_bif(bif_path, str(tmp_path), frame_interval=10)

        with open(bif_path, "rb") as f:
            f.seek(16)  # Skip magic + version + count
            frame_interval = struct.unpack("<I", f.read(4))[0]
            assert frame_interval == 10000  # 10 seconds = 10000ms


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


_RPU_ERROR = "Multiple Dolby Vision RPUs found in one AU. Skipping previous.\n"


class TestGenerateImages:
    """Test thumbnail generation with FFmpeg."""

    def test_generate_images_calls_ffmpeg(self, tmp_path, mock_config):
        """Test that generate_images calls FFmpeg with correct arguments."""
        ran = generate(mock_config, str(tmp_path), video="/test/video.mp4")

        (args,) = ran.commands
        assert args[0] == mock_config.ffmpeg_path, f"FFmpeg binary should be argv[0]; got {args[0]!r} (full: {args!r})"
        assert _after(args, "-i") == "/test/video.mp4"
        # A regression that writes to a system location is caught.
        assert str(tmp_path) in args[-1], f"FFmpeg output {args[-1]!r} not under {str(tmp_path)!r}"

    def test_ffmpeg_stall_timeout_kills_process(self, tmp_path, mock_config):
        """When FFmpeg produces no progress for FFMPEG_STALL_TIMEOUT_SEC, process is killed."""
        # Every clock read is one stall timeout later than the last, so the first check trips the watchdog.
        clock = MagicMock(time_ns=time.time_ns)
        clock.monotonic.side_effect = itertools.count(step=FFMPEG_STALL_TIMEOUT_SEC + 1)

        with patch("media_preview_generator.processing.ffmpeg_runner.time", clock):
            ran = generate(mock_config, str(tmp_path), runs=(FfmpegRun(returncode=None),))

        assert ran.result[0] is False
        # The stall ends the cascade: no rerun without skip_frame on the same stuck mount
        (proc,) = ran.processes
        proc.kill.assert_called_once_with()
        # Bounded: a process stuck on a dead mount must not hang the worker.
        proc.wait.assert_called_once_with(timeout=5)

    def test_generate_images_gpu_nvidia(self, tmp_path, mock_config):
        """Test NVIDIA GPU arguments are added."""
        (args,) = generate(mock_config, str(tmp_path), gpu="NVIDIA", device="cuda").commands

        assert _after(args, "-hwaccel") == "cuda"
        # Generic "cuda" (no index suffix) must NOT add -hwaccel_device.
        assert "-hwaccel_device" not in args
        assert _after(args, "-i") == "/test/video.mkv"

    def test_generate_images_gpu_nvidia_indexed_device(self, tmp_path, mock_config):
        """cuda:N device path emits -hwaccel_device N (issue #221)."""
        (args,) = generate(mock_config, str(tmp_path), gpu="NVIDIA", device="cuda:1").commands

        assert _after(args, "-hwaccel") == "cuda"
        assert _after(args, "-hwaccel_device") == "1"

    def test_generate_images_gpu_amd(self, tmp_path, mock_config):
        """Test AMD VAAPI arguments are added."""
        (args,) = generate(mock_config, str(tmp_path), gpu="AMD", device="/dev/dri/renderD128").commands

        assert _after(args, "-hwaccel") == "vaapi"
        assert _after(args, "-hwaccel_device") == "/dev/dri/renderD128"
        assert _after(args, "-i") == "/test/video.mkv"

    def test_generate_images_cpu_only(self, tmp_path, mock_config):
        """Test CPU-only processing without hwaccel."""
        (args,) = generate(mock_config, str(tmp_path)).commands

        assert "-hwaccel" not in args

    def test_generate_images_renames_files(self, tmp_path, mock_config):
        """Test that images are renamed from img-XXXXXX.jpg to timestamp.jpg."""
        ran = generate(mock_config, str(tmp_path), runs=(FfmpegRun(frames=3),))

        # Named by the second each frame shows, which is what the BIF packer expects (one every 5 s here).
        assert ran.thumbnails == ["0000000000.jpg", "0000000005.jpg", "0000000010.jpg"]

    def test_generate_images_reports_ffmpegs_progress_to_the_callback(self, tmp_path, mock_config):
        stderr = (
            "  Duration: 00:10:00.00, start: 0.000000, bitrate: 8000 kb/s\n"
            "frame=   60 fps=30 q=4.0 size=N/A time=00:05:00.00 bitrate=N/A speed=2.0x\n"
        )
        progress = MagicMock()

        generate(mock_config, str(tmp_path), runs=(FfmpegRun(stderr=stderr),), progress_callback=progress)

        reported = [(c.args[0], c.args[3], c.kwargs["media_file"]) for c in progress.call_args_list]
        assert (50.0, "2.0x", "/test/video.mkv") in reported, reported

    def test_generate_images_raises_codec_error_in_gpu_context(self, tmp_path, mock_config):
        """Test that CodecNotSupportedError is raised when GPU fails with codec error."""
        # Two of a ten-minute video's thumbnails: too few to publish.
        ran = generate(mock_config, str(tmp_path), gpu="NVIDIA", duration_ms=600_000, runs=(FfmpegRun(69, frames=2),))

        assert isinstance(ran.result, CodecNotSupportedError)
        assert "GPU processing failed" in str(ran.result)
        assert ran.result.kind == "codec"
        assert len(ran.commands) == 2, "the keyframe-only run and the full decode, both on the GPU"
        assert ran.thumbnails == [], "frames left on disk would be counted by the publisher"

    def test_generate_images_hands_an_unnamed_gpu_failure_to_the_cpu(self, tmp_path, mock_config):
        """A GPU failure with no codec error behind it still gets its try on the CPU."""
        ran = generate(mock_config, str(tmp_path), gpu="NVIDIA", runs=(FfmpegRun(1),))

        assert isinstance(ran.result, CodecNotSupportedError)
        assert ran.result.kind == "hwaccel"
        assert len(ran.commands) == 2, "the keyframe-only run and the full decode, both on the GPU"

    def test_generate_images_dolby_vision_rpu_error_retries_with_dv_safe_filter_on_gpu(self, tmp_path, mock_config):
        """DV RPU parsing errors should trigger a third DV-safe (fps+scale) FFmpeg run on GPU before CPU handoff."""
        ran = generate(
            mock_config,
            str(tmp_path),
            gpu="NVIDIA",
            hdr_format="HDR10",
            runs=(FfmpegRun(187, _RPU_ERROR), FfmpegRun(187, _RPU_ERROR), FfmpegRun()),
        )

        success, image_count, hw_used, *_ = ran.result
        assert (success, image_count, hw_used) == (True, 1, True)
        assert len(ran.commands) == 3  # skip + no-skip + DV-safe retry
        # On NVIDIA the DV-safe retry keeps the GPU-scale win from issue #218.
        vf = _after(ran.commands[2], "-vf")
        assert "scale_cuda=w=320:h=240:force_original_aspect_ratio=decrease" in vf
        assert "hwdownload" in vf
        assert "zscale" not in vf
        assert "tonemap" not in vf

    def test_generate_images_dolby_vision_rpu_error_cpu_returns_failure(self, tmp_path, mock_config):
        """DV RPU parsing errors on CPU should fail cleanly without raising CodecNotSupportedError."""
        ran = generate(mock_config, str(tmp_path), runs=(FfmpegRun(187, _RPU_ERROR),))

        success, image_count, hw_used, *_ = ran.result
        assert (success, image_count, hw_used) == (False, 0, False)
        assert len(ran.commands) == 3

    def test_generate_images_dolby_vision_rpu_error_retries_with_dv_safe_filter_on_cpu(self, tmp_path, mock_config):
        """DV RPU parsing errors should trigger a third DV-safe (fps+scale) FFmpeg run on CPU."""
        ran = generate(
            mock_config,
            str(tmp_path),
            hdr_format="HDR10",
            runs=(FfmpegRun(187, _RPU_ERROR), FfmpegRun(187, _RPU_ERROR), FfmpegRun()),
        )

        success, image_count, hw_used, *_ = ran.result
        assert (success, image_count, hw_used) == (True, 1, False)
        assert len(ran.commands) == 3
        vf = _after(ran.commands[2], "-vf")
        assert "scale=w=320:h=240:force_original_aspect_ratio=decrease" in vf
        assert "zscale" not in vf
        assert "tonemap" not in vf


class TestDetailsMediaInfoCantRead:
    """A tag MediaInfo writes into its XML as it is (U+FFFF in a title) makes pymediainfo raise ``ParseError``; FFmpeg
    reads the file fine, so it gets its thumbnails without the details rather than failing."""

    def test_the_file_gets_its_thumbnails_and_one_warning_naming_it(
        self, video_mediainfo_cant_read, mock_config, tmp_path
    ):
        mock_config.ffmpeg_path = shutil.which("ffmpeg")
        mock_config.thumbnail_interval = 1
        warnings: list[str] = []
        sink = logger.add(lambda m: warnings.append(m.record["message"]), level="WARNING")
        try:
            with failure_scope("mediainfo-cant-read"):
                success, image_count, *_ = generate_images(
                    video_mediainfo_cant_read, str(tmp_path / "frames"), None, None, mock_config
                )
        finally:
            logger.remove(sink)
        assert success and image_count >= 3
        assert len(os.listdir(tmp_path / "frames")) == image_count
        assert len(warnings) == 1 and video_mediainfo_cant_read in warnings[0], warnings


class TestDetailsMediaInfoCantReadKeepsHdr:
    """When MediaInfo's answer can't be read, ffprobe still tells an HDR file from an SDR one."""

    def test_hdr10_clip_is_still_seen_as_hdr(self, hdr10_video_mediainfo_cant_read):
        track = read_media_info(hdr10_video_mediainfo_cant_read).video_tracks[0]
        assert is_hdr_transfer(track.transfer_characteristics)

    def test_hdr10_clip_gets_the_tone_mapping_path(self, hdr10_video_mediainfo_cant_read, mock_config, tmp_path):
        mock_config.ffmpeg_path = shutil.which("ffmpeg")
        mock_config.thumbnail_interval = 1
        infos: list[str] = []
        sink = logger.add(lambda m: infos.append(m.record["message"]), level="INFO")
        try:
            with failure_scope("mediainfo-cant-read-hdr"):
                success, *_ = generate_images(
                    hdr10_video_mediainfo_cant_read, str(tmp_path / "frames"), None, None, mock_config
                )
        finally:
            logger.remove(sink)
        assert success
        assert any("HDR transfer detected" in m for m in infos), infos

    @pytest.mark.parametrize(
        "side_data,expected",
        [
            pytest.param(
                [{"dv_profile": 5, "dv_bl_signal_compatibility_id": 0}],
                {"HDR_format": "Dolby Vision", "HDR_Format_Profile": "dvhe.05"},
                id="dv-p5",
            ),
            pytest.param(
                [{"dv_profile": 8, "dv_bl_signal_compatibility_id": 1}],
                {"HDR_format": "Dolby Vision", "HDR_Format_Profile": "dvhe.08", "Transfer_characteristics": "PQ"},
                id="dv-p8-hdr10-base",
            ),
        ],
    )
    def test_side_data_is_mapped_to_mediainfo_fields(self, side_data, expected):
        stream = json.dumps({"streams": [{"color_transfer": "unknown", "side_data_list": side_data}]})
        with patch("media_preview_generator.processing.media_details.ffprobe_output", return_value=stream):
            assert _video_details_from_ffprobe("x.mkv") == expected

    @pytest.mark.parametrize(
        "color_transfer,compat_id,expected",
        [
            pytest.param(
                "bt709",
                1,
                {"HDR_format": "Dolby Vision", "HDR_Format_Profile": "dvhe.08", "Transfer_characteristics": "BT.709"},
                id="sdr-curve-beats-compat-id",
            ),
            pytest.param(
                "smpte2084",
                0,
                {"HDR_format": "Dolby Vision", "HDR_Format_Profile": "dvhe.08", "Transfer_characteristics": "PQ"},
                id="pq",
            ),
            pytest.param(
                "bt2020-10",
                4,
                {"HDR_format": "Dolby Vision", "HDR_Format_Profile": "dvhe.08", "Transfer_characteristics": "HLG"},
                id="curve-not-in-table-is-undeclared",
            ),
            pytest.param(
                "unspecified",
                0,
                {"HDR_format": "Dolby Vision", "HDR_Format_Profile": "dvhe.08"},
                id="p5-unspecified",
            ),
            pytest.param(None, 0, {"HDR_format": "Dolby Vision", "HDR_Format_Profile": "dvhe.08"}, id="p5-absent"),
            pytest.param(
                None,
                1,
                {"HDR_format": "Dolby Vision", "HDR_Format_Profile": "dvhe.08", "Transfer_characteristics": "PQ"},
                id="p81-absent",
            ),
        ],
    )
    def test_the_streams_declared_transfer_beats_the_dv_compatibility_id(self, color_transfer, compat_id, expected):
        stream = {"side_data_list": [{"dv_profile": 8, "dv_bl_signal_compatibility_id": compat_id}]}
        if color_transfer is not None:
            stream["color_transfer"] = color_transfer
        with patch(
            "media_preview_generator.processing.media_details.ffprobe_output",
            return_value=json.dumps({"streams": [stream]}),
        ):
            assert _video_details_from_ffprobe("x.mkv") == expected

    @pytest.mark.parametrize(
        "ffprobe_name,mediainfo_name",
        [
            ("smpte170m", "BT.601"),
            ("bt470m", "BT.470 System M"),
            ("bt470bg", "BT.470 System B/G"),
            ("smpte240m", "SMPTE 240M"),
            ("iec61966-2-1", "sRGB/sYCC"),
        ],
    )
    def test_other_sdr_curves_use_mediainfos_names(self, ffprobe_name, mediainfo_name):
        stream = {"color_transfer": ffprobe_name}
        with patch(
            "media_preview_generator.processing.media_details.ffprobe_output",
            return_value=json.dumps({"streams": [stream]}),
        ):
            assert _video_details_from_ffprobe("x.mkv") == {"Transfer_characteristics": mediainfo_name}

    def test_an_av1_stream_gets_an_av1_profile_tag(self):
        stream = {"codec_name": "av1", "side_data_list": [{"dv_profile": 10, "dv_bl_signal_compatibility_id": 0}]}
        with patch(
            "media_preview_generator.processing.media_details.ffprobe_output",
            return_value=json.dumps({"streams": [stream]}),
        ):
            assert _video_details_from_ffprobe("x.mkv") == {
                "HDR_format": "Dolby Vision",
                "HDR_Format_Profile": "dav1.10",
            }

    @pytest.mark.parametrize(
        ("stream", "container", "expected"),
        [
            ({"duration": "1500.040000"}, {"duration": "1560.0"}, "1500040"),
            # Matroska states a length only for the whole file.
            ({}, {"duration": "7200.5"}, "7200500"),
            ({"duration": "N/A"}, {}, None),
            ({}, {}, None),
        ],
        ids=["the-streams-own", "the-containers", "not-a-number", "none"],
    )
    def test_the_length_is_kept_in_milliseconds(self, stream, container, expected):
        answer = json.dumps({"streams": [stream], "format": container})
        with patch("media_preview_generator.processing.media_details.ffprobe_output", return_value=answer):
            assert _video_details_from_ffprobe("x.mkv").get("Duration") == expected

    def test_a_real_file_keeps_its_length(self, hdr10_video_mediainfo_cant_read):
        """Without it the keyframe probe reads the whole file and a cut-short file isn't noticed."""
        length_s = video_duration_seconds(read_media_info(hdr10_video_mediainfo_cant_read))

        assert length_s == pytest.approx(4.0, abs=0.1)

    def test_the_profile_tag_reaches_the_video_track(self):
        stream = {"color_transfer": "bt709", "side_data_list": [{"dv_profile": 8, "dv_bl_signal_compatibility_id": 1}]}
        with (
            patch("pymediainfo.MediaInfo.parse", side_effect=ET.ParseError),
            patch(
                "media_preview_generator.processing.media_details.ffprobe_output",
                return_value=json.dumps({"streams": [stream]}),
            ),
        ):
            track = read_media_info("x.mkv").video_tracks[0]
        assert (track.hdr_format, track.hdr_format_profile, track.transfer_characteristics) == (
            "Dolby Vision",
            "dvhe.08",
            "BT.709",
        )

    def test_a_file_ffprobe_cant_read_is_one_track_with_no_details(self):
        with patch("media_preview_generator.processing.media_details.ffprobe_output", return_value=None):
            assert _video_details_from_ffprobe("x.mkv") == {}


class TestDynamicRange:
    """The one classifier every decision site shares.

    Field triples are real ``(hdr_format, hdr_format_profile, transfer_characteristics)`` values from libmediainfo
    24.12.  Dolby Vision is SDR only when the video declares an SDR curve and the profile tag isn't Profile 5.
    """

    @pytest.mark.parametrize(
        "hdr_format,profile,transfer,expected",
        [
            # True Profile 5 (IPTPQc2): the stream declares no transfer.
            pytest.param("Dolby Vision", "dvhe.05", None, "dv_profile5", id="p5"),
            pytest.param("Dolby Vision / Dolby Vision", "dvhe.05 / dvhe.05", None, "dv_profile5", id="p5-listed-twice"),
            pytest.param("Dolby Vision", "dvhe.08", None, "dv_profile5", id="dv-no-transfer"),
            pytest.param("Dolby Vision", None, "", "dv_profile5", id="dv-empty-transfer"),
            pytest.param("Dolby Vision", None, "None", "dv_profile5", id="dv-none-string-transfer"),
            pytest.param("Dolby Vision", None, "Unspecified", "dv_profile5", id="dv-unspecified"),
            pytest.param("Dolby Vision", None, " unspecified ", "dv_profile5", id="dv-unspecified-padded-lowercase"),
            # PQ or HLG is HDR whatever the profile says: a Profile 5 tag on an HDR10 base is tone mapped.
            pytest.param("Dolby Vision", "dvhe.08", "PQ", "hdr", id="p8-no-st2086"),
            pytest.param("Dolby Vision / SMPTE ST 2086", "dvhe.05 / ", "PQ", "hdr", id="p5-tag-hdr10-base"),
            pytest.param("Dolby Vision / SMPTE ST 2094 App 4", "dvhe.08 / ", "PQ", "hdr", id="p8-hdr10plus"),
            pytest.param("Dolby Vision", "dvhe.08", "HLG", "hdr", id="p84-hlg"),
            pytest.param("Dolby Vision / SMPTE ST 2086", "dvhe.07 / ", "PQ", "hdr", id="p7"),
            pytest.param("Dolby Vision", "dvhe.08", "SMPTE ST 2084", "hdr", id="standard-name"),
            pytest.param("SMPTE ST 2086", None, "PQ", "hdr", id="hdr10"),
            pytest.param(None, None, "HLG", "hdr", id="hlg-no-hdr-format"),
            pytest.param(None, None, "PQ", "hdr", id="pq-no-hdr-format"),
            # Dolby Vision on an SDR curve with a non-5 profile.
            pytest.param("Dolby Vision", "dvhe.08", "BT.709", "sdr", id="dv-record-on-bt709"),
            pytest.param("Dolby Vision", "dvhe.08 / ", "BT.709", "sdr", id="dv-profile-trailing-separator"),
            pytest.param("Dolby Vision", "dvhe.08", "BT.601", "sdr", id="dv-bt601"),
            pytest.param("Dolby Vision", "dvh1.08", " bt.709 ", "sdr", id="dv-padded-lowercase-curve"),
            # Either signal missing or disagreeing keeps the Profile 5 path.
            pytest.param("Dolby Vision", "dvhe.05", "BT.709", "dv_profile5", id="p5-tag-bt709"),
            pytest.param("Dolby Vision", "dvh1.05", "BT.709", "dv_profile5", id="p5-dvh1-bt709"),
            pytest.param("Dolby Vision", "dvhe.05.06", "BT.709", "dv_profile5", id="p5-tag-with-level"),
            pytest.param("Dolby Vision", "dav1.10.09", "BT.709", "dv_profile5", id="av1-10-tag-with-level"),
            pytest.param("Dolby Vision", "dvhe.08.06", "BT.709", "sdr", id="p8-tag-with-level"),
            pytest.param("Dolby Vision", None, "BT.709", "dv_profile5", id="no-profile-bt709"),
            pytest.param("Dolby Vision", "", "BT.709", "dv_profile5", id="empty-profile-bt709"),
            pytest.param("Dolby Vision", " / ", "BT.709", "dv_profile5", id="blank-profile-bt709"),
            pytest.param("Dolby Vision", "dav1.10", "BT.709", "dv_profile5", id="av1-10-bt709"),
            pytest.param("Dolby Vision", "dvhe.08 / dvhe.05", "BT.709", "dv_profile5", id="second-tag-p5"),
            pytest.param("Dolby Vision", "dvhe.08", "BT.2020 (10-bit)", "dv_profile5", id="not-an-sdr-curve"),
            # Not Dolby Vision.
            pytest.param("SMPTE ST 2086", None, None, "hdr", id="other-format-no-transfer"),
            pytest.param("SMPTE ST 2086", None, "BT.709", "hdr", id="other-format-sdr-transfer"),
            pytest.param("SMPTE ST 2094 App 4", None, "PQ", "hdr", id="hdr10plus"),
            pytest.param(None, None, "BT.709", "sdr", id="sdr"),
            pytest.param(None, None, None, "sdr", id="nothing"),
            pytest.param("None", None, None, "sdr", id="none-string-format"),
            pytest.param("", None, "", "sdr", id="empty"),
        ],
    )
    def test_classification(self, hdr_format, profile, transfer, expected) -> None:
        assert dynamic_range(hdr_format, profile, transfer) == expected

    def test_a_profile_that_is_not_a_string_counts_as_absent(self) -> None:
        assert dynamic_range("Dolby Vision", MagicMock(), "BT.709") == "dv_profile5"


class TestIsDolbyVision:
    """Test _is_dolby_vision detection for all DV content."""

    @pytest.mark.parametrize(
        "hdr_format,expected",
        [
            # DV Profile 5 (no backward compat)
            ("Dolby Vision, Version 1.0, dvhe.05.06, BL+EL+RPU", True),
            # DV Profile 8 with HDR10 compat
            (
                "Dolby Vision, Version 1.0, dvhe.08.06, BL+RPU, HDR10 compatible / SMPTE ST 2086",
                True,
            ),
            # DV Profile 7 with HDR10 compat
            ("Dolby Vision / HDR10 / SMPTE ST 2086", True),
            # DV with HLG compat
            ("Dolby Vision, HLG compatible", True),
            # DV + HDR10+
            (
                "Dolby Vision, Version 1.0, dvhe.08.06, BL+RPU, HDR10 compatible / SMPTE ST 2094 App 4",
                True,
            ),
            # Plain HDR10 (no DV) → False
            ("HDR10", False),
            ("SMPTE ST 2086, HDR10 compatible / SMPTE ST 2094 App 4", False),
            # Plain HLG → False
            ("HLG", False),
            # None / empty → False
            (None, False),
            ("None", False),
            ("", False),
        ],
    )
    def test_detection(self, hdr_format: str, expected: bool) -> None:
        """_is_dolby_vision correctly identifies any DV content."""
        assert _is_dolby_vision(hdr_format) is expected


class TestIsHdrTransfer:
    """is_hdr_transfer classifies MediaInfo's transfer_characteristics value."""

    @pytest.mark.parametrize(
        "transfer,expected",
        [
            ("PQ", True),
            ("HLG", True),
            # The standards' own names for the same two curves.
            ("SMPTE ST 2084", True),
            ("ARIB STD-B67", True),
            (" pq ", True),
            ("BT.709", False),
            ("BT.601", False),
            # BT.2020's own transfer is an SDR gamma curve, not HDR.
            ("BT.2020 (10-bit)", False),
            ("BT.2020 (12-bit)", False),
            ("Linear", False),
            (None, False),
            ("", False),
        ],
    )
    def test_detection(self, transfer: str | None, expected: bool) -> None:
        assert is_hdr_transfer(transfer) is expected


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


class TestProactiveDVSkip:
    """Integration test verifying DV routing: Profile 5 -> libplacebo, Profile 7/8 -> zscale."""

    def _run_generate(
        self,
        hdr_format_str,
        video_filename,
        temp_dir,
        mock_config,
        gpu=None,
        gpu_device_path=None,
        vulkan_device_info=_HARDWARE_VULKAN,
        transfer_characteristics=None,
    ):
        """Run a file whose one FFmpeg run succeeds and return that run's arguments.

        ``transfer_characteristics`` defaults to ``None``, which is what a
        true Profile 5 stream declares; Profile 7/8 callers pass ``"PQ"``.

        ``gpu_device_path`` selects between the VAAPI interop DV5 path (a
        ``/dev/dri/renderD*`` path) and the software-decode one (``None``).
        """
        ran = generate(
            mock_config,
            temp_dir,
            gpu=gpu,
            device=gpu_device_path,
            video=video_filename,
            hdr_format=hdr_format_str,
            transfer=transfer_characteristics,
            vulkan=vulkan_device_info,
        )

        assert ran.result[0] is True
        (args,) = ran.commands
        return args

    def test_dv_profile5_on_intel_uses_opencl_tone_mapping(
        self,
        tmp_path,
        mock_config,
    ):
        """DV Profile 5 on an Intel host with a VAAPI render device
        uses VAAPI hardware decode + OpenCL tonemap_opencl via
        jellyfin-ffmpeg's DV-aware patch.

        Intel's VAAPI→Vulkan libplacebo path is broken upstream on
        Mesa ANV (libplacebo vkCreateImage returns VK_ERROR_OUT_OF_
        DEVICE_MEMORY).  Jellyfin-ffmpeg's tonemap_opencl reads DV RPU
        side-data correctly and produces correct colours at ~17x on
        Intel UHD 770.  See issue #212.
        """
        args = self._run_generate(
            "Dolby Vision",
            "/test/dv_profile5.mkv",
            str(tmp_path),
            mock_config,
            gpu="INTEL",
            gpu_device_path="/dev/dri/renderD128",
        )

        # Intel DV5 path initialises VAAPI on the render node and an
        # OpenCL context derived from that VAAPI device (ocl@va).
        init_indices = [i for i, a in enumerate(args) if a == "-init_hw_device"]
        assert len(init_indices) == 2, "Intel DV5 path must initialise VAAPI + derived OpenCL (2 devices)"
        assert args[init_indices[0] + 1] == "vaapi=va:/dev/dri/renderD128"
        assert args[init_indices[1] + 1] == "opencl=ocl@va"
        assert "-filter_hw_device" in args
        assert args[args.index("-filter_hw_device") + 1] == "ocl"

        # -hwaccel must be vaapi, output format kept on-device (vaapi),
        # device reference must match the named "va" VAAPI context.
        assert "-hwaccel" in args
        assert args[args.index("-hwaccel") + 1] == "vaapi"
        assert "-hwaccel_device" in args
        assert args[args.index("-hwaccel_device") + 1] == "va"
        assert "-hwaccel_output_format" in args
        assert args[args.index("-hwaccel_output_format") + 1] == "vaapi"

        # Hardware-decoded DV5, so -threads:v 1.
        assert "-threads:v" in args
        assert args[args.index("-threads:v") + 1] == "1"

        # Skip-frame stays disabled on DV5 because RPU side data has
        # inter-frame dependencies.
        assert "-skip_frame:v" not in args

        # Filter chain: fps first (drop frames BEFORE the expensive tonemap
        # step), then setparams to tag the base layer as BT.2020/PQ, then
        # hwmap to OpenCL and tonemap_opencl, then hwdownload for mjpeg.
        vf = args[args.index("-vf") + 1]
        assert "hwmap=derive_device=opencl:mode=read" in vf
        assert "tonemap_opencl=" in vf
        assert "hwmap=derive_device=vulkan" not in vf, (
            "Intel DV5 uses OpenCL, not Vulkan (libplacebo interop is broken)"
        )
        assert "libplacebo=" not in vf, "Intel DV5 path uses tonemap_opencl, not libplacebo"
        assert "hwupload" not in vf
        assert "hwdownload" in vf
        assert "zscale" not in vf
        # fps filter must come BEFORE hwmap — that's the 6x speed-up
        # (benchmarked 2.71x→17.3x on UHD 770).
        fps_pos = vf.find("fps=fps=")
        hwmap_pos = vf.find("hwmap=")
        assert 0 <= fps_pos < hwmap_pos, (
            "fps filter must run BEFORE hwmap so we drop frames at the VAAPI surface and don't waste tonemap cycles"
        )

    def test_generate_images_dv_profile5_amd_uses_vaapi_hwaccel(
        self,
        tmp_path,
        mock_config,
    ):
        """AMD on DV Profile 5 uses VAAPI decode + Vulkan libplacebo
        via the Jellyfin ``drm=dr → vaapi=va@dr → vulkan=vk@dr`` pattern.
        Intel takes a separate OpenCL tonemap path (see Intel test above)
        because Mesa ANV's Vulkan DMA-BUF import is broken for DV5 format
        modifiers.  AMD's Mesa RADV has working DMA-BUF interop so we
        keep the libplacebo path there.
        """
        args = self._run_generate(
            "Dolby Vision",
            "/test/dv_profile5.mkv",
            str(tmp_path),
            mock_config,
            gpu="AMD",
            gpu_device_path="/dev/dri/renderD129",
        )

        # Same VAAPI + vk@va + hwmap structure as Intel, different node.
        init_indices = [i for i, a in enumerate(args) if a == "-init_hw_device"]
        assert len(init_indices) == 3
        assert args[init_indices[0] + 1] == "drm=dr:/dev/dri/renderD129"
        assert args[init_indices[1] + 1] == "vaapi=va@dr"
        assert args[init_indices[2] + 1] == "vulkan=vk@dr"
        assert "-hwaccel" in args and args[args.index("-hwaccel") + 1] == "vaapi"
        assert args[args.index("-hwaccel_output_format") + 1] == "vaapi"
        assert args[args.index("-threads:v") + 1] == "1"
        vf = args[args.index("-vf") + 1]
        assert "hwmap=derive_device=vulkan" in vf
        assert "libplacebo" in vf
        assert "hwupload" not in vf

    def test_generate_images_dv_profile5_non_dri_falls_back_to_sw_decode(
        self,
        tmp_path,
        mock_config,
    ):
        """DV Profile 5 on a Linux GPU without a /dev/dri render node
        (defensive edge case) falls back to software decode + the
        plain ``vulkan=vk`` libplacebo path with ``-threads:v 0`` so
        the HEVC decoder can still saturate CPU cores.
        """
        args = self._run_generate(
            "Dolby Vision",
            "/test/dv_profile5.mkv",
            str(tmp_path),
            mock_config,
            gpu="INTEL",
            gpu_device_path=None,
        )

        # No VAAPI hwaccel, vanilla vulkan=vk device init only.
        assert "-hwaccel" not in args
        init_indices = [i for i, a in enumerate(args) if a == "-init_hw_device"]
        assert len(init_indices) == 1
        assert args[init_indices[0] + 1] == "vulkan=vk"

        # Software decode path must uncap the video decoder threads.
        assert "-threads:v" in args
        assert args[args.index("-threads:v") + 1] == "0"

        # Filter chain falls back to hwupload (CPU frame → Vulkan).
        vf = args[args.index("-vf") + 1]
        assert "hwupload" in vf
        assert "hwmap=derive_device=vulkan" not in vf
        assert "libplacebo" in vf

    def test_generate_images_dv_profile5_software_vulkan_uses_dv_safe_filter(
        self,
        tmp_path,
        mock_config,
    ):
        """DV5 + software Vulkan drops libplacebo and uses the DV-safe filter.

        Regression guard for issue #213's latent bug: if Vulkan falls
        back to ``llvmpipe`` (e.g. because the container's NVIDIA GLVND
        config is missing), libplacebo would silently produce green
        thumbnails.  The pre-flight guard in ``generate_images`` checks
        ``get_vulkan_device_info().is_software`` and, when true,
        skips libplacebo entirely and falls through to a plain
        ``fps=...,scale=...`` filter chain with no tone mapping, whose
        thumbnails get a green and purple tint.
        """
        args = self._run_generate(
            "Dolby Vision",
            "/test/dv_profile5_sw_vulkan.mkv",
            str(tmp_path),
            mock_config,
            gpu="NVIDIA",
            vulkan_device_info=VulkanProbeResult(
                device="llvmpipe (LLVM 18.1.3, 256 bits) (software)", is_software=True
            ),
        )

        # The pre-flight guard must bypass libplacebo entirely — no
        # Vulkan init, no hwupload, no libplacebo filter.
        assert "-init_hw_device" not in args, "Software Vulkan must not initialise a Vulkan device for DV5"
        assert "-filter_hw_device" not in args
        vf = args[args.index("-vf") + 1]
        assert "libplacebo" not in vf, "Software Vulkan must not run libplacebo on DV5 (green overlay bug)"
        assert "hwupload" not in vf
        # Zscale is also wrong on DV5 (no HDR10 base layer) — the
        # fallback must use the plain fps+scale chain, same as the
        # DV-safe retry target.  On NVIDIA, fps is followed by
        # scale_cuda+hwdownload (issue #218 GPU-scale optimisation)
        # rather than a CPU scale.
        assert "zscale" not in vf
        assert "tonemap" not in vf
        assert "scale_cuda=w=320:h=240:force_original_aspect_ratio=decrease" in vf
        assert "hwdownload" in vf
        assert vf.startswith("fps=fps=")

    @pytest.mark.parametrize(
        ("node", "caps", "says", "doesnt_say"),
        [
            pytest.param(True, None, "set NVIDIA_DRIVER_CAPABILITIES=all", "--runtime=nvidia", id="node-caps-unset"),
            pytest.param(
                True,
                "all",
                "start it with the NVIDIA runtime (Docker Compose: runtime: nvidia; docker run: --runtime=nvidia",
                "set NVIDIA_DRIVER_CAPABILITIES",
                id="node-caps-all",
            ),
            pytest.param(False, "all", "See Notifications (the bell)", "NVIDIA_DRIVER_CAPABILITIES", id="app-caps-all"),
        ],
    )
    def test_a_dv5_file_without_vulkan_names_the_fix_its_container_still_needs(
        self,
        tmp_path,
        mock_config,
        monkeypatch,
        node,
        caps,
        says,
        doesnt_say,
    ):
        """On a node the file's own line is the only place the fix is said; it mustn't ask for a setting already
        made."""
        from loguru import logger

        if caps is None:
            monkeypatch.delenv("NVIDIA_DRIVER_CAPABILITIES", raising=False)
        else:
            monkeypatch.setenv("NVIDIA_DRIVER_CAPABILITIES", caps)
        # No NVIDIA driver mounted, whatever the test machine has: with one, the step depends on its graphics files.
        monkeypatch.setattr(
            "media_preview_generator.gpu.vulkan_probe._NVIDIA_SMI", "nvidia-smi-not-mounted-in-this-test"
        )
        monkeypatch.setattr("media_preview_generator.processing.generator.is_node_mode", lambda: node)
        messages: list[str] = []
        sink_id = logger.add(lambda msg: messages.append(str(msg)), level="WARNING", format="{message}")
        try:
            self._run_generate(
                "Dolby Vision",
                "/test/dv_profile5_sw_vulkan.mkv",
                str(tmp_path),
                mock_config,
                gpu="NVIDIA",
                vulkan_device_info=VulkanProbeResult(
                    device="llvmpipe (LLVM 18.1.3, 256 bits) (software)", is_software=True
                ),
            )
        finally:
            logger.remove(sink_id)

        hits = [m for m in messages if "needs a GPU with working Vulkan" in m]
        assert len(hits) == 1, messages
        assert says in hits[0]
        assert doesnt_say not in hits[0]

    def test_a_dv5_file_during_an_unfinished_vulkan_check_says_so(self, tmp_path, mock_config):
        from loguru import logger

        messages: list[str] = []
        sink_id = logger.add(lambda msg: messages.append(str(msg)), level="WARNING", format="{message}")
        try:
            self._run_generate(
                "Dolby Vision",
                "/test/dv_profile5_vulkan_unknown.mkv",
                str(tmp_path),
                mock_config,
                gpu="INTEL",
                vulkan_device_info=VulkanProbeResult(
                    device=None, is_software=False, failure="didn't answer within 30 seconds"
                ),
            )
        finally:
            logger.remove(sink_id)

        hits = [m for m in messages if "needs a GPU with working Vulkan" in m]
        assert len(hits) == 1, messages
        assert "The Vulkan check didn't finish: FFmpeg didn't answer within 30 seconds." in hits[0]
        assert "See Notifications" not in hits[0]

    def test_generate_images_dv_profile5_no_vulkan_device_uses_dv_safe_filter(
        self,
        tmp_path,
        mock_config,
    ):
        """DV5 + no Vulkan device at all also falls back to DV-safe filter.

        Same guard as the software-Vulkan case but with ``device=None``
        instead of a software rasteriser string.  Both mean "libplacebo
        is not usable" and must route to the fps+scale chain.
        """
        args = self._run_generate(
            "Dolby Vision",
            "/test/dv_profile5_no_vulkan.mkv",
            str(tmp_path),
            mock_config,
            gpu="INTEL",
            vulkan_device_info=VulkanProbeResult(device=None, is_software=False),
        )

        assert "-init_hw_device" not in args
        vf = args[args.index("-vf") + 1]
        assert "libplacebo" not in vf
        assert "hwupload" not in vf
        assert "zscale" not in vf
        assert vf.startswith("fps=fps=")

    @pytest.mark.parametrize(
        "vulkan",
        [
            VulkanProbeResult(device=None, is_software=False),
            VulkanProbeResult(device="llvmpipe", is_software=True),
            VulkanProbeResult(device=None, is_software=False, failure="gave no answer"),
        ],
        ids=["no-vulkan", "software-vulkan", "unfinished-check"],
    )
    def test_intel_opencl_needs_no_vulkan(self, tmp_path, mock_config, vulkan):
        """The Intel path is VAAPI decode and tonemap_opencl: it opens no Vulkan device."""
        args = self._run_generate(
            "Dolby Vision",
            "/test/dv_profile5.mkv",
            str(tmp_path),
            mock_config,
            gpu="INTEL",
            gpu_device_path="/dev/dri/renderD128",
            vulkan_device_info=vulkan,
        )

        assert "tonemap_opencl" in args[args.index("-vf") + 1]

    def test_generate_images_dv_profile5_cpu_skips_hwaccel(
        self,
        tmp_path,
        mock_config,
    ):
        """DV Profile 5 with no GPU configured stays on software decode."""
        args = self._run_generate(
            "Dolby Vision",
            "/test/dv_profile5_cpu.mkv",
            str(tmp_path),
            mock_config,
            gpu=None,
        )

        assert "-init_hw_device" in args
        assert "-hwaccel" not in args
        assert "-threads:v" not in args
        assert "-skip_frame:v" not in args
        vf = args[args.index("-vf") + 1]
        assert "libplacebo" in vf

    @pytest.mark.parametrize(
        ("hdr_format", "filename"),
        [
            pytest.param("Dolby Vision / SMPTE ST 2086", "/test/dv_profile8_hdr10.mkv", id="profile8_hdr10"),
            # The Severance scenario from #178.
            pytest.param("Dolby Vision / SMPTE ST 2094 App 4", "/test/dv_hdr10plus.mkv", id="hdr10plus"),
        ],
    )
    def test_generate_images_dv_with_hdr10_base_layer_uses_zscale(self, tmp_path, mock_config, hdr_format, filename):
        """DV Profile 8 (HDR10 fallback) and DV + HDR10+ use zscale/tonemap on the HDR10 base layer."""
        args = self._run_generate(hdr_format, filename, str(tmp_path), mock_config, transfer_characteristics="PQ")

        # Profile 7/8 uses the HDR10 base layer, so no libplacebo is needed.
        assert "-init_hw_device" not in args
        vf = args[args.index("-vf") + 1]
        assert "zscale" in vf
        assert "tonemap" in vf
        assert "libplacebo" not in vf

    def test_dv_profile8_with_gpu_uses_cuda_and_zscale(
        self,
        tmp_path,
        mock_config,
    ):
        """DV Profile 8 on GPU uses CUDA hwaccel + zscale (reads HDR10 base layer)."""
        args = self._run_generate(
            "Dolby Vision / SMPTE ST 2086",
            "/test/dv_gpu.mkv",
            str(tmp_path),
            mock_config,
            gpu="NVIDIA",
            transfer_characteristics="PQ",
        )

        # Profile 7/8 with HDR10 fallback — standard path with GPU decode
        assert "-hwaccel" in args
        assert args[args.index("-hwaccel") + 1] == "cuda"
        assert "-init_hw_device" not in args

        # HW decode is active so the video-thread cap must still be present
        # (prevents decoder thread oversubscription across GPU workers).
        assert "-threads:v" in args
        assert args[args.index("-threads:v") + 1] == "1"

        vf = args[args.index("-vf") + 1]
        assert "zscale" in vf
        assert "tonemap" in vf
        assert "libplacebo" not in vf


class TestLibplaceboFallback:
    """Test that libplacebo failure triggers the DV-safe retry with basic fps+scale."""

    def test_generate_images_dv_profile5_libplacebo_failure_falls_back(self, tmp_path, mock_config):
        """When libplacebo FFmpeg call fails, retry with basic fps+scale chain."""
        ran = generate(mock_config, str(tmp_path), hdr_format="Dolby Vision", runs=(FfmpegRun(1), FfmpegRun()))

        assert ran.result[:2] == (True, 1)
        first, second = ran.commands
        assert _after(first, "-init_hw_device") == "vulkan=vk"
        assert "-filter_hw_device" in first
        assert "libplacebo" in _after(first, "-vf")
        # The DV-safe retry is a basic fps+scale, with no Vulkan.
        assert "-init_hw_device" not in second
        assert "-filter_hw_device" not in second
        vf = _after(second, "-vf")
        assert "libplacebo" not in vf
        assert "zscale" not in vf
        assert "fps=" in vf
        assert "scale=w=320:h=240:force_original_aspect_ratio=decrease" in vf


class TestDV5NvidiaTonemapCuda:
    """DV Profile 5 path selection on NVIDIA by whether FFmpeg has ``tonemap_cuda`` with ``apply_dovi``, and the
    retries after a failed tonemap_cuda run."""

    _SCALE = "scale=w=320:h=240:force_original_aspect_ratio=decrease"
    _HW_VULKAN = VulkanProbeResult(device="NVIDIA GeForce RTX 3080 (discrete) (0x2206)", is_software=False)
    _DOZEN = VulkanProbeResult(device="Microsoft Direct3D12 (NVIDIA GeForce RTX 3080)", is_software=False)
    _SW_VULKAN = VulkanProbeResult(device="llvmpipe (LLVM 18.1.3, 256 bits) (software)", is_software=True)
    _NO_VULKAN = VulkanProbeResult(device=None, is_software=False)

    def _vf(self, kind: str, turn: str | None = None) -> str:
        return build_dv5_vf(
            path_kind=kind,
            tonemap_algorithm="hable",
            fps_value=0.2,
            base_scale=f"{turn},{self._SCALE}" if turn else self._SCALE,
        )

    def _run(
        self,
        temp_dir,
        mock_config,
        *,
        gpu: str | None,
        device: str | None,
        vulkan: VulkanProbeResult,
        tonemap_cuda: bool,
        tonemap_videotoolbox: bool = False,
        returncodes: tuple[int, ...] = (0,),
        turn: str | None = None,
        cancel_after_first_run: bool = False,
        generator_patches: dict[str, object] | None = None,
        writes_thumbnails: bool = True,
        stderr_by_run: tuple[str, ...] = (),
    ):
        """Run ``generate_images`` on a DV5 file; each FFmpeg run exits with the next code in ``returncodes`` and
        writes one thumbnail when it exits 0, none otherwise.

        Args:
            writes_thumbnails: False makes every run write nothing, even one that exits 0.
            stderr_by_run: The stderr text each FFmpeg run writes, by run; runs past its end write none.

        Returns:
            (success, or the exception generate_images raised; list of (argv, Popen kwargs) per FFmpeg run; log
            messages; tonemap_cuda probe mock)
        """
        runs = tuple(
            FfmpegRun(
                rc,
                stderr_by_run[i] if i < len(stderr_by_run) else "",
                frames=None if writes_thumbnails else 0,
            )
            for i, rc in enumerate(returncodes)
        )
        ran = generate(
            mock_config,
            temp_dir,
            gpu=gpu,
            device=device,
            video="/test/dv5.mkv",
            hdr_format="Dolby Vision",
            vulkan=vulkan,
            tonemap_cuda=tonemap_cuda,
            tonemap_videotoolbox=tonemap_videotoolbox,
            runs=runs,
            cancel_after_runs=1 if cancel_after_first_run else None,
            patches={"thumbnails_lost_their_colour": False, "display_turn": turn, **(generator_patches or {})},
        )
        result = ran.result if isinstance(ran.result, Exception) else ran.result[0]
        calls = list(zip(ran.commands, ran.popen_kwargs, strict=True))
        return result, calls, ran.messages, ran.tonemap_cuda_probe

    # --- path selection --------------------------------------------------------------------------------------------

    @pytest.mark.parametrize(
        "vulkan",
        [_HW_VULKAN, _DOZEN, _SW_VULKAN, _NO_VULKAN],
        ids=["hardware_vulkan", "dozen", "software_vulkan", "no_vulkan"],
    )
    def test_nvidia_uses_tonemap_cuda_when_ffmpeg_has_it(self, tmp_path, mock_config, vulkan):
        success, runs, messages, probe = self._run(
            str(tmp_path), mock_config, gpu="NVIDIA", device="cuda:0", vulkan=vulkan, tonemap_cuda=True
        )

        assert success is True
        assert len(runs) == 1
        args, kwargs = runs[0]
        assert _after(args, "-hwaccel") == "cuda"
        assert _after(args, "-hwaccel_device") == "0"
        assert _after(args, "-hwaccel_output_format") == "cuda"
        assert args.index("-hwaccel") < args.index("-i")
        assert _after(args, "-threads:v") == "1"
        assert "-init_hw_device" not in args
        assert "-filter_hw_device" not in args
        assert "-skip_frame:v" not in args
        assert _after(args, "-vf") == self._vf(DV5_PATH_NVIDIA_CUDA)
        assert kwargs["env"] is None
        probe.assert_called_once_with()
        assert any("Using CUDA tone mapping" in m for m in messages)
        assert not any("No working Vulkan device" in m for m in messages)

    def test_nvidia_keeps_its_gpu_index_on_tonemap_cuda(self, tmp_path, mock_config):
        _, runs, _, _ = self._run(
            str(tmp_path), mock_config, gpu="NVIDIA", device="cuda:1", vulkan=self._NO_VULKAN, tonemap_cuda=True
        )

        args = runs[0][0]
        assert _after(args, "-hwaccel_device") == "1"
        assert _after(args, "-hwaccel_output_format") == "cuda"

    def test_nvidia_turns_frames_after_download_on_tonemap_cuda(self, tmp_path, mock_config):
        _, runs, _, _ = self._run(
            str(tmp_path),
            mock_config,
            gpu="NVIDIA",
            device="cuda:0",
            vulkan=self._HW_VULKAN,
            tonemap_cuda=True,
            turn="transpose=clock",
        )

        assert _after(runs[0][0], "-vf") == self._vf(DV5_PATH_NVIDIA_CUDA, turn="transpose=clock")

    @pytest.mark.parametrize("turn", [None, "transpose=clock"], ids=["upright", "turned"])
    def test_nvidia_uses_libplacebo_when_ffmpeg_lacks_tonemap_cuda(self, tmp_path, mock_config, turn):
        success, runs, messages, probe = self._run(
            str(tmp_path),
            mock_config,
            gpu="NVIDIA",
            device="cuda:0",
            vulkan=self._HW_VULKAN,
            tonemap_cuda=False,
            turn=turn,
        )

        assert success is True
        assert len(runs) == 1
        args, _ = runs[0]
        assert _after(args, "-hwaccel") == "cuda"
        assert "-skip_frame:v" not in args, "Dolby Vision metadata depends on the frames between keyframes"
        assert "-hwaccel_output_format" not in args
        assert _after(args, "-init_hw_device") == "vulkan=vk"
        assert _after(args, "-filter_hw_device") == "vk"
        # FFmpeg turns the downloaded frames before hwupload, so the chain carries no turn of its own.
        assert _after(args, "-vf") == self._vf(DV5_PATH_LIBPLACEBO)
        probe.assert_called_once_with()
        assert any("Using libplacebo tone mapping" in m for m in messages)

    @pytest.mark.parametrize("vulkan", [_SW_VULKAN, _NO_VULKAN], ids=["software_vulkan", "no_vulkan"])
    def test_nvidia_warns_and_skips_tone_mapping_when_no_tonemap_cuda_and_no_vulkan(
        self, tmp_path, mock_config, vulkan
    ):
        success, runs, messages, _ = self._run(
            str(tmp_path), mock_config, gpu="NVIDIA", device="cuda:0", vulkan=vulkan, tonemap_cuda=False
        )

        assert success is True
        assert len(runs) == 1
        args, _ = runs[0]
        assert "-init_hw_device" not in args
        vf = _after(args, "-vf")
        assert "tonemap_cuda" not in vf
        assert "libplacebo" not in vf
        assert vf.startswith("fps=fps=")
        assert any("No working Vulkan device" in m for m in messages)

    @pytest.mark.parametrize(
        ("gpu", "device", "kind", "tone_mapper"),
        [
            ("INTEL", "/dev/dri/renderD128", DV5_PATH_INTEL_OPENCL, "OpenCL"),
            ("AMD", "/dev/dri/renderD129", DV5_PATH_VAAPI_VULKAN, "libplacebo"),
            (None, None, DV5_PATH_LIBPLACEBO, "libplacebo"),
        ],
        ids=["intel", "amd", "cpu"],
    )
    def test_other_workers_ignore_tonemap_cuda(self, tmp_path, mock_config, gpu, device, kind, tone_mapper):
        _, runs, messages, probe = self._run(
            str(tmp_path), mock_config, gpu=gpu, device=device, vulkan=self._HW_VULKAN, tonemap_cuda=True
        )

        args = runs[0][0]
        assert _after(args, "-vf") == self._vf(kind)
        assert "-init_hw_device" in args
        probe.assert_not_called()
        assert [m.rstrip("\n") for m in messages if "tone mapping." in m] == [
            "INFO - Dolby Vision profile 5 detected for /test/dv5.mkv (HDR format: Dolby Vision, transfer: None). "
            f"Using {tone_mapper} tone mapping."
        ]

    def test_an_amd_gpu_still_warns_without_vulkan_when_ffmpeg_has_tonemap_cuda(self, tmp_path, mock_config):
        _, runs, messages, _ = self._run(
            str(tmp_path),
            mock_config,
            gpu="AMD",
            device="/dev/dri/renderD129",
            vulkan=self._NO_VULKAN,
            tonemap_cuda=True,
        )

        assert "-init_hw_device" not in runs[0][0]
        assert any("No working Vulkan device" in m for m in messages)

    # --- retries after a failed tonemap_cuda run -------------------------------------------------------------------

    @pytest.mark.parametrize("turn", [None, "transpose=clock"], ids=["upright", "turned"])
    def test_failed_tonemap_cuda_retries_on_libplacebo_when_vulkan_is_hardware(self, tmp_path, mock_config, turn):
        success, runs, messages, _ = self._run(
            str(tmp_path),
            mock_config,
            gpu="NVIDIA",
            device="cuda:1",
            vulkan=self._HW_VULKAN,
            tonemap_cuda=True,
            returncodes=(1, 0),
            turn=turn,
        )

        assert success is True
        assert len(runs) == 2
        first, _ = runs[0]
        assert _after(first, "-vf") == self._vf(DV5_PATH_NVIDIA_CUDA, turn=turn)
        retry, _ = runs[1]
        # The NVIDIA libplacebo chain: CUDA decode into system memory, uploaded to a Vulkan device.
        assert _after(retry, "-hwaccel") == "cuda"
        assert _after(retry, "-hwaccel_device") == "1"
        assert "-hwaccel_output_format" not in retry
        assert _after(retry, "-init_hw_device") == "vulkan=vk"
        assert _after(retry, "-filter_hw_device") == "vk"
        assert _after(retry, "-threads:v") == "1"
        assert "-skip_frame:v" not in retry
        assert _after(retry, "-vf") == self._vf(DV5_PATH_LIBPLACEBO)
        assert "hwupload" in _after(retry, "-vf")
        assert any("CUDA tone mapping failed" in m and m.startswith("WARNING - ") for m in messages)
        assert any("(libplacebo retry)" in m for m in messages)

    @pytest.mark.parametrize("vulkan", [_SW_VULKAN, _NO_VULKAN], ids=["software_vulkan", "no_vulkan"])
    def test_failed_tonemap_cuda_goes_to_dv_safe_retry_without_hardware_vulkan(self, tmp_path, mock_config, vulkan):
        success, runs, messages, _ = self._run(
            str(tmp_path),
            mock_config,
            gpu="NVIDIA",
            device="cuda:0",
            vulkan=vulkan,
            tonemap_cuda=True,
            returncodes=(1, 0),
        )

        assert success is True
        assert len(runs) == 2
        retry, _ = runs[1]
        assert "-init_hw_device" not in retry
        vf = _after(retry, "-vf")
        assert "tonemap_cuda" not in vf
        assert "libplacebo" not in vf
        assert vf.startswith("fps=fps=0.2:round=up:start_time=0,scale_cuda=")
        assert not any("CUDA tone mapping failed" in m for m in messages)
        assert any(m.startswith("WARNING - CUDA tone mapping error for /test/dv5.mkv. Retrying") for m in messages)

    def test_failed_libplacebo_retry_goes_to_dv_safe_retry(self, tmp_path, mock_config):
        success, runs, messages, _ = self._run(
            str(tmp_path),
            mock_config,
            gpu="NVIDIA",
            device="cuda:0",
            vulkan=self._HW_VULKAN,
            tonemap_cuda=True,
            returncodes=(1, 1, 0),
        )

        assert success is True
        assert [_after(args, "-vf") for args, _ in runs[:2]] == [
            self._vf(DV5_PATH_NVIDIA_CUDA),
            self._vf(DV5_PATH_LIBPLACEBO),
        ]
        dv_safe, _ = runs[2]
        assert "-init_hw_device" not in dv_safe
        assert "libplacebo" not in _after(dv_safe, "-vf")
        assert any(m.startswith("WARNING - libplacebo tone mapping error for /test/dv5.mkv") for m in messages)

    def test_the_libplacebo_retry_stderr_reaches_the_dv_safe_retry(self, tmp_path, mock_config):
        _, _, messages, _ = self._run(
            str(tmp_path),
            mock_config,
            gpu="NVIDIA",
            device="cuda:0",
            vulkan=self._HW_VULKAN,
            tonemap_cuda=True,
            returncodes=(1, 1, 0),
            stderr_by_run=("cuda run line\n", "libplacebo run line\n"),
        )

        excerpts = [m.rstrip("\n") for m in messages if m.startswith("DEBUG - FFmpeg stderr excerpt")]
        # The CUDA run's excerpt, then the DV-safe retry's, which holds the libplacebo retry's line too.
        assert excerpts == [
            "DEBUG - FFmpeg stderr excerpt (last 5 lines): cuda run line",
            "DEBUG - FFmpeg stderr excerpt (last 5 lines): cuda run line\nlibplacebo run line",
        ]

    def test_a_libplacebo_retry_that_writes_nothing_says_so_in_the_failure(self, tmp_path, mock_config):
        result, runs, messages, _ = self._run(
            str(tmp_path),
            mock_config,
            gpu="NVIDIA",
            device="cuda:0",
            vulkan=self._HW_VULKAN,
            tonemap_cuda=True,
            returncodes=(1, 0),
            writes_thumbnails=False,
        )

        assert result is False
        assert [_after(args, "-vf") for args, _ in runs] == [
            self._vf(DV5_PATH_NVIDIA_CUDA),
            self._vf(DV5_PATH_LIBPLACEBO),
        ]
        assert any(
            m.startswith("ERROR - FFmpeg produced no preview frames for /test/dv5.mkv: 0 images after libplacebo retry")
            for m in messages
        )

    def test_a_sw_libplacebo_retry_that_writes_nothing_says_so_in_the_failure(self, tmp_path, mock_config):
        result, runs, messages, _ = self._run(
            str(tmp_path),
            mock_config,
            gpu="INTEL",
            device="/dev/dri/renderD128",
            vulkan=self._HW_VULKAN,
            tonemap_cuda=False,
            returncodes=(1, 0),
            writes_thumbnails=False,
        )

        assert result is False
        assert [_after(args, "-vf") for args, _ in runs] == [
            self._vf(DV5_PATH_INTEL_OPENCL),
            self._vf(DV5_PATH_LIBPLACEBO),
        ]
        assert any(
            m.startswith(
                "ERROR - FFmpeg produced no preview frames for /test/dv5.mkv: 0 images after sw libplacebo retry"
            )
            for m in messages
        )

    def test_a_failed_opencl_run_without_hardware_vulkan_skips_libplacebo(self, tmp_path, mock_config):
        """libplacebo on a software rasteriser exits 0 with green thumbnails."""
        _, runs, messages, _ = self._run(
            str(tmp_path),
            mock_config,
            gpu="INTEL",
            device="/dev/dri/renderD128",
            vulkan=VulkanProbeResult(device="llvmpipe", is_software=True),
            tonemap_cuda=False,
            returncodes=(1, 0),
        )

        filters = [_after(args, "-vf") for args, _ in runs]
        assert filters[0] == self._vf(DV5_PATH_INTEL_OPENCL)
        assert len(filters) == 2
        assert "libplacebo" not in filters[1]
        assert any(m.startswith("WARNING - OpenCL tone mapping error for /test/dv5.mkv") for m in messages)

    @pytest.mark.parametrize(
        ("stderr", "names_the_conflict"),
        [("Failed to get number of OpenCL platforms: -1001.\n", False), ("No matching devices found.\n", True)],
        ids=["other-error", "no-opencl-device"],
    )
    def test_the_software_retry_says_what_the_gpu_run_said(self, tmp_path, mock_config, stderr, names_the_conflict):
        _, _, messages, _ = self._run(
            str(tmp_path),
            mock_config,
            gpu="INTEL",
            device="/dev/dri/renderD128",
            vulkan=self._HW_VULKAN,
            tonemap_cuda=False,
            returncodes=(1, 0),
            stderr_by_run=(stderr, ""),
        )

        (warning,) = [m for m in messages if "Using the CPU with software tone mapping" in m]
        assert "(OpenCL) failed" in warning
        assert ("container runtime" in warning) is names_the_conflict
        assert names_the_conflict or stderr.strip() in warning

    def test_videotoolbox_chain_tone_maps_on_the_gpu_then_scales_on_the_cpu(self):
        """This chain, run on an M2 Max on a 4K Profile 5 sample, exited 0 with each of the six tone-mapping
        algorithms, with correct colours for hable. It scales after the download as the CUDA chain does (only one frame
        per interval gets past fps)."""
        assert build_dv5_vf(DV5_PATH_APPLE_VIDEOTOOLBOX, "bt2390", 0.2, "SCALE") == (
            "fps=fps=0.2:round=up:start_time=0,"
            "tonemap_videotoolbox=format=nv12:p=bt709:t=bt709:m=bt709:tonemap=bt2390:apply_dovi=1,"
            "hwdownload,format=nv12,format=yuv420p,SCALE"
        )

    def test_apple_dv5_tone_maps_with_videotoolbox_and_needs_no_vulkan(self, tmp_path, mock_config):
        success, runs, messages, _ = self._run(
            str(tmp_path), mock_config, gpu="APPLE", device=None, vulkan=self._NO_VULKAN, tonemap_cuda=False,
            tonemap_videotoolbox=True,
        )  # fmt: skip

        assert success is True
        assert len(runs) == 1
        args = runs[0][0]
        assert _after(args, "-hwaccel") == "videotoolbox"
        assert _after(args, "-hwaccel_output_format") == "videotoolbox_vld"
        assert args.index("-hwaccel") < args.index("-i")
        assert "-init_hw_device" not in args
        assert "-filter_hw_device" not in args
        assert "-skip_frame:v" not in args
        assert _after(args, "-vf") == self._vf(DV5_PATH_APPLE_VIDEOTOOLBOX)
        assert any("Using VideoToolbox tone mapping" in m for m in messages)
        assert not any("green and purple" in m for m in messages)

    def test_apple_dv5_turns_the_frames_after_their_download(self, tmp_path, mock_config):
        success, runs, _, _ = self._run(
            str(tmp_path), mock_config, gpu="APPLE", device=None, vulkan=self._NO_VULKAN, tonemap_cuda=False,
            tonemap_videotoolbox=True, turn="transpose=1",
        )  # fmt: skip

        assert success is True
        assert _after(runs[0][0], "-vf") == self._vf(DV5_PATH_APPLE_VIDEOTOOLBOX, "transpose=1")

    @pytest.mark.parametrize("vulkan", ["_HW_VULKAN", "_NO_VULKAN"])
    def test_apple_dv5_fails_and_says_to_rerun_the_installer_when_ffmpeg_lacks_the_filter(
        self, tmp_path, mock_config, vulkan
    ):
        success, runs, messages, _ = self._run(
            str(tmp_path), mock_config, gpu="APPLE", device=None, vulkan=getattr(self, vulkan), tonemap_cuda=False,
            tonemap_videotoolbox=False,
        )  # fmt: skip

        assert success is False
        assert runs == []
        errors = [m for m in messages if m.startswith("ERROR - ")]
        assert len(errors) == 1
        assert "/test/dv5.mkv" in errors[0]
        assert "tonemap_videotoolbox" in errors[0]
        assert "install-worker.sh" in errors[0]

    @pytest.mark.parametrize("vulkan", ["_HW_VULKAN", "_SW_VULKAN", "_NO_VULKAN"])
    def test_a_cpu_worker_on_a_mac_fails_profile_5_and_says_to_use_the_gpu(self, tmp_path, mock_config, vulkan):
        with patch("media_preview_generator.utils.is_macos", return_value=True):
            success, runs, messages, _ = self._run(
                str(tmp_path), mock_config, gpu=None, device=None, vulkan=getattr(self, vulkan), tonemap_cuda=False,
                tonemap_videotoolbox=True,
            )  # fmt: skip

        assert success is False
        assert runs == []
        errors = [m for m in messages if m.startswith("ERROR - ")]
        assert len(errors) == 1
        assert "/test/dv5.mkv" in errors[0]
        assert "Settings → Workers" in errors[0]
        assert not any("green and purple" in m or "Vulkan" in m for m in messages)

    def test_a_cpu_worker_off_a_mac_keeps_the_no_vulkan_path(self, tmp_path, mock_config):
        with patch("media_preview_generator.utils.is_macos", return_value=False):
            success, runs, messages, _ = self._run(
                str(tmp_path), mock_config, gpu=None, device=None, vulkan=self._NO_VULKAN, tonemap_cuda=False
            )

        assert success is True
        assert len(runs) == 1
        assert any("green and purple" in m for m in messages)

    def test_a_failed_videotoolbox_run_has_no_libplacebo_retry(self, tmp_path, mock_config):
        success, runs, messages, _ = self._run(
            str(tmp_path), mock_config, gpu="APPLE", device=None, vulkan=self._HW_VULKAN, tonemap_cuda=False,
            tonemap_videotoolbox=True, returncodes=(1, 0),
            stderr_by_run=("[Parsed_tonemap_videotoolbox_1] Failed to create Metal pipeline\nConversion failed!",),
        )  # fmt: skip

        assert len(runs) == 2
        retry = runs[1][0]
        # The retry keeps VideoToolbox decoding and drops the tone map: a plain fps and scale chain.
        assert _after(retry, "-hwaccel") == "videotoolbox"
        assert (
            _after(retry, "-vf")
            == "fps=fps=0.2:round=up:start_time=0,scale=w=320:h=240:force_original_aspect_ratio=decrease"
        )
        assert "libplacebo" not in _after(retry, "-vf")
        assert "tonemap_videotoolbox" not in _after(retry, "-vf")
        assert "-init_hw_device" not in retry
        assert not any("libplacebo" in m for m in messages if m.startswith("WARNING - "))

    @pytest.mark.parametrize(
        "generator_patches",
        [
            {"was_interrupted": True},
            {"video_has_no_decoder": True},
            {"video_input_unreadable": True},
        ],
        ids=["stalled_or_stopped", "no_decoder", "input_unreadable"],
    )
    def test_failed_tonemap_cuda_gets_no_libplacebo_retry_when_another_chain_cant_help(
        self, tmp_path, mock_config, generator_patches
    ):
        result, runs, messages, _ = self._run(
            str(tmp_path),
            mock_config,
            gpu="NVIDIA",
            device="cuda:0",
            vulkan=self._HW_VULKAN,
            tonemap_cuda=True,
            returncodes=(1, 0),
            generator_patches=generator_patches,
        )

        assert result is not True
        assert len(runs) == 1
        assert _after(runs[0][0], "-vf") == self._vf(DV5_PATH_NVIDIA_CUDA)
        assert not any("CUDA tone mapping failed" in m for m in messages)

    def test_cancel_before_the_libplacebo_retry_stops_the_file(self, tmp_path, mock_config):
        result, runs, messages, _ = self._run(
            str(tmp_path),
            mock_config,
            gpu="NVIDIA",
            device="cuda:0",
            vulkan=self._HW_VULKAN,
            tonemap_cuda=True,
            returncodes=(1, 0),
            cancel_after_first_run=True,
        )

        assert isinstance(result, CancellationError)
        assert len(runs) == 1
        assert not any("CUDA tone mapping failed" in m for m in messages)

    def test_every_tier_failing_hands_the_file_to_another_gpu_or_the_cpu(self, tmp_path, mock_config):
        result, runs, messages, _ = self._run(
            str(tmp_path),
            mock_config,
            gpu="NVIDIA",
            device="cuda:0",
            vulkan=self._HW_VULKAN,
            tonemap_cuda=True,
            returncodes=(1, 1, 1),
        )

        assert isinstance(result, CodecNotSupportedError)
        assert [_after(args, "-vf") for args, _ in runs[:2]] == [
            self._vf(DV5_PATH_NVIDIA_CUDA),
            self._vf(DV5_PATH_LIBPLACEBO),
        ]
        assert len(runs) == 3
        assert "libplacebo" not in _after(runs[2][0], "-vf")
        assert any(
            m.startswith("WARNING - CUDA tone mapping failed") and "check the NVIDIA driver" in m for m in messages
        )

    def test_failed_libplacebo_first_run_has_no_libplacebo_retry(self, tmp_path, mock_config):
        """Without tonemap_cuda the first run already is the libplacebo chain: a failure goes straight to DV-safe."""
        _, runs, messages, _ = self._run(
            str(tmp_path),
            mock_config,
            gpu="NVIDIA",
            device="cuda:0",
            vulkan=self._HW_VULKAN,
            tonemap_cuda=False,
            returncodes=(1, 0),
        )

        assert len(runs) == 2
        assert "libplacebo" not in _after(runs[1][0], "-vf")
        assert any(m.startswith("WARNING - libplacebo tone mapping error") for m in messages)


_ZSCALE_ERROR = "[Parsed_zscale_1 @ 0x55eb] Generic error in an external library\n"


class TestZscaleErrorRetry:
    """Test that zscale colorspace errors trigger the DV-safe retry path."""

    def test_generate_images_zscale_error_triggers_dv_safe_retry(self, tmp_path, mock_config):
        """Bracketed zscale error in stderr triggers DV-safe retry (fps+scale)."""
        failed = FfmpegRun(187, _ZSCALE_ERROR)

        ran = generate(mock_config, str(tmp_path), gpu="NVIDIA", hdr_format="HDR10", runs=(failed, failed, FfmpegRun()))

        assert ran.result[:2] == (True, 1)
        assert len(ran.commands) == 3
        # NVIDIA DV-safe retry keeps scale_cuda + hwdownload (issue #218).
        vf = _after(ran.commands[2], "-vf")
        assert "scale_cuda=w=320:h=240:force_original_aspect_ratio=decrease" in vf
        assert "hwdownload" in vf
        assert "zscale" not in vf
        assert "tonemap" not in vf


class TestDVSafeRetryGpuFailure:
    """A DV-safe retry that fails on the GPU too hands the file on."""

    def test_generate_images_dv_safe_retry_gpu_failure_raises_codec_error(self, tmp_path, mock_config):
        ran = generate(
            mock_config, str(tmp_path), gpu="NVIDIA", hdr_format="HDR10", runs=(FfmpegRun(187, _ZSCALE_ERROR),)
        )

        assert isinstance(ran.result, CodecNotSupportedError)
        assert len(ran.commands) == 3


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


class TestHdrVersusSdrFilterChain:
    """Each MediaInfo shape that decides HDR vs SDR must pick the right filter chain.

    MediaInfo only fills ``HDR_Format`` when the file carries HDR metadata
    (mastering display, HDR10+, Dolby Vision).  A PQ or HLG stream with no
    such metadata still needs tone mapping, or its thumbnails come out
    washed out.  BT.2020 primaries alone do not make a file HDR.

    The GPU variants of each chain are keyed only on the chosen path, which
    ``TestGpuScaleOptimisation`` already covers, so this matrix runs on CPU.
    """

    FPS = "fps=fps=0.2:round=up:start_time=0"
    SCALE = "scale=w=320:h=240:force_original_aspect_ratio=decrease"
    TONEMAP = (
        "zscale=t=linear:npl=100,format=gbrpf32le,"
        "zscale=p=bt709,tonemap=hable:desat=0,"
        "zscale=t=bt709:m=bt709:r=tv,format=yuv420p"
    )
    SDR_VF = f"{FPS},{SCALE}"
    HDR_VF = f"{FPS},{TONEMAP},{SCALE}"
    DV5_VF = build_dv5_vf(path_kind=DV5_PATH_LIBPLACEBO, tonemap_algorithm="hable", fps_value=0.2, base_scale=SCALE)

    @staticmethod
    def _first_vf(mock_config, temp_dir, *, hdr_format, transfer) -> str:
        return generate(
            mock_config, temp_dir, hdr_format=hdr_format, transfer=transfer, patches={"display_turn": None}
        ).vf

    @pytest.mark.parametrize(
        "hdr_format,transfer,primaries,expected",
        [
            pytest.param("SMPTE ST 2086, HDR10 compatible", "PQ", "BT.2020", "HDR", id="hdr10"),
            pytest.param(
                "SMPTE ST 2094 App 4, Version 1, HDR10+ Profile B compatible", "PQ", "BT.2020", "HDR", id="hdr10plus"
            ),
            # A Profile 5 tag on an HDR10 base (Falling for Christmas) has these same inputs, since the profile tag
            # is not one; its file-level guard is ``p5_hdr10_base`` in test_dv_routing_real_fields.py.
            pytest.param("Dolby Vision / SMPTE ST 2086", "PQ", "BT.2020", "HDR", id="dv-profile8"),
            # Profile 8.1 web release without the ST 2086 SEI (The Lion King, DSNP): plain "Dolby Vision", PQ base.
            pytest.param("Dolby Vision", "PQ", "BT.2020", "HDR", id="dv-profile8-no-st2086"),
            pytest.param("Dolby Vision", "HLG", "BT.2020", "HDR", id="dv-profile84-hlg"),
            # True Profile 5 (IPTPQc2) declares no transfer or primaries.
            pytest.param("Dolby Vision", None, None, "DV5", id="dv-profile5"),
            # Lab file: Cosmos Laundromat HDR (Netflix Open Content) — PQ, P3 primaries, no HDR metadata.
            pytest.param(None, "PQ", "Display P3", "HDR", id="pq-no-hdr-format-p3"),
            pytest.param(None, "PQ", "BT.2020", "HDR", id="pq-no-hdr-format"),
            pytest.param("None", "PQ", "BT.2020", "HDR", id="pq-hdr-format-none-string"),
            pytest.param(None, "HLG", "BT.2020", "HDR", id="hlg-no-hdr-format"),
            pytest.param(None, "BT.709", "BT.709", "SDR", id="sdr-bt709"),
            pytest.param(None, "BT.709", "BT.2020", "SDR", id="sdr-bt2020-primaries-bt709-transfer"),
            pytest.param(None, "BT.2020 (10-bit)", "BT.2020", "SDR", id="sdr-bt2020-primaries-bt2020-transfer"),
            pytest.param(None, None, None, "SDR", id="no-colour-metadata"),
        ],
    )
    def test_picks_filter_chain_when_track_metadata_is(
        self, hdr_format, transfer, primaries, expected, mock_config, tmp_path
    ) -> None:
        expected_vf = {"HDR": self.HDR_VF, "SDR": self.SDR_VF, "DV5": self.DV5_VF}[expected]

        vf = self._first_vf(mock_config, str(tmp_path), hdr_format=hdr_format, transfer=transfer)

        assert vf == expected_vf


class TestGpuScaleOptimisation:
    """Issue #218: keep decoded frames on the GPU through downscale so
    per-worker RSS drops from ~1 GB to ~300 MB on 4K HDR10.
    """

    @staticmethod
    def _run(mock_config, temp_dir, *, gpu, gpu_device, hdr_fmt):
        ran = generate(mock_config, temp_dir, gpu=gpu, device=gpu_device, hdr_format=hdr_fmt)
        return ran.commands[0]

    def test_nvidia_sdr_uses_scale_cuda_with_hwaccel_output_format(self, tmp_path, mock_config):
        args = self._run(
            mock_config,
            str(tmp_path),
            gpu="NVIDIA",
            gpu_device="cuda",
            hdr_fmt=None,
        )
        assert "-hwaccel" in args
        assert args[args.index("-hwaccel") + 1] == "cuda"
        assert "-hwaccel_output_format" in args
        assert args[args.index("-hwaccel_output_format") + 1] == "cuda"
        vf = args[args.index("-vf") + 1]
        assert "scale_cuda=w=320:h=240:force_original_aspect_ratio=decrease" in vf
        assert "force_divisible_by=2" in vf, "Letterboxed 2.4:1 content needs even output dims or zscale rejects it"
        assert "format=nv12" in vf
        assert "hwdownload" in vf
        # The frame isn't scaled on the CPU as well.
        assert "scale=w=320" not in vf.replace("scale_cuda=w=320", "")
        # Decoder thread cap unchanged.
        assert "-threads:v" in args
        assert args[args.index("-threads:v") + 1] == "1"

    def test_nvidia_hdr10_downscales_on_gpu_before_zscale(self, tmp_path, mock_config):
        args = self._run(
            mock_config,
            str(tmp_path),
            gpu="NVIDIA",
            gpu_device="cuda",
            hdr_fmt="SMPTE ST 2086",
        )
        vf = args[args.index("-vf") + 1]
        # scale_cuda must appear BEFORE zscale so zscale tonemaps a
        # 320x240 frame, not a 4K one.
        scale_idx = vf.find("scale_cuda=")
        zscale_idx = vf.find("zscale=t=linear")
        assert scale_idx != -1 and zscale_idx != -1
        assert scale_idx < zscale_idx
        assert "format=p010le" in vf, "HDR10 path must keep 10-bit through GPU scale"
        assert "tonemap=hable" in vf

    def test_vaapi_sdr_uses_scale_vaapi_with_even_parity_safety(self, tmp_path, mock_config):
        args = self._run(
            mock_config,
            str(tmp_path),
            gpu="INTEL",
            gpu_device="/dev/dri/renderD128",
            hdr_fmt=None,
        )
        assert "-hwaccel" in args
        assert args[args.index("-hwaccel") + 1] == "vaapi"
        # Modern -hwaccel_device pairs with -hwaccel_output_format;
        # the deprecated -vaapi_device would break this pairing.
        assert "-hwaccel_device" in args
        assert args[args.index("-hwaccel_device") + 1] == "/dev/dri/renderD128"
        assert "-vaapi_device" not in args
        assert "-hwaccel_output_format" in args
        assert args[args.index("-hwaccel_output_format") + 1] == "vaapi"
        vf = args[args.index("-vf") + 1]
        assert "scale_vaapi=w=320:h=240:force_original_aspect_ratio=decrease" in vf
        assert "hwdownload" in vf
        # scale_vaapi lacks force_divisible_by; the CPU parity fix after
        # hwdownload snaps letterboxed odd heights (e.g. 320x133) to even.
        assert "scale=trunc(iw/2)*2:trunc(ih/2)*2" in vf

    def test_vaapi_hdr10_downscales_on_gpu_before_zscale(self, tmp_path, mock_config):
        args = self._run(
            mock_config,
            str(tmp_path),
            gpu="AMD",
            gpu_device="/dev/dri/renderD128",
            hdr_fmt="SMPTE ST 2086",
        )
        vf = args[args.index("-vf") + 1]
        scale_idx = vf.find("scale_vaapi=")
        parity_idx = vf.find("scale=trunc(iw/2)*2")
        zscale_idx = vf.find("zscale=t=linear")
        assert scale_idx != -1 and parity_idx != -1 and zscale_idx != -1
        # scale_vaapi (GPU) → hwdownload → parity-fix scale (CPU, tiny)
        # → zscale tonemap on the 320x240 frame.
        assert scale_idx < parity_idx < zscale_idx
        assert "format=p010le" in vf

    def test_cpu_path_retains_software_scale(self, tmp_path, mock_config):
        args = self._run(
            mock_config,
            str(tmp_path),
            gpu=None,
            gpu_device=None,
            hdr_fmt=None,
        )
        vf = args[args.index("-vf") + 1]
        # CPU path: plain libswscale scale — no GPU filters.
        assert "scale_cuda" not in vf
        assert "scale_vaapi" not in vf
        assert "hwdownload" not in vf
        assert "scale=w=320:h=240:force_original_aspect_ratio=decrease" in vf
        # And no hwaccel_output_format leaked in.
        assert "-hwaccel_output_format" not in args


CPU_SCALE = "scale=w=320:h=240:force_original_aspect_ratio=decrease"
ONE = 65536  # 1.0 in a display matrix's 16.16 fixed point


def _matrix(a: int, b: int, c: int, d: int) -> tuple[int, ...]:
    """A display matrix as ffprobe prints it for ``ffmpeg -display_rotation/-display_hflip/-display_vflip``."""
    return (a, b, 0, c, d, 0, 0, 0, 1 << 30)


def _ffprobe_side_data(matrix: tuple[int, ...] | None) -> str:
    """ffprobe's JSON for ``-show_entries stream_side_data=displaymatrix``, as it prints it."""
    if matrix is None:
        return json.dumps({"programs": [], "streams": [{}]})
    rows = "".join(
        f"{row:08x}: {matrix[row * 3]:11d} {matrix[row * 3 + 1]:11d} {matrix[row * 3 + 2]:11d}\n" for row in range(3)
    )
    return json.dumps({"programs": [], "streams": [{"side_data_list": [{"displaymatrix": f"\n{rows}"}]}]})


# Each display matrix ffmpeg writes (the same in MP4 and Matroska, measured with ffprobe 8.1), the filters FFmpeg's
# own autorotation puts in front of the CPU's filter graph for it, and the GPU's box: twice the thumbnail, as the frame
# is stored. ``-display_rotation`` is counter-clockwise.
TURNS = [
    pytest.param(_matrix(0, -ONE, ONE, 0), "transpose=cclock", "w=480:h=640", id="rotation-90"),
    pytest.param(_matrix(-ONE, 0, 0, -ONE), "hflip,vflip", "w=640:h=480", id="rotation-180"),
    pytest.param(_matrix(0, ONE, -ONE, 0), "transpose=clock", "w=480:h=640", id="rotation-270"),
    pytest.param(_matrix(-ONE, 0, 0, ONE), "hflip", "w=640:h=480", id="hflip"),
    # A lone vflip makes the filter before it write bottom-up, which hwdownload can't: the copy takes the download.
    pytest.param(_matrix(ONE, 0, 0, -ONE), "copy,vflip", "w=640:h=480", id="vflip"),
    pytest.param(_matrix(0, -ONE, -ONE, 0), "transpose=clock_flip", "w=480:h=640", id="rotation-90-hflip"),
    pytest.param(_matrix(0, ONE, ONE, 0), "transpose=cclock_flip", "w=480:h=640", id="rotation-270-hflip"),
]
# Where the class only has to see that a turn is applied: a quarter turn, and the vflip with its own filter.
_TWO_TURNS = [TURNS[0], TURNS[4]]
SURFACE_GPUS = [
    pytest.param("NVIDIA", "cuda", "scale_cuda", id="cuda"),
    pytest.param("INTEL", "/dev/dri/renderD128", "scale_vaapi", id="intel-vaapi"),
    pytest.param("AMD", "/dev/dri/renderD128", "scale_vaapi", id="amd-vaapi"),
]


class TestDisplayMatrixTurn:
    """The filters for a display matrix are the ones FFmpeg's autorotation picks: the angle, then the mirroring."""

    @pytest.mark.parametrize(("matrix", "turn", "box"), TURNS)
    def test_each_matrix_gets_ffmpegs_own_filters(self, matrix, turn, box):
        from media_preview_generator.display_rotation import rotation_filter

        assert rotation_filter(matrix) == turn

    @pytest.mark.parametrize(
        "matrix",
        [None, _matrix(ONE, 0, 0, ONE), (0,) * 9, (ONE, 0, 0), _matrix(46341, -46341, 46341, 46341)],
        ids=["none", "identity", "all-zero", "short", "45-degrees"],
    )
    def test_a_stream_shown_as_stored_or_at_an_angle_the_gpu_cant_mirror_gets_none(self, matrix):
        from media_preview_generator.display_rotation import rotation_filter

        assert rotation_filter(matrix) is None

    @pytest.mark.parametrize(("matrix", "turn", "box"), TURNS)
    def test_the_matrix_is_read_from_ffprobes_side_data(self, matrix, turn, box):
        from media_preview_generator.display_rotation import display_matrix

        assert display_matrix(json.loads(_ffprobe_side_data(matrix))["streams"][0]) == matrix

    @pytest.mark.parametrize(
        "stream",
        [
            {},
            {"side_data_list": None},
            {"side_data_list": 7},
            {"side_data_list": ["x", {"dv_profile": 5}]},
            {"side_data_list": [{"displaymatrix": "\n00000000: 1 2 x\n"}]},
            {"side_data_list": [{"displaymatrix": "\n00000000: 1 2 3\n"}]},
        ],
        ids=["no-side-data", "null", "number", "other-side-data", "not-numbers", "one-row"],
    )
    def test_a_stream_without_a_readable_matrix_has_none(self, stream):
        from media_preview_generator.display_rotation import display_matrix

        assert display_matrix(stream) is None

    def test_the_matrix_after_other_side_data_is_still_found(self):
        from media_preview_generator.display_rotation import display_matrix

        stream = json.loads(_ffprobe_side_data(_matrix(-ONE, 0, 0, ONE)))["streams"][0]
        stream["side_data_list"].insert(0, {"dv_profile": 8})
        assert display_matrix(stream) == _matrix(-ONE, 0, 0, ONE)


class TestDisplayTurn:
    """``generator.display_turn``: one ffprobe of the first video stream's display matrix, None when it can't say."""

    def test_asks_ffprobe_for_the_first_pictures_display_matrix_only(self):
        from media_preview_generator.processing.media_details import display_turn

        answer = _ffprobe_side_data(_matrix(0, -ONE, -ONE, 0))
        with patch("media_preview_generator.processing.media_details.ffprobe_output", return_value=answer) as ffprobe:
            assert display_turn("/m/v.mkv") == "transpose=clock_flip"
        assert ffprobe.call_args.args == (
            ["-select_streams", "V:0", "-show_entries", "stream_side_data=displaymatrix", "-of", "json"],
            "/m/v.mkv",
        )

    @pytest.mark.parametrize(
        "answer",
        [None, "not json", "[]", '{"streams": []}', '{"streams": ["x"]}'],
        ids=["no-answer", "not-json", "list", "no-video", "not-a-stream"],
    )
    def test_a_file_ffprobe_cant_read_is_taken_as_stored(self, answer):
        from media_preview_generator.processing.media_details import display_turn

        with patch("media_preview_generator.processing.media_details.ffprobe_output", return_value=answer):
            assert display_turn("/m/v.mkv") is None

    @needs_ffmpeg
    @pytest.mark.parametrize("container", ["mp4", "mkv"])
    @pytest.mark.parametrize(
        "display",
        [["-display_rotation", "90"], ["-display_rotation", "180"], ["-display_rotation", "270"], ["-display_hflip"],
         ["-display_vflip"], ["-display_rotation", "90", "-display_hflip"], ["-display_rotation", "270", "-display_hflip"]],
        ids=["90", "180", "270", "hflip", "vflip", "90-hflip", "270-hflip"],
    )  # fmt: skip
    def test_the_turn_read_from_the_file_is_the_one_ffmpeg_makes_itself(self, container, display, tmp_path):
        """Real files and FFmpeg: the filters read from the file, with FFmpeg's own turn off, give the CPU path's
        thumbnail, pixel for pixel and at its size, for MP4 and for Matroska (which MediaInfo reads no angle from)."""
        from PIL import Image, ImageChops

        from media_preview_generator.processing.media_details import display_turn

        ffmpeg = shutil.which("ffmpeg")
        stored = tmp_path / "stored.mp4"
        shown = tmp_path / f"shown.{container}"
        quiet = [ffmpeg, "-nostdin", "-loglevel", "error"]
        subprocess.run(
            [*quiet, "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=5:duration=1", "-c:v", "mpeg4", str(stored)],
            check=True,
            timeout=60,
        )
        subprocess.run([*quiet, *display, "-i", str(stored), "-c", "copy", str(shown)], check=True, timeout=60)
        turn = display_turn(str(shown))
        assert turn is not None
        theirs, ours = tmp_path / "ffmpeg.png", tmp_path / "ours.png"
        subprocess.run([*quiet, "-i", str(shown), "-frames:v", "1", "-vf", CPU_SCALE, str(theirs)], check=True)
        subprocess.run(
            [*quiet, "-noautorotate", "-i", str(shown), "-frames:v", "1", "-vf", f"{turn},{CPU_SCALE}", str(ours)],
            check=True,
        )

        with Image.open(theirs) as expected, Image.open(ours) as actual:
            assert actual.size == expected.size == ((135, 240) if "transpose" in turn else (320, 180))
            assert ImageChops.difference(actual.convert("RGB"), expected.convert("RGB")).getbbox() is None


class TestRotatedVideo:
    """FFmpeg turns and mirrors a stream's frames as its display matrix says only when they are in memory: the CPU's,
    and those of a GPU whose frames FFmpeg downloads (VideoToolbox). Frames that stay on the GPU (CUDA, VAAPI)
    are turned after their download and sized by the CPU's scale, so a portrait 16:9 video's thumbnails are 135x240
    there too."""

    @staticmethod
    def _command(mock_config, temp_dir, gpu, device, matrix, *, hdr_fmt=None, probes=None) -> list[str]:
        ran = generate(
            mock_config, temp_dir, gpu=gpu, device=device, hdr_format=hdr_fmt, matrix=matrix, turn_probes=probes
        )
        return ran.commands[0]

    @pytest.mark.parametrize(("matrix", "turn", "box"), _TWO_TURNS)
    @pytest.mark.parametrize(("gpu", "device", "scaler"), SURFACE_GPUS)
    @pytest.mark.parametrize(("hdr_fmt", "fmt"), [(None, "nv12"), ("SMPTE ST 2086", "p010le")], ids=["sdr", "hdr10"])
    def test_frames_kept_on_the_gpu_are_turned_after_download_and_sized_as_on_the_cpu(
        self, tmp_path, mock_config, gpu, device, scaler, matrix, turn, box, hdr_fmt, fmt
    ):
        args = self._command(mock_config, str(tmp_path), gpu, device, matrix, hdr_fmt=hdr_fmt)
        vf = args[args.index("-vf") + 1]

        assert args[args.index("-hwaccel_output_format") + 1] in {"cuda", "vaapi"}
        assert f"{scaler}={box}:force_original_aspect_ratio=decrease" in vf
        assert vf.index(f"hwdownload,format={fmt}") < vf.index(turn)
        assert vf.endswith(f",{turn},{CPU_SCALE}"), vf
        if hdr_fmt:
            assert vf.index("tonemap=hable") < vf.index(turn), "tone mapped on the even-sized frame, then turned"

    @pytest.mark.parametrize(("matrix", "turn", "box"), TURNS)
    def test_on_cuda_the_turn_follows_the_download_directly(self, tmp_path, mock_config, matrix, turn, box):
        args = self._command(mock_config, str(tmp_path), "NVIDIA", "cuda", matrix)

        assert args[args.index("-vf") + 1] == (
            f"fps=fps=0.2:round=up:start_time=0,scale_cuda={box}:force_original_aspect_ratio=decrease:force_divisible_by=2:"
            f"format=nv12,hwdownload,format=nv12,{turn},{CPU_SCALE}"
        )

    @pytest.mark.parametrize(
        "matrix", [None, _matrix(ONE, 0, 0, ONE), _matrix(46341, -46341, 46341, 46341)], ids=["none", "identity", "45"]
    )
    @pytest.mark.parametrize(("gpu", "device", "scaler"), SURFACE_GPUS)
    def test_a_stream_shown_as_stored_keeps_its_gpu_scale(self, tmp_path, mock_config, gpu, device, scaler, matrix):
        args = self._command(mock_config, str(tmp_path), gpu, device, matrix)
        vf = args[args.index("-vf") + 1]

        assert f"{scaler}=w=320:h=240:force_original_aspect_ratio=decrease" in vf
        assert "transpose" not in vf and "flip" not in vf
        assert CPU_SCALE not in vf

    @pytest.mark.parametrize(("matrix", "turn", "box"), _TWO_TURNS)
    @pytest.mark.parametrize(
        ("gpu", "device"),
        [(None, None), ("APPLE", None)],
        ids=["cpu", "videotoolbox"],
    )
    def test_frames_in_memory_are_left_to_ffmpegs_own_turn(self, tmp_path, mock_config, gpu, device, matrix, turn, box):
        args = self._command(mock_config, str(tmp_path), gpu, device, matrix)
        vf = args[args.index("-vf") + 1]

        assert "-hwaccel_output_format" not in args
        assert vf.endswith(f",{CPU_SCALE}") and turn not in vf, vf

    @pytest.mark.parametrize("gpu", [None, "APPLE"], ids=["cpu", "videotoolbox"])
    def test_a_worker_whose_frames_are_in_memory_doesnt_probe_the_turn(self, tmp_path, mock_config, gpu):
        probes: list[list[str]] = []
        self._command(mock_config, str(tmp_path), gpu, None, _matrix(0, -ONE, ONE, 0), probes=probes)

        assert probes == []

    @pytest.mark.parametrize(("matrix", "turn", "box"), _TWO_TURNS)
    @pytest.mark.parametrize(
        ("gpu", "device", "download"),
        [("INTEL", "/dev/dri/renderD128", "hwdownload,format=nv12,format=yuv420p"),
         ("AMD", "/dev/dri/renderD128", "hwdownload,format=yuv420p")],
        ids=["intel-opencl", "amd-vulkan"],
    )  # fmt: skip
    def test_dolby_vision_profile_5_on_vaapi_is_turned_after_its_download(
        self, tmp_path, mock_config, gpu, device, download, matrix, turn, box
    ):
        args = self._command(mock_config, str(tmp_path), gpu, device, matrix, hdr_fmt="Dolby Vision")
        vf = args[args.index("-vf") + 1]

        assert vf.endswith(f"{download},{turn},{CPU_SCALE}"), vf

    @pytest.mark.parametrize(("matrix", "turn", "box"), _TWO_TURNS)
    def test_dolby_vision_profile_5_on_nvidia_uploads_frames_ffmpeg_turned(
        self, tmp_path, mock_config, matrix, turn, box
    ):
        args = self._command(mock_config, str(tmp_path), "NVIDIA", "cuda", matrix, hdr_fmt="Dolby Vision")
        vf = args[args.index("-vf") + 1]

        assert "-hwaccel_output_format" not in args
        assert "hwupload" in vf and turn not in vf, vf

    @staticmethod
    def _retried_commands(mock_config, temp_dir, gpu, device, matrix, hdr_fmt) -> list[list[str]]:
        """Every FFmpeg command of a file whose every run fails with a tone-mapping error, through each retry tier to
        the CPU hand-off."""
        ran = generate(
            mock_config,
            temp_dir,
            gpu=gpu,
            device=device,
            hdr_format=hdr_fmt,
            matrix=matrix,
            runs=(FfmpegRun(1),),
            patches={"classify_dv_safe_retry_reason": "Tone mapping failed"},
        )
        assert isinstance(ran.result, CodecNotSupportedError)
        return ran.commands

    @pytest.mark.parametrize(("matrix", "turn", "box"), _TWO_TURNS)
    @pytest.mark.parametrize(
        ("gpu", "device"), [("NVIDIA", "cuda"), ("INTEL", "/dev/dri/renderD128")], ids=["cuda", "vaapi"]
    )
    def test_the_dv_safe_retry_keeps_the_turn_once(self, tmp_path, mock_config, gpu, device, matrix, turn, box):
        commands = self._retried_commands(mock_config, str(tmp_path), gpu, device, matrix, "SMPTE ST 2086")
        retry_vf = commands[-1][commands[-1].index("-vf") + 1]

        assert len(commands) >= 2 and "tonemap" not in retry_vf
        assert retry_vf.endswith(f"hwdownload,format=nv12,{turn},{CPU_SCALE}") or retry_vf.endswith(
            f"hwdownload,format=nv12,scale=trunc(iw/2)*2:trunc(ih/2)*2,{turn},{CPU_SCALE}"
        ), retry_vf
        assert all(command[command.index("-vf") + 1].count(turn) == 1 for command in commands)

    @pytest.mark.parametrize(("matrix", "turn", "box"), _TWO_TURNS)
    def test_dolby_vision_profile_5s_software_retry_leaves_the_turn_to_ffmpeg(
        self, tmp_path, mock_config, matrix, turn, box
    ):
        commands = self._retried_commands(
            mock_config, str(tmp_path), "INTEL", "/dev/dri/renderD128", matrix, "Dolby Vision"
        )
        software = [command for command in commands if "-hwaccel" not in command]
        vfs = [command[command.index("-vf") + 1] for command in commands]

        assert len(software) == 1, "the software decode + libplacebo tier ran"
        software_vf = software[0][software[0].index("-vf") + 1]
        assert "libplacebo" in software_vf and turn not in software_vf, "its frames are in memory: FFmpeg turns them"
        assert vfs[0].endswith(f",{turn},{CPU_SCALE}"), "the OpenCL tier downloads surfaces and turns them"
        assert vfs[-1].endswith(f",{turn},{CPU_SCALE}") and "tonemap" not in vfs[-1], "the DV-safe tier too"


class TestFfmpegThreadFlags:
    """Test that FFmpeg thread cap flags are applied correctly."""

    def test_gpu_path_includes_thread_cap(self, tmp_path, mock_config):
        mock_config.ffmpeg_threads = 2

        args = generate(mock_config, str(tmp_path), gpu="NVIDIA", device="cuda").commands[0]

        assert _after(args, "-threads") == "2"
        assert _after(args, "-filter_threads") == "2"
        # Hardware decode caps the video decoder too, so GPU workers don't oversubscribe.
        assert _after(args, "-threads:v") == "1"

    def test_cpu_path_omits_thread_cap(self, tmp_path, mock_config):
        """Software decode may use all cores (issue #212)."""
        mock_config.ffmpeg_threads = 2

        args = generate(mock_config, str(tmp_path)).commands[0]

        assert "-threads:v" not in args
        assert "-threads" not in args

    def test_gpu_path_zero_threads_omits_cap(self, tmp_path, mock_config):
        mock_config.ffmpeg_threads = 0

        args = generate(mock_config, str(tmp_path), gpu="NVIDIA", device="cuda").commands[0]

        assert "-threads" not in args


# One row per check generate_images makes between two FFmpeg runs, with the run that leads to it. The check before
# tonemap_cuda's libplacebo retry is in TestDV5NvidiaTonemapCuda.
_BEFORE_EACH_RETRY = [
    pytest.param({"runs": (FfmpegRun(1), FfmpegRun())}, id="full-decode-after-keyframes"),
    pytest.param({"duration_ms": 600_000, "runs": (FfmpegRun(0, frames=1), FfmpegRun())}, id="short-fast-pass"),
    pytest.param(
        {
            "gpu": "INTEL",
            "device": "/dev/dri/renderD128",
            "hdr_format": "Dolby Vision",
            "runs": (FfmpegRun(1), FfmpegRun()),
        },
        id="software-libplacebo",
    ),
    pytest.param({"hdr_format": "Dolby Vision", "runs": (FfmpegRun(1), FfmpegRun())}, id="dv-safe-filter"),
    pytest.param(
        # Stalled part-way: no other filter chain is tried, so only the hand-off's own check can stop it.
        {"gpu": "NVIDIA", "runs": (FfmpegRun(-9, STALL_WATCHDOG_LINE + "\n", frames=40), FfmpegRun())},
        id="hand-off-to-the-cpu",
    ),
]


class TestCancellation:
    """Test that cancellation kills FFmpeg and skips retries."""

    def test_cancel_kills_ffmpeg_process(self, tmp_path, mock_config):
        ran = generate(mock_config, str(tmp_path), runs=(FfmpegRun(returncode=None),), cancel_check=lambda: True)

        assert isinstance(ran.result, CancellationError)
        ran.processes[0].terminate.assert_called_once_with()

    @pytest.mark.parametrize("file", _BEFORE_EACH_RETRY)
    def test_cancel_between_two_runs_starts_no_second_one(self, tmp_path, mock_config, file):
        ran = generate(mock_config, str(tmp_path), cancel_after_runs=1, **file)

        assert isinstance(ran.result, CancellationError)
        assert len(ran.commands) == 1

    def test_cancel_after_pause_resumes_before_terminating(self, tmp_path, mock_config):
        """A SIGTERM sent to a stopped FFmpeg waits behind the SIGSTOP, so it is resumed first."""
        paused = iter([True])
        cancelled = iter([False])

        ran = generate(
            mock_config,
            str(tmp_path),
            runs=(FfmpegRun(returncode=None),),
            pause_check=lambda: next(paused, False),
            cancel_check=lambda: next(cancelled, True),
        )

        assert isinstance(ran.result, CancellationError)
        sent = [call[0] if call[0] != "send_signal" else call[1][0] for call in ran.processes[0].method_calls]
        assert sent.index(signal.SIGCONT) < sent.index("terminate")

    def test_cancel_falls_back_to_kill_when_terminate_times_out(self, tmp_path, mock_config):
        """An FFmpeg that ignores SIGTERM would keep its worker and GPU context."""
        ignores_sigterm = FfmpegRun(returncode=None, waits=(subprocess.TimeoutExpired("ffmpeg", 5), None))

        ran = generate(mock_config, str(tmp_path), runs=(ignores_sigterm,), cancel_check=lambda: True)

        assert isinstance(ran.result, CancellationError)
        (proc,) = ran.processes
        proc.terminate.assert_called_once_with()
        proc.kill.assert_called_once_with()
        assert proc.wait.call_count == 2, "waited for again after the kill, or a zombie is left"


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


class TestSkipFrameInitialDefaults:
    """Test that ``-skip_frame:v nokey`` is applied to the first FFmpeg
    attempt on every path except DV Profile 5 / libplacebo (issue #216).
    """

    @pytest.mark.parametrize(
        ("hdr_format", "transfer"),
        [(None, None), ("Dolby Vision / SMPTE ST 2086", "PQ")],
        ids=["sdr", "dv-profile8-hdr10"],
    )
    def test_first_attempt_uses_skip_frame(self, tmp_path, mock_config, hdr_format, transfer):
        (args,) = generate(mock_config, str(tmp_path), hdr_format=hdr_format, transfer=transfer).commands

        assert _after(args, "-skip_frame:v") == "nokey"

    def test_retry_drops_skip_frame_when_first_attempt_fails(self, tmp_path, mock_config):
        first, retry = generate(mock_config, str(tmp_path), runs=(FfmpegRun(1), FfmpegRun())).commands

        assert "-skip_frame:v" in first
        assert "-skip_frame:v" not in retry


class TestBuildDV5Vf:
    """The exact filter chain of each DV5 path. ``fps`` comes first in all of them, so dropped frames are never
    tone-mapped (libplacebo ran out of Vulkan memory on NVIDIA Turing otherwise)."""

    _BASE_SCALE = "scale=w=320:h=240:force_original_aspect_ratio=decrease"

    @pytest.mark.parametrize(
        ("path_kind", "expected"),
        [
            pytest.param(
                DV5_PATH_INTEL_OPENCL,
                "fps=fps=0.5:round=up:start_time=0,"
                "setparams=color_primaries=bt2020:"
                "color_trc=smpte2084:colorspace=bt2020nc,"
                "hwmap=derive_device=opencl:mode=read,"
                "tonemap_opencl=format=nv12:p=bt709:t=bt709:"
                "m=bt709:tonemap=reinhard"
                ":desat=0:tradeoff=0,"
                f"hwdownload,format=nv12,format=yuv420p,{_BASE_SCALE}",
                id="intel_opencl",
            ),
            pytest.param(
                DV5_PATH_VAAPI_VULKAN,
                "fps=fps=0.5:round=up:start_time=0,"
                "hwmap=derive_device=vulkan,"
                "libplacebo=tonemapping=reinhard"
                ":format=yuv420p"
                ":contrast=1.3:saturation=1.3,"
                f"hwdownload,format=yuv420p,{_BASE_SCALE}",
                id="vaapi_vulkan",
            ),
            pytest.param(
                DV5_PATH_LIBPLACEBO,
                "fps=fps=0.5:round=up:start_time=0,"
                "hwupload,"
                "libplacebo=tonemapping=reinhard"
                ":format=yuv420p"
                ":contrast=1.3:saturation=1.3,"
                f"hwdownload,format=yuv420p,{_BASE_SCALE}",
                id="libplacebo_hwupload",
            ),
            pytest.param(
                DV5_PATH_NVIDIA_CUDA,
                "fps=fps=0.5:round=up:start_time=0,"
                "tonemap_cuda=format=nv12:p=bt709:t=bt709:m=bt709:tonemap=reinhard"
                ":desat=0:tradeoff=0:apply_dovi=1,"
                f"hwdownload,format=nv12,format=yuv420p,{_BASE_SCALE}",
                id="nvidia_cuda",
            ),
        ],
    )
    def test_chain_is_byte_identical(self, path_kind, expected):
        got = build_dv5_vf(
            path_kind=path_kind,
            tonemap_algorithm="reinhard",
            fps_value=0.5,
            base_scale=self._BASE_SCALE,
        )
        assert got == expected

    def test_nvidia_cuda_chain_turns_after_download_when_turn_given(self):
        # The caller puts the turn at the front of base_scale; it must land after hwdownload (CPU frames).
        got = build_dv5_vf(
            path_kind=DV5_PATH_NVIDIA_CUDA,
            tonemap_algorithm="hable",
            fps_value=0.5,
            base_scale=f"transpose=clock,{self._BASE_SCALE}",
        )
        assert got.endswith(f"hwdownload,format=nv12,format=yuv420p,transpose=clock,{self._BASE_SCALE}")
        assert got.index("tonemap_cuda=") < got.index("hwdownload") < got.index("transpose=clock")

    def test_unknown_path_kind_raises(self):
        with pytest.raises(ValueError, match="Unknown DV5 path_kind"):
            build_dv5_vf(
                path_kind="not_a_real_path",
                tonemap_algorithm="reinhard",
                fps_value=0.5,
                base_scale=self._BASE_SCALE,
            )
