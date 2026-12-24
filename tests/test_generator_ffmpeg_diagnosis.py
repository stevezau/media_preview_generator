"""How the generator reads what a failed FFmpeg run left behind: its exit code and its stderr."""

from __future__ import annotations

import pytest

from media_preview_generator.processing.generator import InputVideoStream, input_video_stream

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
