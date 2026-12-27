"""``run_decode``: streaming, failures, cancelling and a GPU that can't decode the file."""

from __future__ import annotations

import os
import signal
import sys
import textwrap
import threading
import time

import numpy as np
import pytest

from media_preview_generator import utils
from media_preview_generator.markers.credits import frames
from media_preview_generator.markers.credits.frames import (
    DecodeCancelledError,
    DecodeTimeoutError,
    FrameDecodeError,
    GpuDecodeError,
    GpuReadNothingError,
)
from media_preview_generator.subprocesses.freeze import Freeze
from tests.helpers.waiting import wait_for
from tests.markers.credits.frames_helpers import BRIGHT_BOXES, _assert_gone, _detector, _gone, _reapers
from tests.markers.credits.helpers import VERDICT, cant_decode_lines, fake_ffmpeg
from tests.markers.fakes import read_count as _progress
from tests.markers.fakes import warnings_in


class _ExpiredOnce(Freeze):
    """Never paused; its clock jumps an hour once ``happened()``, so a decode's time limit runs out exactly then."""

    def __init__(self, happened) -> None:
        super().__init__()
        self._happened = happened

    def clock(self) -> float:
        return super().clock() + (3600.0 if self._happened() else 0.0)


def _settled_progress(progress, *, quiet_s: float = 0.4, within_s: float = 10.0) -> int:
    """Frames the decoder has written once it stops advancing (blocked on a full pipe) or has written them all."""
    last, since = -1, time.monotonic()
    deadline = since + within_s
    while time.monotonic() < deadline:
        now = _progress(progress)
        if now != last:
            last, since = now, time.monotonic()
        elif time.monotonic() - since >= quiet_s:
            break
        time.sleep(0.02)
    return last


def _readers() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "credits-frames"]


def _frames_refused(stream: str) -> str:
    """``stream``'s listing, then the GPU-side filter refusing its frames before one is written (exit 218)."""
    return (
        f"  {stream}\n"
        "Impossible to convert between the formats supported by the filter 'graph -1 input from stream 0:0' "
        "and the filter 'auto_scale_0'\n"
        "[vf#0:0 @ 0x2] Error reinitializing filters!\nConversion failed!\n"
    )


class TestRunDecode:
    def test_rows_pair_boxes_luma_and_pts_in_decode_order(self):
        calls: list[np.ndarray] = []
        values = [10, 250, 250, 120, 5]
        pts = ["5100.1234", "5102.5", "5101.9", "5104", "5106.0005"]
        before = _reapers()
        rows = frames.run_decode(
            fake_ffmpeg(values, pts), hw_active=False, pts_offset_s=0.0, detect_boxes=_detector(calls), chunk_frames=2
        )
        assert rows == [
            (5100.123, 0, 10.0, ()),
            (5102.5, 3, 250.0, BRIGHT_BOXES),
            (5101.9, 3, 250.0, BRIGHT_BOXES),
            (5104.0, 0, 120.0, ()),
            (5106.001, 0, 5.0, ()),
        ]
        assert [c.shape for c in calls] == [(2, 180, 320), (2, 180, 320), (1, 180, 320)]
        assert calls[0].dtype == np.uint8 and int(calls[0][1, 5, 5]) == 250  # the Y plane, not the chroma
        assert _reapers() == before  # a decode that ended cleanly closes its own pipe, no reaper

    def test_with_colour_each_frame_comes_whole_and_its_luma_stays_the_pictures(self):
        calls: list[np.ndarray] = []
        rows = frames.run_decode(
            fake_ffmpeg([10, 250, 120], ["1", "2", "3"]), hw_active=False, pts_offset_s=0.0,
            detect_boxes=_detector(calls), chunk_frames=2, with_colour=True,
        )  # fmt: skip
        assert [c.shape for c in calls] == [(2, 270, 320), (1, 270, 320)]
        assert (calls[0][1, :180] == 250).all() and (calls[0][1, 180:] == 128).all()
        assert [row[2] for row in rows] == [10.0, 250.0, 120.0]

    def test_a_frame_at_scale_2_is_read_whole_and_its_boxes_come_back_in_320x180_pixels(self):
        # The roll rule's pixel numbers (the band's 32 px, the overlay boxes) are the 320x180 frame's, so a box found on
        # the 640x360 frame is halved: inclusive pixel indices 0..639 become 0..319, and a frame-wide box stays
        # frame-wide.
        calls: list[np.ndarray] = []

        def detect(planes: np.ndarray) -> list[tuple[tuple[int, int, int, int], ...]]:
            calls.append(planes.copy())
            return [((0, 0, 639, 359), (321, 181, 323, 183))] * len(planes)

        rows = frames.run_decode(
            fake_ffmpeg([10, 250], ["1", "2"], width=640, height=360),
            hw_active=False,
            pts_offset_s=0.0,
            detect_boxes=detect,
            scale=2,
        )
        halved = ((0, 0, 319, 179), (160, 90, 161, 91))
        assert rows == [(1.0, 2, 10.0, halved), (2.0, 2, 250.0, halved)]
        assert [c.shape for c in calls] == [(2, 360, 640)]
        assert int(calls[0][1, 359, 639]) == 250  # the whole Y plane of the larger frame, not the chroma after it

    def test_a_frame_with_no_one_or_several_boxes_keeps_its_own_boxes_and_their_count(self):
        # The count the roll rule reads and the positions the next rules read come from one detection call and must
        # agree, frame by frame: a row's second field is the length of its fourth.
        per_frame = [(), (BRIGHT_BOXES[0],), BRIGHT_BOXES]

        rows = frames.run_decode(
            fake_ffmpeg([10, 20, 30], ["1", "2", "3"]),
            hw_active=False,
            pts_offset_s=0.0,
            detect_boxes=lambda planes: per_frame[: len(planes)],
            chunk_frames=3,
        )
        assert [(row[1], row[3]) for row in rows] == [(0, ()), (1, (BRIGHT_BOXES[0],)), (3, BRIGHT_BOXES)]
        assert all(row[1] == len(row[3]) for row in rows)

    def test_a_detector_that_answers_lists_gives_rows_of_tuples(self):
        # The helper's JSON answers arrive as lists; rows must hold tuples, so a row can be a dict key, compared and
        # stored without a copy of its own.
        rows = frames.run_decode(
            fake_ffmpeg([10], ["1"]),
            hw_active=False,
            pts_offset_s=0.0,
            detect_boxes=lambda planes: [[[10, 20, 30, 40]]] * len(planes),
        )
        assert rows == [(1.0, 1, 10.0, ((10, 20, 30, 40),))]
        assert isinstance(rows[0][3], tuple) and isinstance(rows[0][3][0], tuple)

    def test_luma_is_the_mean_rounded_to_a_tenth(self):
        # 36 % of the pixels at 34 and the rest at 33 average 33.36: only rounding to a tenth gives 33.4 (a uniform
        # plane's mean is already whole, so it can't tell).
        script = textwrap.dedent("""
            import sys
            sys.stderr.write("[Parsed_showinfo_3 @ 0x1] n:0 pts:0 pts_time:1 duration:1\\n")
            sys.stdout.buffer.write(bytes([34]) * 20736 + bytes([33]) * (57600 - 20736) + bytes([128]) * 28800)
        """)
        rows = frames.run_decode(
            [sys.executable, "-c", script], hw_active=False, pts_offset_s=0.0, detect_boxes=lambda p: [()]
        )
        assert rows == [(1.0, 0, 33.4, ())]

    def test_a_frame_without_a_timestamp_drops_its_own_row_only(self):
        # A NOPTS line in the middle: the frames after it must keep their own timestamps. Shifting them would move a
        # box count onto an earlier second and store a credits start there.
        calls: list[np.ndarray] = []
        rows = frames.run_decode(
            fake_ffmpeg([10, 250, 250], ["100", "NOPTS", "106"]),
            hw_active=False,
            pts_offset_s=0.0,
            detect_boxes=_detector(calls),
            chunk_frames=1,
        )
        assert rows == [(100.0, 0, 10.0, ()), (106.0, 3, 250.0, BRIGHT_BOXES)]

    def test_several_frames_without_timestamps_drop_only_their_own_rows(self):
        rows = frames.run_decode(
            fake_ffmpeg([10, 250, 250, 250, 5], ["100", "NOPTS", "104", "NOPTS", "108"]),
            hw_active=False,
            pts_offset_s=0.0,
            detect_boxes=_detector([]),
            chunk_frames=2,
        )
        assert rows == [(100.0, 0, 10.0, ()), (104.0, 3, 250.0, BRIGHT_BOXES), (108.0, 0, 5.0, ())]

    def test_a_partial_trailing_frame_is_ignored(self):
        rows = frames.run_decode(
            fake_ffmpeg([10], ["1"], extra_bytes=1000),
            hw_active=False,
            pts_offset_s=0.0,
            detect_boxes=lambda p: [()] * len(p),
        )
        assert rows == [(1.0, 0, 10.0, ())]

    @pytest.mark.parametrize(
        ("values", "pts", "extra", "message"),
        [
            ([10], ["1", "2"], 1000, "2 timestamps for 1 frames"),  # a showinfo line, then a half-written frame
            ([10, 10, 10], ["1", "2"], 0, "2 timestamps for 3 frames"),
        ],
    )
    def test_a_clean_exit_with_a_timestamp_missing_is_a_decode_error(self, values, pts, extra, message):
        # Pairing what's left would time later frames from earlier lines, and the wrong answer would be stored as good.
        with pytest.raises(FrameDecodeError, match=message) as excinfo:
            frames.run_decode(
                fake_ffmpeg(values, pts, extra_bytes=extra),
                hw_active=False,
                pts_offset_s=0.0,
                detect_boxes=lambda p: [()] * len(p),
            )
        assert type(excinfo.value) is FrameDecodeError

    @pytest.mark.parametrize(("hw", "error"), [(True, GpuDecodeError), (False, FrameDecodeError)])
    def test_a_non_zero_exit(self, hw, error):
        # Exact classes: a CPU exit must not look like a GPU failure (the worker would rerun it on the CPU again).
        with pytest.raises(FrameDecodeError, match="exited 3") as excinfo:
            frames.run_decode(
                fake_ffmpeg([10], ["1"], exit_code=3),
                hw_active=hw,
                pts_offset_s=0.0,
                detect_boxes=lambda p: [()] * len(p),
                name="Movie.mkv",
            )
        assert type(excinfo.value) is error

    # What jellyfin-ffmpeg 8.1.2 says for a 10-bit AV1 file on an NVIDIA GPU without AV1 decode (Pascal), the input and
    # the lines before its end kept.
    AV1_ON_A_GPU_WITHOUT_AV1 = (
        "Input #0, matroska,webm, from '/media/21 Bridges (2019).mkv':\n"
        "  Stream #0:0(eng): Video: av1 (libdav1d) (Main), yuv420p10le(tv, bt2020nc/bt2020/smpte2084), 3840x1600\n"
        "Stream mapping:\n"
        "  Stream #0:0 -> #0:0 (av1 (native) -> rawvideo (native))\n"
        "[av1 @ 0x5c0071e12a80] Hardware is lacking required capabilities\n"
        "[av1 @ 0x5c0071e12a80] Failed setup for format cuda: hwaccel initialisation returned error.\n"
        "[av1 @ 0x5c0071e12a80] Your platform doesn't support hardware accelerated AV1 decoding.\n"
        "[vist#0:0/av1 @ 0x5c0071e10e40] [dec:av1 @ 0x5c0071e12300] Decode error rate 1 exceeds maximum 0.666667\n"
        "[vist#0:0/av1 @ 0x5c0071e10e40] [dec:av1 @ 0x5c0071e12300] Terminating thread with return code -22 "
        "(Invalid argument)\n"
        "[out#0/rawvideo @ 0x5acf76549a40] Nothing was written into output file, because at least one of its streams "
        "received no packets.\n"
        "frame=    0 fps=0.0 q=0.0 Lsize=       0KiB time=N/A bitrate=N/A speed=N/A elapsed=0:00:08.64    \n"
        "Conversion failed!\n"
    )
    # A real NVIDIA GPU (Quadro P5000) on an H.264 High 10 file: NVDEC has no decoder for the profile, the driver is
    # fine. A High 4:4:4 file prints the same lines.
    H264_HI10P_ON_NVDEC = (
        "  Stream #0:0: Video: h264 (High 10), yuv420p10le(progressive), 1920x1080, 23.98 fps\n"
        "[h264 @ 0x5dbb72cb3c40] Hardware is lacking required capabilities\n"
        "[h264 @ 0x5dbb72cb3c40] Failed setup for format cuda: hwaccel initialisation returned error.\n"
        "Impossible to convert between the formats supported by the filter 'graph -1 input from stream 0:0' and the "
        "filter 'auto_scale_0'\n"
        "[vf#0:0 @ 0x5dbb72ce1040] Error reinitializing filters!\n"
        "Conversion failed!\n"
    )

    # An Intel UHD 770 (VAAPI) on an H.264 High 4:4:4 file, with this module's command: FFmpeg has no VAAPI decoder for
    # the profile, decodes it in software without a word and the GPU-side filter can't take the frames.
    H264_HIGH_444_ON_VAAPI = (
        "  Stream #0:0: Video: h264 (High 4:4:4 Predictive), yuv444p(tv, progressive), 640x360 [SAR 1:1 DAR 16:9]\n"
        "Impossible to convert between the formats supported by the filter 'graph -1 input from stream 0:0' and the "
        "filter 'auto_scale_0'\n"
        "[vf#0:0 @ 0x55ddfd537ec0] Error reinitializing filters!\n"
        "[vf#0:0 @ 0x55ddfd537ec0] Task finished with error code: -38 (Function not implemented)\n"
        "[vost#0:0/rawvideo @ 0x55ddfd4b2f40] [enc:rawvideo @ 0x55ddfd53a280] Could not open encoder before EOF\n"
        "[out#0/rawvideo @ 0x55ddfd4b2bc0] Nothing was written into output file, because at least one of its streams "
        "received no packets.\n"
        "Conversion failed!\n"
    )

    PRORES_STREAM = (
        "Stream #0:0[0x1]: Video: prores (4444) (ap4h / 0x68347061), yuv444p12le(progressive), 640x360, 9427 kb/s"
    )
    H264_STREAM = "Stream #0:0(eng): Video: h264 (High), yuv420p(tv, bt709, progressive), 1920x1080, 23.98 fps"

    @pytest.mark.parametrize(
        ("exit_code", "hwaccel", "stderr", "message", "kind"),
        [
            # No exit code after the decoder's verdict: a run stopped at it would say the kill's.
            (69, "cuda", AV1_ON_A_GPU_WITHOUT_AV1, "this GPU has no decoder for this file's AV1 video", "codec"),
            (
                69,
                "cuda",
                "[h264 @ 0x1] Decode error rate 1 exceeds maximum 0.666667\nConversion failed!\n",
                "the GPU can't decode this file's video (ffmpeg exited 69)",
                "codec",
            ),
            (
                251,
                "vaapi",
                "[hevc @ 0x1] Failed to sync surface 0x5 (operation failed).\n"
                "[vist#0:0/hevc @ 0x2] Decoding error: Input/output error\nConversion failed!\n",
                "the GPU's decoder hit a hardware or driver error (ffmpeg exited 251)",
                "hwaccel",
            ),
            (
                218,
                "cuda",
                H264_HI10P_ON_NVDEC,
                "this GPU has no decoder for this file's H.264 video (ffmpeg exited 218)",
                "codec",
            ),
            (
                218,
                "vaapi",
                H264_HIGH_444_ON_VAAPI,
                "this GPU has no decoder for this file's H.264 video (ffmpeg exited 218)",
                "codec",
            ),
            (
                218,
                "cuda",
                # The GPU decoded these frames: its filter chain refused them, not a codec it lacks.
                _frames_refused(
                    "Stream #0:0: Video: hevc (Main 10), yuv420p10le(tv, bt2020nc/bt2020/smpte2084), 3840x2160"
                ),
                "the GPU's decoder hit a hardware or driver error (ffmpeg exited 218)",
                "hwaccel",
            ),
            # FFmpeg has no ProRes decoder on NVDEC or VAAPI: it decoded in software without a word.
            (
                218,
                "cuda",
                _frames_refused(PRORES_STREAM),
                "this GPU has no decoder for this file's ProRes video (ffmpeg exited 218)",
                "codec",
            ),
            (
                218,
                "vaapi",
                _frames_refused(PRORES_STREAM),
                "this GPU has no decoder for this file's ProRes video (ffmpeg exited 218)",
                "codec",
            ),
            (
                218,
                "cuda",
                _frames_refused(H264_STREAM),
                "the GPU's decoder hit a hardware or driver error (ffmpeg exited 218)",
                "hwaccel",
            ),
            (
                218,
                "vaapi",
                _frames_refused(H264_STREAM),
                "the GPU's decoder hit a hardware or driver error (ffmpeg exited 218)",
                "hwaccel",
            ),
            (
                218,
                "cuda",
                "[h264 @ 0x1] Failed to create decode context: 2 (resource allocation failed).\n"
                "[h264 @ 0x1] Failed setup for format cuda: hwaccel initialisation returned error.\n"
                "[vf#0:0 @ 0x2] Error reinitializing filters!\nConversion failed!\n",
                "the GPU's decoder hit a hardware or driver error (ffmpeg exited 218)",
                "hwaccel",
            ),
            (
                251,
                "vaapi",
                "[matroska,webm @ 0x1] Read error at pos. 5234901 (0x4fe0d5)\n"
                "[in#0/matroska,webm @ 0x2] Error during demuxing: Input/output error\nConversion failed!\n",
                "ffmpeg couldn't read the file (an I/O error, ffmpeg exited 251); if this keeps happening, check the "
                "disk or network share it is on",
                "io_error",
            ),
            (
                3,
                "cuda",
                "[Parsed_scale_0 @ 0x1] Error while filtering: Cannot allocate memory\nConversion failed!\n",
                "ffmpeg exited 3 decoding Movie.mkv on the GPU: Error while filtering: Cannot allocate memory",
                None,
            ),
        ],
        ids=[
            "codec-av1",
            "codec-unnamed",
            "hwaccel",
            "codec-h264-profile-the-gpu-lacks",
            "codec-h264-profile-vaapi-has-no-decoder-for",
            "hwaccel-gpu-decoded-frames-the-filters-refuse",
            "codec-prores-nvdec-has-no-decoder-for",
            "codec-prores-vaapi-has-no-decoder-for",
            "hwaccel-h264-frames-refused-on-nvdec",
            "hwaccel-h264-frames-refused-on-vaapi",
            "hwaccel-init-failed-without-that-verdict",
            "io-error",
            "anything-else",
        ],
    )
    def test_a_gpu_failure_names_the_cause_previews_gives_it(self, exit_code, hwaccel, stderr, message, kind):
        # The worker's CPU rerun shows this as its reason: the last 300 characters of stderr said "inating thread with
        # return code -22 ... Conversion failed!" for a GPU that can't decode AV1.
        with pytest.raises(GpuDecodeError) as excinfo:
            frames.run_decode(
                # The GPU in the command (``decode_command``) decides which codecs it decodes; python ignores it.
                [*fake_ffmpeg([], [], exit_code=exit_code, stderr_tail=stderr), "-hwaccel", hwaccel],
                hw_active=True,
                pts_offset_s=0.0,
                detect_boxes=lambda p: [()] * len(p),
                name="Movie.mkv",
            )
        assert str(excinfo.value) == message
        # A node reports only a hardware accelerator error or a signal as its GPU failing (nodes.server.ops).
        assert excinfo.value.fallback_kind == kind

    # An Intel UHD 770 on H.264 High 10. At -loglevel info FFmpeg names no verdict, only the generic set-up line.
    H264_HIGH_10_ON_INTEL = (
        "  Stream #0:0(jpn): Video: h264 (High 10), yuv420p10le(progressive), 1920x1080, SAR 1:1 DAR 16:9, 23.98 fps, "
        "23.98 tbr, 1k tbn (default) (forced)\n"
        "Stream mapping:\n"
        "  Stream #0:0 -> #0:0 (h264 (native) -> wrapped_avframe (native))\n"
        "[h264 @ 0x62c2a35da900] Failed setup for format vaapi: hwaccel initialisation returned error.\n"
        "Impossible to convert between the formats supported by the filter 'graph -1 input from stream 0:0' and the "
        "filter 'auto_scale_0'\n"
        "Link 'graph -1 input from stream 0:0.default' -> 'auto_scale_0.default':\n"
        "  Pixel formats:\n"
        "    src: yuv420p10le\n"
        "    dst: yuv420p10le\n"
        "Link 'auto_scale_0.default' -> 'trim_in_0:0.default':\n"
        "  Pixel formats:\n"
        "    src: yuv420p yuyv422 rgb24\n"
        "    dst: vaapi\n"
        "[vf#0:0 @ 0x62c2a35db000] Error reinitializing filters!\n"
        "[vf#0:0 @ 0x62c2a35db000] Task finished with error code: -38 (Function not implemented)\n"
        "[vf#0:0 @ 0x62c2a35db000] Terminating thread with return code -38 (Function not implemented)\n"
        "[vost#0:0/wrapped_avframe @ 0x62c2a35dc000] Could not open encoder before EOF\n"
        "[out#0/null @ 0x62c2a35dd000] Nothing was written into output file, because at least one of its streams "
        "received no packets.\n"
        "Conversion failed!\n"
    )

    @pytest.mark.parametrize(
        ("stderr", "message", "kind"),
        [
            (H264_HIGH_10_ON_INTEL, "this GPU has no decoder for this file's H.264 video (ffmpeg exited 218)", "codec"),
            (
                "[AVHWFramesContext @ 0x1] Failed to create surface: 2 (resource allocation failed).\n"
                + H264_HIGH_10_ON_INTEL,
                "the GPU's decoder hit a hardware or driver error (ffmpeg exited 218)",
                "hwaccel",
            ),
        ],
        ids=["the-gpu-lacks-the-profile", "a-driver-error-beside-it"],
    )
    def test_high10_on_intel_is_worded_as_no_decoder(self, stderr, message, kind):
        with pytest.raises(GpuDecodeError) as excinfo:
            frames.run_decode(
                [*fake_ffmpeg([], [], exit_code=218, stderr_tail=stderr), "-hwaccel", "vaapi"],
                hw_active=True,
                pts_offset_s=0.0,
                detect_boxes=lambda p: [()] * len(p),
                name="Movie.mkv",
            )
        assert str(excinfo.value) == message
        assert excinfo.value.fallback_kind == kind

    def test_a_gpu_decode_killed_by_a_signal_says_so(self):
        # An OOM kill, say: the CPU rerun is previews' answer to it too.
        command = [sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"]
        with pytest.raises(GpuDecodeError) as excinfo:
            frames.run_decode(command, hw_active=True, pts_offset_s=0.0, detect_boxes=lambda p: [()] * len(p))
        assert str(excinfo.value) == "ffmpeg was stopped by a signal (exit -9)"
        assert excinfo.value.stderr_tail == () and excinfo.value.fallback_kind == "signal"

    def test_a_long_line_of_ffmpegs_is_cut_and_only_the_last_few_are_kept(self):
        stderr = "".join(f"[hevc @ 0x1] error {n} " + "x" * 400 + "\n" for n in range(9))
        with pytest.raises(GpuDecodeError) as excinfo:
            frames.run_decode(
                fake_ffmpeg([], [], exit_code=251, stderr_tail=stderr),
                hw_active=True,
                pts_offset_s=0.0,
                detect_boxes=lambda p: [()] * len(p),
            )
        tail = excinfo.value.stderr_tail
        assert [line[:21] for line in tail] == [f"[hevc @ 0x1] error {n} " for n in range(5, 9)]
        assert all(len(line) <= frames.STDERR_LINE_CHARS for line in tail)

    def test_ffmpegs_lines_are_found_on_the_error_a_gpu_failure_was_raised_from(self):
        failure = GpuDecodeError("ffmpeg exited 251", stderr_tail=("[hevc @ 0x1] Failed to sync surface",))
        try:
            raise RuntimeError("the worker's CPU rerun") from failure
        except RuntimeError as wrapped:
            assert frames.gpu_failure_lines(wrapped) == ("[hevc @ 0x1] Failed to sync surface",)
        assert frames.gpu_failure_lines(failure) == ("[hevc @ 0x1] Failed to sync surface",)
        assert frames.gpu_failure_lines(RuntimeError("no ffmpeg ran")) == ()
        assert frames.gpu_failure_lines(frames.GpuReadNothingError()) == ()
        looped = RuntimeError("raised from itself")
        looped.__cause__ = looped
        assert frames.gpu_failure_lines(looped) == ()

    LONG_REASON = "Invalid data found when processing input" + " while reading the header of the file" * 8
    # showinfo's per-frame lines, the second of which reads as an error to a summary ("unknown").
    SHOWINFO = (
        "[Parsed_showinfo_2 @ 0x1] n:   0 pts:      0 pts_time:0       duration:1\n"
        "[Parsed_showinfo_2 @ 0x1]   color_range:tv color_space:unknown color_primaries:unknown color_trc:unknown\n"
    ) * 10

    @pytest.mark.parametrize(
        ("stderr", "error"),
        [
            (f"{SHOWINFO}[in#0 @ 0x55d2] Error opening input: {LONG_REASON}\n", f"Error opening input: {LONG_REASON}"),
            (
                f"{SHOWINFO}[vist#0:0/h264 @ 0x1] [dec:h264 @ 0x2] Decoding error: Invalid data found when processing "
                "input\nConversion failed!\n",
                "Decoding error: Invalid data found when processing input",
            ),
            (
                "Error opening input files: Invalid data found when processing input\n"
                "[out#0/rawvideo @ 0x1] video:0KiB audio:0KiB subtitle:0KiB other streams:0KiB global headers:0KiB "
                "muxing overhead: unknown\nConversion failed!\n",
                "Error opening input files: Invalid data found when processing input",
            ),
        ],
        ids=["longer-than-300-characters", "no-line-starts-with-error", "stats-line-after-the-error"],
    )
    def test_a_cpu_failure_quotes_ffmpegs_whole_line(self, stderr, error):
        # Never cut mid-word: the error line ffmpeg ends on is quoted whole, however long, without its "[x @ 0x…]", and
        # neither showinfo's lines nor the "Conversion failed!" every failed run ends on stand in for it.
        with pytest.raises(FrameDecodeError) as excinfo:
            frames.run_decode(
                fake_ffmpeg([], [], exit_code=1, stderr_tail=stderr),
                hw_active=False,
                pts_offset_s=0.0,
                detect_boxes=lambda p: [()] * len(p),
                name="Movie.mkv",
            )
        assert str(excinfo.value) == f"ffmpeg exited 1 decoding Movie.mkv on the CPU: {error}"

    def test_no_frames_on_the_gpu_says_so_without_blaming_the_gpu(self):
        # A GPU failure to anything that meets it, but its own kind: the credit text detector reads the file on the CPU
        # to tell a GPU that missed the frames from a file that has none there.
        with pytest.raises(GpuReadNothingError) as excinfo:
            frames.run_decode(
                fake_ffmpeg([], []), hw_active=True, pts_offset_s=0.0, detect_boxes=lambda p: [()] * len(p)
            )
        assert isinstance(excinfo.value, GpuDecodeError)
        assert str(excinfo.value) == "the GPU read no frames in that part of the file"

    def test_no_frames_on_the_cpu_is_an_empty_answer(self):
        assert (
            frames.run_decode(
                fake_ffmpeg([], []), hw_active=False, pts_offset_s=0.0, detect_boxes=lambda p: [()] * len(p)
            )
            == []
        )

    def test_cancel_between_chunks_kills_ffmpegs_whole_group(self, tmp_path):
        # The grandchild shares ffmpeg's group (a filter helper, a Dolby Vision tool): the group kill must reach it, or
        # a cancelled job leaves processes on the box.
        cancelled = threading.Event()
        calls: list[np.ndarray] = []
        pid_file = tmp_path / "ffmpeg.pid"
        child_pid_file = tmp_path / "child.pid"

        def count(planes):
            calls.append(planes)
            cancelled.set()
            return [()] * len(planes)

        started = time.monotonic()
        try:
            with pytest.raises(DecodeCancelledError):
                frames.run_decode(
                    fake_ffmpeg(
                        [10] * 50,
                        ["1"] * 50,
                        sleep_s=0.2,
                        pid_file=str(pid_file),
                        child_pid_file=str(child_pid_file),
                    ),
                    hw_active=False,
                    pts_offset_s=0.0,
                    detect_boxes=count,
                    cancel_check=cancelled.is_set,
                    chunk_frames=2,
                )
            assert len(calls) == 1 and time.monotonic() - started < 5
            _assert_gone(pid_file)
            _assert_gone(child_pid_file, within_s=5)
        finally:
            if child_pid_file.exists() and not _gone(int(child_pid_file.read_text())):
                os.kill(int(child_pid_file.read_text()), signal.SIGKILL)

    @pytest.mark.parametrize("hw", [True, False], ids=["gpu", "cpu"])
    @pytest.mark.parametrize("frames_left", [50, 3], ids=["mid-decode", "last-chunk"])
    def test_a_cancel_during_a_slow_text_detection_call_kills_ffmpeg_at_once(self, tmp_path, hw, frames_left):
        # a fresh app's first text detection request waits 10-14 s for its helper to start and
        # self-test. A cancel landing then must stop ffmpeg within a poll, not after the request, and the decode ends
        # as cancelled (never as a GPU failure, which would read the file again on the CPU). "last-chunk": ffmpeg has
        # written its last frames, so the decode is in its final, partial text detection call when the cancel lands.
        cancelled, in_detection, let_go = threading.Event(), threading.Event(), threading.Event()
        pid_file = tmp_path / "ffmpeg.pid"
        calls: list[int] = []

        def helper_starting(planes):
            calls.append(len(planes))
            in_detection.set()
            let_go.wait(20)
            return [()] * len(planes)

        outcome: dict = {}

        def decode():
            try:
                frames.run_decode(
                    fake_ffmpeg(
                        [10] * frames_left,
                        ["1"] * frames_left,
                        sleep_s=0.05,
                        pid_file=str(pid_file),
                        linger_s=30,
                        close_stdout=frames_left < 4,  # the last frames are out: ffmpeg lingers as it exits
                    ),
                    hw_active=hw,
                    pts_offset_s=0.0,
                    detect_boxes=helper_starting,
                    cancel_check=cancelled.is_set,
                    chunk_frames=4,
                )
            except BaseException as exc:  # the test reads what ended the decode
                outcome["error"] = exc

        worker = threading.Thread(target=decode, daemon=True)
        worker.start()
        try:
            assert in_detection.wait(10)
            cancelled.set()
            _assert_gone(pid_file, within_s=2)  # while text detection is still busy
            assert worker.is_alive() and calls == [calls[0]]
        finally:
            let_go.set()
            worker.join(10)
        assert isinstance(outcome.get("error"), DecodeCancelledError), outcome
        assert len(calls) == 1  # nothing more is sent to text detection after the cancel

    def test_a_decode_that_ends_without_a_cancel_starts_no_kill(self):
        # The watcher only acts on a cancel: a decode that finishes on its own keeps its rows and exit code.
        before = set(threading.enumerate())
        rows = frames.run_decode(
            fake_ffmpeg([10, 250], ["1", "2"]), hw_active=True, pts_offset_s=0.0, detect_boxes=_detector([]),
            cancel_check=lambda: False, chunk_frames=4,
        )  # fmt: skip
        assert [row[:2] for row in rows] == [(1.0, 0), (2.0, 3)]
        assert not [t for t in set(threading.enumerate()) - before if t.name == "credits-cancel" and t.is_alive()]

    def test_cancel_while_ffmpeg_is_still_exiting(self, tmp_path):
        # ffmpeg can close its output and linger (flushing, a driver teardown). A cancel there must not wait for the
        # deadline: the job would hold the worker for the whole timeout and the file would be recorded as timed out.
        pid_file, closed = tmp_path / "ffmpeg.pid", tmp_path / "output-closed"
        started = time.monotonic()
        with pytest.raises(DecodeCancelledError):
            frames.run_decode(
                fake_ffmpeg(
                    [10], ["1"], pid_file=str(pid_file), close_stdout=True, closed_file=str(closed), linger_s=30
                ),
                hw_active=False,
                pts_offset_s=0.0,
                detect_boxes=lambda p: [()] * len(p),
                cancel_check=closed.exists,
                timeout_s=30.0,
            )
        assert time.monotonic() - started < 10
        _assert_gone(pid_file)

    @pytest.mark.parametrize("hw", [True, False])
    def test_a_decode_past_the_timeout_is_killed_and_is_never_a_gpu_failure(self, hw, tmp_path):
        # A stalled read times out the same on either worker; a GpuDecodeError would add a CPU rerun of the stall.
        pid_file = tmp_path / "ffmpeg.pid"
        started = time.monotonic()
        with pytest.raises(FrameDecodeError, match="timed out") as excinfo:
            frames.run_decode(
                fake_ffmpeg([10] * 50, ["1"] * 50, sleep_s=1.0, pid_file=str(pid_file)),
                hw_active=hw,
                pts_offset_s=0.0,
                detect_boxes=lambda p: [()] * len(p),
                pause_check=_ExpiredOnce(pid_file.exists),
            )
        assert type(excinfo.value) is DecodeTimeoutError
        assert time.monotonic() - started < 6
        _assert_gone(pid_file)

    def test_ffmpeg_that_closes_its_output_but_never_exits_times_out(self, tmp_path):
        closed = tmp_path / "output-closed"
        script = f"import os, time; os.close(1); open({str(closed)!r}, 'w').close(); time.sleep(30)"
        started = time.monotonic()
        with pytest.raises(DecodeTimeoutError, match="timed out"):
            frames.run_decode(
                [sys.executable, "-c", script],
                hw_active=False,
                pts_offset_s=0.0,
                detect_boxes=lambda p: [()] * len(p),
                pause_check=_ExpiredOnce(closed.exists),
            )
        assert time.monotonic() - started < 9

    def test_a_process_holding_the_pipe_after_the_kill_never_blocks_the_worker(
        self, tmp_path, monkeypatch, loguru_caplog
    ):
        monkeypatch.setattr(frames, "_READER_JOIN_S", 0.3)
        # A grandchild in its own session keeps stdout open after ffmpeg's group is killed (like a read stuck on a
        # stalled mount): the decode still returns within its limit plus the bounded waits, and the pipe is left to a
        # reaper.
        pid_file = tmp_path / "holder.pid"
        script = textwrap.dedent(f"""
            import subprocess, sys, time
            holder = subprocess.Popen(["sleep", "30"], start_new_session=True)
            open({str(pid_file)!r}, "w").write(str(holder.pid))
            time.sleep(30)
        """)
        before = _reapers()
        started = time.monotonic()
        try:
            with pytest.raises(DecodeTimeoutError):
                frames.run_decode(
                    [sys.executable, "-c", script],
                    hw_active=False,
                    pts_offset_s=0.0,
                    detect_boxes=lambda p: [()] * len(p),
                    pause_check=_ExpiredOnce(lambda: pid_file.exists() and pid_file.read_text() != ""),
                )
            assert time.monotonic() - started < 10
            assert any("still holds its output" in message for message in warnings_in(loguru_caplog))
            handed_over = [t for t in _reapers() if t not in before]
            assert len(handed_over) == 1 and handed_over[0].is_alive()
        finally:
            if pid_file.exists():
                os.kill(int(pid_file.read_text()), signal.SIGKILL)
        handed_over[0].join(timeout=10)
        assert not handed_over[0].is_alive()  # the reaper lets go once the holder does

    def test_a_child_that_ignores_a_polite_signal_is_still_killed(self, tmp_path):
        # ffmpeg can be mid-syscall or trapping signals; the kill has to be SIGKILL, or a stalled decode keeps its
        # worker's device and file handles after the timeout.
        # It closes its output first, so nothing but the signal can end it (a broken pipe would kill it anyway).
        pid_file, closed = tmp_path / "ffmpeg.pid", tmp_path / "output-closed"
        try:
            with pytest.raises(DecodeTimeoutError):
                frames.run_decode(
                    fake_ffmpeg(
                        [10],
                        ["1"],
                        pid_file=str(pid_file),
                        ignore_sigterm=True,
                        close_stdout=True,
                        closed_file=str(closed),
                        linger_s=30,
                    ),
                    hw_active=False,
                    pts_offset_s=0.0,
                    detect_boxes=lambda p: [()] * len(p),
                    pause_check=_ExpiredOnce(closed.exists),
                )
            _assert_gone(pid_file, within_s=5)
        finally:
            if pid_file.exists() and not _gone(int(pid_file.read_text())):
                os.kill(int(pid_file.read_text()), signal.SIGKILL)

    def test_the_reader_thread_stops_when_the_decode_gives_up(self):
        # Cancelled with the queue full, the reader is waiting for room nobody will make. Without the stop flag it
        # waits for ever: a thread and a pipe leak on every cancelled or timed-out decode.
        before = _readers()
        cancelled = threading.Event()

        def count(planes):
            time.sleep(0.5)  # long enough for the reader to fill the queue and block
            cancelled.set()
            return [()] * len(planes)

        with pytest.raises(DecodeCancelledError):
            frames.run_decode(
                fake_ffmpeg([10] * 50, ["1"] * 50),
                hw_active=False,
                pts_offset_s=0.0,
                detect_boxes=count,
                cancel_check=cancelled.is_set,
                chunk_frames=1,
            )
        wait_for(lambda: _readers() == before, timeout=10)

    def test_the_queue_bounds_how_far_the_decoder_runs_ahead(self, tmp_path):
        # Two chunks in flight, whatever the decoder's speed: unbounded, a GPU decode would buffer a whole 4K tail
        # (671 frames, 39 MB) per worker while text detection catches up.
        progress = tmp_path / "written"
        ahead: list[int] = []

        def count(planes):
            if not ahead:
                ahead.append(_settled_progress(progress))
            return [()] * len(planes)

        rows = frames.run_decode(
            fake_ffmpeg([10] * 100, [str(i) for i in range(100)], progress_file=str(progress)),
            hw_active=False,
            pts_offset_s=0.0,
            detect_boxes=count,
            chunk_frames=1,
            timeout_s=30,
        )
        assert len(rows) == 100
        assert ahead[0] <= 8  # 2 queued, the rest still in the pipe buffer; unbounded this reads 100

    @pytest.mark.parametrize("executable", [None, False], ids=["missing", "not-executable"])
    @pytest.mark.parametrize("wrapped", [False, True], ids=["started-directly", "behind-setpriv"])
    @pytest.mark.parametrize("hw", [True, False], ids=["gpu", "cpu"])
    def test_an_ffmpeg_that_cannot_be_started_is_a_decode_error(self, hw, wrapped, executable, tmp_path, monkeypatch):
        # The caller only catches FrameDecodeError; a bare OSError would fail the whole item. A GPU worker must not
        # rerun on the CPU either, since it would run the same missing binary. In Docker and on a node FFmpeg starts
        # behind setpriv, which starts fine and reports the failure itself, so both ways are pinned here whatever the
        # host is.
        if wrapped and utils.dies_with_parent(["true"]) == ["true"]:
            pytest.skip("no setpriv with --pdeathsig on this host")
        behind = utils.dies_with_parent if wrapped else list
        monkeypatch.setattr(frames, "dies_with_caller", lambda args: (behind(args), None))
        ffmpeg = tmp_path / "ffmpeg"
        if executable is False:
            ffmpeg.write_text("#!/bin/sh\n")
            ffmpeg.chmod(0o644)
        with pytest.raises(FrameDecodeError, match="could not run") as excinfo:
            frames.run_decode(
                [str(ffmpeg), "-i", "x"],
                hw_active=hw,
                pts_offset_s=0.0,
                detect_boxes=lambda p: [()] * len(p),
                name="Movie.mkv",
            )
        assert type(excinfo.value) is FrameDecodeError
        assert str(ffmpeg) in str(excinfo.value) and "Movie.mkv" in str(excinfo.value)

    def test_rows_are_seconds_from_the_start_of_the_file(self):
        # A recorded .ts reports pts from its PCR base; the roll rule and the published marker need file seconds.
        rows = frames.run_decode(
            fake_ffmpeg([10, 250], ["30020.5", "30021.5"]),
            hw_active=False,
            detect_boxes=lambda p: [()] * len(p),
            pts_offset_s=30000.0,
        )
        assert [r[0] for r in rows] == [20.5, 21.5]

    def test_the_timestamp_offset_has_to_be_given(self):
        # No default: a caller that forgets it would silently publish a recording's raw container timestamps.
        with pytest.raises(TypeError, match="pts_offset_s"):
            frames.run_decode(fake_ffmpeg([10], ["1"]), hw_active=False, detect_boxes=lambda p: [()] * len(p))

    def test_slow_text_detection_never_loses_the_end_of_the_stream(self, monkeypatch):
        monkeypatch.setattr(frames, "_POLL_S", 0.01)  # a 0.15 s chunk is still fifteen put timeouts, as 1.5 s was ten

        def slow(planes):
            time.sleep(0.15)
            return [()] * len(planes)

        started = time.monotonic()
        rows = frames.run_decode(
            fake_ffmpeg([10, 10, 10], ["1", "2", "3"]),
            hw_active=False,
            pts_offset_s=0.0,
            detect_boxes=slow,
            chunk_frames=1,
            timeout_s=12,
        )
        assert [r[0] for r in rows] == [1.0, 2.0, 3.0]
        assert time.monotonic() - started < 8

    def test_whole_chunks_with_a_slow_detector_finish(self, monkeypatch):
        # Reproduced before the fix: a tail with a multiple of 64 frames filled the queue while the last chunk was being
        # counted, dropped the end marker and was reported as a timeout.
        monkeypatch.setattr(frames, "_POLL_S", 0.01)  # a 0.12 s chunk is twelve put timeouts, as 1.2 s was at 0.1 s
        count = 192  # the smallest whole number of chunks that fills the 128-frame queue behind the chunk being read

        def slow(planes):
            time.sleep(0.12)
            return [()] * len(planes)

        started = time.monotonic()
        rows = frames.run_decode(
            fake_ffmpeg([10] * count, [str(i) for i in range(count)]),
            hw_active=True,
            pts_offset_s=0.0,
            detect_boxes=slow,
            timeout_s=20,
        )
        assert len(rows) == count
        assert time.monotonic() - started < 0.12 * count / 64 + 6

    def test_a_failing_text_detection_kills_ffmpeg_and_propagates(self, tmp_path):
        pid_file = tmp_path / "ffmpeg.pid"

        def count(planes):
            raise RuntimeError("helper gone")

        started = time.monotonic()
        with pytest.raises(RuntimeError, match="helper gone"):
            frames.run_decode(
                fake_ffmpeg([10] * 50, ["1"] * 50, sleep_s=0.2, pid_file=str(pid_file)),
                hw_active=False,
                pts_offset_s=0.0,
                detect_boxes=count,
                chunk_frames=1,
            )
        assert time.monotonic() - started < 5
        _assert_gone(pid_file)

    @pytest.mark.parametrize(
        "answer",
        [
            [3],  # a count, as text detection answered before positions
            [[[10, 20, 30]]],  # three numbers in a box
            [[[10, 20, 30, "x"]]],  # a corner that isn't a number
        ],
    )
    def test_boxes_that_are_not_four_numbers_each_are_a_decode_error(self, answer, tmp_path):
        # detect_credits_text only handles this module's own errors, so a detector answering something else has to
        # come back as one of them rather than a bare TypeError nothing catches.
        pid_file = tmp_path / "ffmpeg.pid"
        with pytest.raises(FrameDecodeError, match="aren't four numbers each") as excinfo:
            frames.run_decode(
                fake_ffmpeg([10] * 50, ["1"] * 50, sleep_s=0.2, pid_file=str(pid_file)),
                hw_active=True,
                pts_offset_s=0.0,
                detect_boxes=lambda p: answer * len(p),
                chunk_frames=1,
            )
        assert type(excinfo.value) is FrameDecodeError
        _assert_gone(pid_file)

    def test_a_frames_boxes_per_frame_are_required(self, tmp_path):
        # A helper answering for the wrong number of frames would shift every later row's boxes onto another frame's
        # pts.
        pid_file = tmp_path / "ffmpeg.pid"
        with pytest.raises(FrameDecodeError, match="answered 1 frames' boxes for 2 frames") as excinfo:
            frames.run_decode(
                fake_ffmpeg([10] * 50, ["1"] * 50, sleep_s=0.2, pid_file=str(pid_file)),
                hw_active=True,
                pts_offset_s=0.0,
                detect_boxes=lambda p: [()],
                chunk_frames=2,
            )
        assert type(excinfo.value) is FrameDecodeError
        _assert_gone(pid_file)


# The hwaccel line FFmpeg prints for any decoder whose GPU setup failed; healthy H.264/HEVC runs print it and decode on.
GENERIC_HWACCEL_LINE = "[h264 @ 0x1] Failed setup for format {hwaccel}: hwaccel initialisation returned error.\n"


class TestAGpuThatCantDecodeTheFile:
    """Previews' rule (``ffmpeg_runner``): a GPU run is stopped at the decoder's first verdict that it can't decode the
    file, before any frame; never a CPU run, never on the generic hwaccel line, never once a frame has arrived."""

    def test_a_gpu_run_is_stopped_at_the_verdict_and_is_a_gpu_failure(self, tmp_path):
        # Seen in production: the end-picture check's GPU decode of an AV1 episode failed on every packet to its 120 s
        # timeout on an NVIDIA GPU; the frames after the wait stand for a file walked on.
        pid_file = tmp_path / "ffmpeg.pid"
        started = time.monotonic()
        with pytest.raises(GpuDecodeError) as excinfo:
            frames.run_decode(
                fake_ffmpeg([10, 250], ["1", "2"], stderr_head=cant_decode_lines("cuda"), head_wait_s=30,
                             pid_file=str(pid_file)),
                hw_active=True,
                pts_offset_s=0.0,
                detect_boxes=lambda p: [()] * len(p),
                name="Movie.mkv",
            )  # fmt: skip
        assert time.monotonic() - started < 5
        assert type(excinfo.value) is GpuDecodeError  # the worker's CPU rerun, not "the GPU read no frames"
        assert str(excinfo.value) == "this GPU has no decoder for this file's AV1 video"
        assert any(VERDICT in line for line in excinfo.value.stderr_tail)
        _assert_gone(pid_file)

    def test_the_codec_named_is_the_videos_not_the_cover_arts(self):
        listing = (
            "  Stream #0:0: Video: mjpeg (Baseline), yuvj420p(pc), 600x900 (attached pic)\n"
            "  Stream #0:1: Video: av1 (libdav1d) (Main), yuv420p(tv), 1280x720\n"
        )
        with pytest.raises(GpuDecodeError) as excinfo:
            frames.run_decode(
                fake_ffmpeg([], [], stderr_head=listing + cant_decode_lines("cuda").split("\n", 1)[1], exit_code=69),
                hw_active=True,
                pts_offset_s=0.0,
                detect_boxes=lambda p: [()] * len(p),
                name="Movie.mkv",
            )
        assert "AV1 video" in str(excinfo.value)

    @pytest.mark.parametrize("linger_s", [0, 30], ids=["ffmpeg-ended-first", "stopped"])
    def test_the_failure_reads_the_same_whether_ffmpeg_ended_or_was_stopped(self, linger_s):
        # A short tail ends by itself (exit 69) before the first look at stderr; which comes first is timing. Seen in
        # production: 53 Intel reads fell back to the CPU with only the classified reason logged; ffmpeg's own lines
        # went to DEBUG. Its closing lines (the progress line, "Terminating thread", "Nothing was written",
        # "Conversion failed!") end every failed run and say nothing.
        with pytest.raises(GpuDecodeError) as excinfo:
            frames.run_decode(
                fake_ffmpeg([], [], exit_code=69, stderr_tail=TestRunDecode.AV1_ON_A_GPU_WITHOUT_AV1,
                             linger_s=linger_s),
                hw_active=True,
                pts_offset_s=0.0,
                detect_boxes=lambda p: [()] * len(p),
                name="Movie.mkv",
            )  # fmt: skip
        assert str(excinfo.value) == "this GPU has no decoder for this file's AV1 video"
        assert excinfo.value.stderr_tail == (
            "[av1 @ 0x5c0071e12a80] Hardware is lacking required capabilities",
            "[av1 @ 0x5c0071e12a80] Failed setup for format cuda: hwaccel initialisation returned error.",
            "[av1 @ 0x5c0071e12a80] Your platform doesn't support hardware accelerated AV1 decoding.",
            "[vist#0:0/av1 @ 0x5c0071e10e40] [dec:av1 @ 0x5c0071e12300] Decode error rate 1 exceeds maximum 0.666667",
        )

    @pytest.mark.parametrize("said", ["generic", "nothing"])
    def test_a_gpu_run_without_the_verdict_runs_on(self, monkeypatch, said):
        monkeypatch.setattr(frames, "_POLL_S", 0.02)  # 0.1 s without a frame is five looks at stderr
        # The generic line alone stops nothing.
        head = GENERIC_HWACCEL_LINE.format(hwaccel="cuda") if said == "generic" else ""
        rows = frames.run_decode(
            fake_ffmpeg([10, 250], ["1", "2"], stderr_head=head, head_wait_s=0.1),
            hw_active=True,
            pts_offset_s=0.0,
            detect_boxes=_detector([]),
        )
        assert [row[0] for row in rows] == [1.0, 2.0]

    def test_a_gpu_run_that_already_gave_frames_is_never_stopped(self, monkeypatch):
        monkeypatch.setattr(frames, "_POLL_S", 0.02)
        rows = frames.run_decode(
            fake_ffmpeg([10, 250], ["1", "2"], stderr_tail=cant_decode_lines("cuda"), linger_s=0.1),
            hw_active=True,
            pts_offset_s=0.0,
            detect_boxes=_detector([]),
        )
        assert [row[0] for row in rows] == [1.0, 2.0]

    # One row per thing said: a CPU run's command names no vendor (``decode_command`` with no GPU), on a CPU worker
    # and on a GPU worker's CPU rerun alike.
    @pytest.mark.parametrize(
        "head",
        [cant_decode_lines("cuda"), cant_decode_lines("vaapi"), GENERIC_HWACCEL_LINE.format(hwaccel="cuda"), ""],
        ids=["verdict-cuda", "verdict-vaapi", "generic", "nothing"],
    )
    def test_a_cpu_run_is_never_stopped(self, monkeypatch, head):
        monkeypatch.setattr(frames, "_POLL_S", 0.02)
        rows = frames.run_decode(
            fake_ffmpeg([10, 250], ["1", "2"], stderr_head=head, head_wait_s=0.1),
            hw_active=False,
            pts_offset_s=0.0,
            detect_boxes=_detector([]),
        )
        assert [row[0] for row in rows] == [1.0, 2.0]

    @pytest.mark.parametrize("before", [frames._STDERR_PEEK_BYTES - 30, frames._STDERR_PEEK_BYTES + 40_007])
    def test_the_verdict_is_found_wherever_it_falls_in_what_ffmpeg_wrote(self, before, tmp_path):
        # Across the edge of one read, and in a later read of the same look.
        pid_file = tmp_path / "ffmpeg.pid"
        head = "x" * (before - 1) + "\n" + cant_decode_lines("cuda")
        with pytest.raises(GpuDecodeError, match="has no decoder for this file's AV1 video"):
            frames.run_decode(
                fake_ffmpeg([], [], stderr_head=head, head_wait_s=30, pid_file=str(pid_file)),
                hw_active=True,
                pts_offset_s=0.0,
                detect_boxes=lambda p: [()] * len(p),
                timeout_s=5,
            )
        _assert_gone(pid_file)

    def test_a_verdict_still_being_written_is_found_on_the_next_look(self, tmp_path):
        said = VERDICT.encode()
        with open(tmp_path / "stderr", "w+b") as stderr_file:
            stderr_file.write(b"Stream mapping:\n" + said[:20])
            stderr_file.flush()
            found, seen = frames._said_cant_decode(stderr_file, 0)
            assert found is False
            stderr_file.write(said[20:] + b"\n")
            stderr_file.flush()
            assert frames._said_cant_decode(stderr_file, seen)[0] is True
            # ffmpeg writes through the same open file: a look must leave its position alone.
            assert stderr_file.tell() == len(b"Stream mapping:\n" + said + b"\n")

    # What FFmpeg said in production for a video track with no decoder at all (previews' failure log; the output is
    # this decode's pipe).
    NO_DECODER = (
        "[vist#0:0/none @ 0x64271d086700] Decoding requested, but no decoder found for: none\n"
        "Error opening output file -.\n"
        "Error opening output files: Invalid argument\n"
    )

    @pytest.mark.parametrize("hw", [True, False], ids=["gpu", "cpu"])
    def test_a_video_no_device_can_decode_is_the_files_failure_on_either_worker(self, hw):
        # Previews' rule: a CPU rerun would fail the same way, so a GPU worker's failure isn't a GpuDecodeError.
        with pytest.raises(FrameDecodeError) as excinfo:
            frames.run_decode(
                fake_ffmpeg([], [], exit_code=234, stderr_tail=self.NO_DECODER),
                hw_active=hw,
                pts_offset_s=0.0,
                detect_boxes=lambda p: [()] * len(p),
                name="Movie.mkv",
            )
        assert type(excinfo.value) is frames.NoDecoderError
        assert str(excinfo.value) == "This file's video can't be decoded by any device (unknown or protected codec)"

    # A 2160p HEVC episode whose video is corrupt near its end, read there on a Quadro P5000 (FFmpeg 8.1, -hwaccel cuda;
    # the CPU prints the same parser lines and also exits 69). Addresses as FFmpeg prints them.
    DAMAGED = (
        "  Stream #0:0[0x1](und): Video: hevc (Main 10) (hvc1 / 0x31637668), yuv420p10le(tv, bt2020nc/bt2020/smpte2084), "
        "3840x2160 [SAR 1:1 DAR 16:9], 7270 kb/s, 50 fps, 50 tbr, 16k tbn (default)\n"
        "[hevc @ 0x6424a9d34cc0] Invalid NAL unit size (-99903135 > 1713).\n"
        "[hevc @ 0x6424a9d34cc0] Error splitting the input into NAL units.\n"
        "[vist#0:0/hevc @ 0x6424a9d30a00] [dec:hevc @ 0x64107b464e00] Error submitting packet to decoder: Invalid data "
        "found when processing input\n"
        "[vist#0:0/hevc @ 0x6424a9d30a00] [dec:hevc @ 0x64107b464e00] Decode error rate 0.772 exceeds maximum 0.666667\n"
    )

    @pytest.mark.parametrize("hw", [True, False], ids=["gpu", "cpu"])
    def test_a_damaged_stretch_of_video_is_the_files_failure_on_either_worker(self, hw):
        # FFmpeg's parser splits the stream the same way on every device, so a CPU rerun would fail the same way, and
        # the GPU isn't blamed for a codec it decodes.
        with pytest.raises(FrameDecodeError) as excinfo:
            frames.run_decode(
                fake_ffmpeg([], [], exit_code=69, stderr_tail=self.DAMAGED),
                hw_active=hw,
                pts_offset_s=0.0,
                detect_boxes=lambda p: [()] * len(p),
                name="Episode.mp4",
            )
        assert type(excinfo.value) is frames.DamagedVideoError
        assert str(excinfo.value) == "The video is damaged in this part of the file, so no device can decode it"

    @pytest.mark.parametrize(
        "extra",
        [
            "[hevc @ 0x5d] cuvid decode error\n",
            "[hevc @ 0x5d] cuvidMapVideoFrame(...) failed -> CUDA_ERROR_LAUNCH_FAILED: unspecified launch failure\n",
            f"{VERDICT}\n",
        ],
        ids=["driver-error", "cuda-call-failed", "gpu-lacks-the-codec"],
    )
    def test_a_gpu_failure_beside_damaged_packets_keeps_the_cpu_rerun(self, extra):
        # The GPU's own failure, not the damaged packets, may be why the run stopped: the CPU still gets its try.
        with pytest.raises(GpuDecodeError):
            frames.run_decode(
                fake_ffmpeg([], [], exit_code=69, stderr_tail=self.DAMAGED + extra),
                hw_active=True,
                pts_offset_s=0.0,
                detect_boxes=lambda p: [()] * len(p),
                name="Episode.mp4",
            )

    # The keyframe pass on the same kind of file (ffmpeg 8.0.1, this module's own command, an encrypted video track):
    # nothing takes the bare ``-skip_frame``, so FFmpeg stops at input open, before "no decoder found". Indented as
    # FFmpeg prints it.
    KEYFRAME_NO_DECODER = (
        "[matroska,webm @ 0x5a4da9e2b000] mov FourCC not found encv.\n"
        "[matroska,webm @ 0x5a4da9e2b000] Unknown/unsupported AVCodecID V_QUICKTIME.\n"
        "[matroska,webm @ 0x5a4da9e2b000] Could not find codec parameters for stream 0 "
        "(Video: none (encv / 0x76636E65), none, 1920x1080): unknown codec\n"
        "Consider increasing the value for the 'analyzeduration' (0) and 'probesize' (5000000) options\n"
        "Input #0, matroska,webm, from 'Movie.mkv':\n"
        "  Duration: 00:42:03.18, start: 0.000000, bitrate: 10306 kb/s\n"
        "  Stream #0:0: Video: none (encv / 0x76636E65), none, 1920x1080, SAR 1:1 DAR 16:9, 23.98 tbr, 1k tbn (default)\n"
        "    Metadata:\n"
        "      BPS             : 10242270\n"
        "  Stream #0:1(eng): Audio: aac (HE-AAC), 48000 Hz, stereo, fltp (default)\n"
        "  Stream #0:2(eng): Subtitle: subrip (srt), start 4.796000\n"
        "[in#0/matroska,webm @ 0x5a4da9e2ad40] Codec AVOption skip_frame (Allow frame skipping) is not a decoding "
        "option.\n"
        "Error opening input file Movie.mkv.\n"
        "Error opening input files: Invalid argument\n"
    )
    # An audio-only file under the same command: the option is left over too, but there is no video to call undecodable.
    KEYFRAME_NO_VIDEO = (
        "Input #0, matroska,webm, from 'Movie.mkv':\n"
        "  Duration: 00:00:20.02, start: -0.023000, bitrate: 71 kb/s\n"
        "  Stream #0:0: Audio: aac (LC), 44100 Hz, mono, fltp, start -0.023000\n"
        "[in#0/matroska,webm @ 0x59eec82c4d40] Codec AVOption skip_frame (Allow frame skipping) is not a decoding "
        "option.\n"
        "Error opening input file Movie.mkv.\n"
        "Error opening input files: Invalid argument\n"
    )
    # A video that decodes next to audio FFmpeg has no codec for (its real input listing): the video's decoder takes
    # the option, so FFmpeg never prints the leftover-option line, and a failure of this run isn't "no decoder".
    UNKNOWN_AUDIO_ONLY = (
        "[matroska,webm @ 0x5e20a88a8000] Unknown/unsupported AVCodecID A_ZZZ.\n"
        "[matroska,webm @ 0x5e20a88a8000] Could not find codec parameters for stream 1 "
        "(Audio: none, 44100 Hz, 1 channels): unknown codec\n"
        "Input #0, matroska,webm, from 'Movie.mkv':\n"
        "  Stream #0:0: Video: h264 (High), yuv420p(tv, progressive), 640x360 [SAR 1:1 DAR 16:9], 24 fps, 24 tbr, 1k tbn\n"
        "  Stream #0:1: Audio: none, 44100 Hz, mono, start -0.023000\n"
        "[in#0/matroska,webm @ 0x5e20a88a8d40] Error during demuxing: Input/output error\n"
    )

    @pytest.mark.parametrize("hw", [True, False], ids=["gpu", "cpu"])
    def test_a_keyframe_pass_with_no_decoder_for_the_video_is_the_files_failure_on_either_worker(self, hw):
        with pytest.raises(FrameDecodeError) as excinfo:
            frames.run_decode(
                fake_ffmpeg([], [], exit_code=234, stderr_tail=self.KEYFRAME_NO_DECODER),
                hw_active=hw,
                pts_offset_s=0.0,
                detect_boxes=lambda p: [()] * len(p),
                name="Movie.mkv",
            )
        assert type(excinfo.value) is frames.NoDecoderError
        assert str(excinfo.value) == "This file's video can't be decoded by any device (unknown or protected codec)"

    @pytest.mark.parametrize("stderr", ["KEYFRAME_NO_VIDEO", "UNKNOWN_AUDIO_ONLY"])
    @pytest.mark.parametrize(("hw", "raised"), [(True, GpuDecodeError), (False, FrameDecodeError)], ids=["gpu", "cpu"])
    def test_a_failure_that_isnt_the_videos_decoder_keeps_the_cpu_rerun(self, stderr, hw, raised):
        with pytest.raises(FrameDecodeError) as excinfo:
            frames.run_decode(
                fake_ffmpeg([], [], exit_code=234, stderr_tail=getattr(self, stderr)),
                hw_active=hw,
                pts_offset_s=0.0,
                detect_boxes=lambda p: [()] * len(p),
                name="Movie.mkv",
            )
        assert type(excinfo.value) is raised
