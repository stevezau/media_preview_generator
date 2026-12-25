"""What the generator's retry cascade does with a file, and says about it, when FFmpeg's runs fail.

The FFmpeg runner is scripted (``tests/helpers/ffmpeg_runs.py``); the cascade itself runs for real.
"""

from __future__ import annotations

import pytest

from media_preview_generator.processing import ffmpeg_exits, generator
from tests.helpers import ffmpeg_runs
from tests.helpers.ffmpeg_runs import NO_DECODER_EXIT, NO_DECODER_STDERR, UNKNOWN_AUDIO_CODEC

SUBTITLE_WARNING = (
    "[matroska,webm @ 0x5c1f] Could not find codec parameters for stream 2 "
    "(Subtitle: hdmv_pgs_subtitle (pgssub)): unspecified size"
)
VIDEO_WARNING = (
    "[matroska,webm @ 0x5c1f] Could not find codec parameters for stream 0 (Video: hevc, none): unspecified size"
)
HEVC_LISTING = "Stream #0:0(eng): Video: hevc (Main 10), yuv420p10le(tv), 3840x2160, 23.98 fps"
IO_LINE = "[in#0/matroska @ 0x5617a0] Error during demuxing: Input/output error"
DRIVER_LINE = "[hevc @ 0x5cd5] Failed setup for format cuda: hwaccel initialisation returned error."
UNNAMED_EXIT = 218


class TestAWarningAboutAnotherStreamIsNotACodecError:
    """FFmpeg warns about a picture subtitle or an unknown audio track of files whose video decodes fine."""

    @pytest.mark.parametrize("warning", [SUBTITLE_WARNING, UNKNOWN_AUDIO_CODEC], ids=["subtitle", "audio"])
    @pytest.mark.parametrize(
        ("rc", "stderr", "kind"),
        [
            (ffmpeg_runs.IO_ERROR, [IO_LINE], "io_error"),
            (1, [DRIVER_LINE], "hwaccel"),
            (-9, [], "signal"),
            (UNNAMED_EXIT, ["Conversion failed!"], "hwaccel"),
        ],
        ids=["io-error", "driver-error", "sigkill", "unnamed"],
    )
    def test_the_hand_off_keeps_its_own_reason(self, ffmpeg_run, warning, rc, stderr, kind):
        outcome = ffmpeg_run([(rc, 0, HEVC_LISTING, warning, *stderr)], gpu="NVIDIA")

        ffmpeg_runs.assert_handed_to_cpu(outcome)
        assert outcome.result.kind == kind
        assert ffmpeg_exits.GPU_LACKS_FORMAT not in str(outcome.result)

    def test_a_warning_about_the_video_is_one(self, ffmpeg_run):
        outcome = ffmpeg_run([(UNNAMED_EXIT, 0, VIDEO_WARNING)], gpu="NVIDIA")

        ffmpeg_runs.assert_handed_to_cpu(outcome)
        assert outcome.result.kind == "codec"


class TestAGpuFailureWithNoKnownCause:
    """The CPU may still decode the file, so it gets its try, as for a failure the app can name."""

    def test_goes_to_the_cpu(self, ffmpeg_run):
        outcome = ffmpeg_run([(UNNAMED_EXIT, 0, "Conversion failed!")], gpu="NVIDIA")

        ffmpeg_runs.assert_handed_to_cpu(outcome)
        assert outcome.result.kind == "hwaccel"
        assert ffmpeg_runs._warned(outcome, "failed without writing a thumbnail", f"exit code {UNNAMED_EXIT}")

    def test_ends_there_on_a_cpu_worker(self, ffmpeg_run):
        outcome = ffmpeg_run([(UNNAMED_EXIT, 0, "Conversion failed!")], gpu=None)

        ffmpeg_runs.assert_failed(outcome, UNNAMED_EXIT)

    def test_not_while_the_app_is_stopping(self, ffmpeg_run, monkeypatch):
        monkeypatch.setattr(generator, "is_shutting_down", lambda: True)
        monkeypatch.setattr(ffmpeg_exits, "is_shutting_down", lambda: True)

        outcome = ffmpeg_run([(UNNAMED_EXIT, 0, "Conversion failed!")], gpu="NVIDIA")

        assert not isinstance(outcome.result, Exception)

    @pytest.mark.parametrize(
        ("rc", "stderr"),
        [
            (NO_DECODER_EXIT, NO_DECODER_STDERR),
            (183, ["Error opening input files: Invalid data found when processing input"]),
        ],
        ids=["no-decoder", "unreadable-file"],
    )
    def test_not_when_every_device_would_fail_the_same_way(self, ffmpeg_run, rc, stderr):
        outcome = ffmpeg_run([(rc, 0, *stderr)], gpu="NVIDIA")

        assert not isinstance(outcome.result, Exception), outcome.result
        assert [f["exit_code"] for f in outcome.failures] == [rc]
