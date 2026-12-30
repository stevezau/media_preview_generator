"""BIF packing and ``generate_images``: its command, thread caps, cancellation and first attempt."""

import itertools
import os
import signal
import struct
import subprocess
import time
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.output.bif_writer import generate_bif
from media_preview_generator.processing.ffmpeg_exits import (
    FFMPEG_STALL_TIMEOUT_SEC,
    STALL_WATCHDOG_LINE,
    CancellationError,
    CodecNotSupportedError,
)
from tests.helpers.ffprobe_through_run import ffprobe_through_run  # noqa: F401 - a fixture
from tests.helpers.scripted_ffmpeg import (
    FfmpegRun,
    _after,
    _safe_keyframe_probe,  # noqa: F401 - fixtures
    generate,
)

pytestmark = pytest.mark.usefixtures("ffprobe_through_run")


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

    def test_retry_decodes_more_than_keyframes_when_first_attempt_fails(self, tmp_path, mock_config):
        first, retry = generate(mock_config, str(tmp_path), runs=(FfmpegRun(1), FfmpegRun())).commands

        assert _after(first, "-skip_frame:v") == "nokey"
        assert _after(retry, "-skip_frame:v") == "noref"
