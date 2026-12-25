"""How the generator reads what a failed FFmpeg run left behind: its exit code and its stderr."""

from __future__ import annotations

import signal

import pytest

from media_preview_generator.processing.exit_signals import exit_signal
from media_preview_generator.processing.generator import (
    FALLBACK_SIGNAL,
    InputVideoStream,
    _crash_signal,
    _diagnose_ffmpeg_exit_code,
    _is_signal_killed,
    _was_interrupted,
    gpu_hand_off,
    input_video_stream,
)

COVER = "  Stream #0:0: Video: mjpeg (Baseline), yuvj420p(pc, bt470bg/unknown/unknown), 600x900, 90k tbr (attached pic)"
HEVC = "  Stream #0:1(eng): Video: hevc (Main 10), yuv420p10le(tv, bt2020nc/bt2020/smpte2084), 3840x2160, 24 fps"
H264 = "Stream #0:0[0x1](und): Video: h264 (High) (avc1 / 0x31637661), yuv420p(progressive), 1920x800, 24 fps"
UNKNOWN = "Stream #0:0: Video: none (encv / 0x76636E65), none, 1920x1080, SAR 1:1 DAR 16:9, 23.98 tbr"
OUTPUT = "Stream #0:0: Video: mjpeg, yuvj420p(pc), 320x180, q=2-31, 200 kb/s, 0.1 fps"


class TestInputVideoStream:
    @pytest.mark.parametrize(
        ("stderr", "expected"),
        [
            ([H264], InputVideoStream("h264", "yuv420p", H264)),
            ([UNKNOWN], InputVideoStream("none", "none", UNKNOWN)),
            ([COVER, HEVC], InputVideoStream("hevc", "yuv420p10le", HEVC)),
            ([HEVC, H264], InputVideoStream("hevc", "yuv420p10le", HEVC)),
            # FFmpeg lists the output's stream the same way, after the input's.
            ([H264, OUTPUT], InputVideoStream("h264", "yuv420p", H264)),
            (["Stream #0:0: Video: h264"], InputVideoStream("h264", None, "Stream #0:0: Video: h264")),
            ([COVER], None),
            (["Stream #0:0: Audio: aac (LC), 48000 Hz, stereo, fltp"], None),
            ([], None),
        ],
        ids=[
            "h264",
            "unknown-codec",
            "cover-first",
            "two-videos",
            "output-after",
            "no-format",
            "cover",
            "audio",
            "none",
        ],
    )
    def test_is_the_first_real_video_stream(self, stderr, expected):
        assert input_video_stream(stderr) == expected


STOPS = [signal.SIGHUP, signal.SIGINT, signal.SIGKILL, signal.SIGTERM]
CRASHES = [signal.SIGSEGV, signal.SIGABRT, signal.SIGBUS, signal.SIGFPE, signal.SIGILL]


class TestExitSignal:
    """One reading of a signalled exit, raw from Popen (-n) or as a wrapper shell's 128 + n, behind every classifier."""

    @pytest.mark.parametrize("shell", [False, True], ids=["raw", "128+n"])
    @pytest.mark.parametrize("sig", STOPS + CRASHES, ids=lambda s: s.name)
    def test_the_classifiers_agree(self, sig, shell):
        rc = 128 + sig if shell else -sig

        assert exit_signal(rc) == sig
        assert _diagnose_ffmpeg_exit_code(rc) == f"signal:{sig.name}"
        assert _crash_signal(rc) == (sig if sig in CRASHES else None)
        assert _was_interrupted(rc, []) is (sig in STOPS)

    @pytest.mark.parametrize(
        "rc",
        [0, 1, 140, 146, 152, 187, 226, 228, 243, 251, 255],
        ids=[
            "ok",
            "error",
            "ESTALE",
            "ETIMEDOUT",
            "ECONNRESET",
            "no-decoder",
            "EROFS",
            "ENOSPC",
            "EACCES",
            "EIO",
            "255",
        ],
    )
    def test_ffmpegs_own_exit_codes_are_not_signals(self, rc):
        """FFmpeg exits with 256 - errno: 140 would read as SIGUSR2 and hide a stale network share."""
        assert exit_signal(rc) is None
        assert _is_signal_killed(rc) is False

    def test_a_full_quota_is_not_an_abort(self):
        """134 is EDQUOT and a shell's SIGABRT; the stderr tells which."""
        over_quota = ["[out#0/image2 @ 0x55] Error writing trailer: Disk quota exceeded"]

        assert _diagnose_ffmpeg_exit_code(134, over_quota) == "folder_write_error"
        assert _diagnose_ffmpeg_exit_code(134, []) == "signal:SIGABRT"
        assert _is_signal_killed(134) is False
        assert _is_signal_killed(-signal.SIGABRT) is True

    def test_a_signal_without_a_name_keeps_its_number(self):
        assert _diagnose_ffmpeg_exit_code(-200) == "signal:200"

    @pytest.mark.parametrize("rc", [-11, 139], ids=["raw", "128+n"])
    def test_a_gpu_crash_without_frames_goes_to_the_cpu_and_shows_the_signals_number(self, rc):
        handed = gpu_hand_off(rc, [], [], stopped_part_way=False, hwaccel="cuda")

        assert handed == (FALLBACK_SIGNAL, "signal kill (signal 11)")
