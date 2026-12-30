"""A running decode: wrong GPU pictures, pausing, progress and no thread to be had."""

from __future__ import annotations

import os
import signal
import sys
import threading
import time
import xml.etree.ElementTree as ET
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

from media_preview_generator.markers.credits import frames
from media_preview_generator.markers.credits.frames import (
    DecodeCancelledError,
    GpuDecodeError,
)
from media_preview_generator.processing.media_details import MediaInfo
from media_preview_generator.subprocesses import bounded_process
from tests.helpers.waiting import wait_for
from tests.markers.credits.frames_helpers import MOVIE, _assert_gone, _detector, _reapers
from tests.markers.credits.helpers import fake_ffmpeg
from tests.markers.fakes import process_state as _state
from tests.markers.fakes import read_count as _progress
from tests.markers.fakes import warnings_in

# What ffmpeg lists greyscale H.264 as (jellyfin-ffmpeg 8.1.3): 4:2:0, so only MediaInfo tells it is greyscale.
GREY_H264_LISTING = (
    "  Stream #0:0: Video: h264 (High), yuvj420p(pc, progressive), 640x360 [SAR 1:1 DAR 16:9], 24 fps, 24 tbr, 1k tbn\n"
)


COVER_ART_LISTING = "  Stream #0:0: Video: mjpeg (Baseline), yuvj420p(pc), 600x900, 90k tbr, 90k tbn (attached pic)\n"


HEVC_LISTING = "  Stream #0:0: Video: hevc (Rext), gray(pc, progressive), 640x360, 24 fps, 24 tbr, 1k tbn\n"


def _mediainfo(monkeypatch, answer: tuple[str, str] | Exception) -> MagicMock:
    """MediaInfo reading the input's video track as ``(format, colour space)``, or failing with ``answer``."""
    fake = MagicMock()
    if isinstance(answer, Exception):
        fake.parse.side_effect = answer
    else:
        fake.parse.return_value = MagicMock(video_tracks=[MagicMock(format=answer[0], color_space=answer[1])])
    monkeypatch.setattr(MediaInfo, "parse", fake.parse)
    return fake


class TestAFirstFrameTheGpuDecodedWrong:
    """Frames a GPU decoded wrong although ffmpeg reports success are the GPU's codec failure, so the worker reruns the
    file on the CPU: NVDEC on a Pascal card (a Quadro P5000) returns VP9 Profile 2 at a quarter of its values (12-bit:
    a sixteenth), chroma 32 where it is 128, and decodes greyscale H.264 into coloured stripes. Previews hand both to
    the CPU too (``processing.generator``)."""

    @pytest.mark.parametrize("chroma", [64, 32, 8], ids=["most-a-quarter-leaves", "10-bit", "12-bit"])
    def test_frames_without_their_colors_stop_the_gpu_decode_at_the_first(self, chroma, tmp_path):
        pid_file = tmp_path / "ffmpeg.pid"
        calls: list[np.ndarray] = []
        started = time.monotonic()
        with pytest.raises(GpuDecodeError) as excinfo:
            frames.run_decode(
                fake_ffmpeg([30] * 40, [str(i) for i in range(40)], chroma=chroma, sleep_s=0.2, pid_file=str(pid_file)),
                hw_active=True,
                pts_offset_s=0.0,
                detect_boxes=_detector(calls),
                name="Movie.mkv",
            )
        assert time.monotonic() - started < 5, "the rest of the window would be read in vain"
        assert type(excinfo.value) is GpuDecodeError
        assert excinfo.value.fallback_kind == "codec"
        assert str(excinfo.value) == "the GPU decoded the video without its colors"
        assert calls == []
        _assert_gone(pid_file)

    def test_a_cpu_decode_reads_every_frame_whatever_its_colours(self):
        rows = frames.run_decode(
            fake_ffmpeg([10, 250], ["1", "2"], chroma=32),  # colours a GPU decode would be stopped for
            hw_active=False,
            pts_offset_s=0.0,
            detect_boxes=_detector([]),
        )
        assert [row[0] for row in rows] == [1.0, 2.0]

    @pytest.mark.parametrize("scale", [1, 2])
    def test_a_gpu_decode_with_its_colours_reads_every_frame(self, scale):
        calls: list[np.ndarray] = []
        rows = frames.run_decode(
            fake_ffmpeg([10, 250], ["1", "2"], chroma=65, width=320 * scale, height=180 * scale),
            hw_active=True,
            pts_offset_s=0.0,
            detect_boxes=_detector(calls),
            scale=scale,
        )
        assert [row[0] for row in rows] == [1.0, 2.0]
        assert [plane.shape for plane in np.concatenate(calls)] == [(180 * scale, 320 * scale)] * 2

    def test_a_gpu_decode_whose_first_frame_is_all_green_reads_every_frame(self):
        # Limited-range pure green is Cb 54 / Cr 34, under the chroma bar, but its brightness is real (a green plate).
        rows = frames.run_decode(
            fake_ffmpeg([145, 250], ["1", "2"], chroma=40),
            hw_active=True,
            pts_offset_s=0.0,
            detect_boxes=_detector([]),
        )
        assert [row[0] for row in rows] == [1.0, 2.0]

    def test_a_640x360_decode_that_lost_its_colours_is_caught(self):
        with pytest.raises(GpuDecodeError, match="without its colors"):
            frames.run_decode(
                fake_ffmpeg([10, 250], ["1", "2"], chroma=32, width=640, height=360),
                hw_active=True,
                pts_offset_s=0.0,
                detect_boxes=_detector([]),
                scale=2,
            )

    def test_greyscale_h264_on_nvdec_is_stopped_at_the_first_frame(self, monkeypatch, tmp_path):
        mediainfo = _mediainfo(monkeypatch, ("AVC", "Y"))
        read = MagicMock(wraps=frames.read_media_info)
        monkeypatch.setattr(frames, "read_media_info", read)
        pid_file = tmp_path / "ffmpeg.pid"
        with pytest.raises(GpuDecodeError) as excinfo:
            frames.run_decode(
                fake_ffmpeg([30] * 40, [str(i) for i in range(40)], stderr_head=GREY_H264_LISTING, sleep_s=0.2,
                            pid_file=str(pid_file)) + ["-hwaccel", "cuda", "-i", MOVIE],
                hw_active=True,
                pts_offset_s=0.0,
                detect_boxes=_detector([]),
                name="Movie.mkv",
            )  # fmt: skip
        assert excinfo.value.fallback_kind == "codec"
        assert str(excinfo.value) == "the GPU decodes grayscale H.264 into the wrong colors"
        mediainfo.parse.assert_called_once_with(MOVIE, parse_speed=0)
        # The ffprobe beside the ffmpeg that is decoding, for a file MediaInfo can't read.
        assert read.call_args.kwargs["ffmpeg_path"] == sys.executable
        _assert_gone(pid_file)

    def test_cover_art_listed_before_the_video_does_not_hide_greyscale_h264(self, monkeypatch):
        _mediainfo(monkeypatch, ("AVC", "Y"))
        listing = COVER_ART_LISTING + GREY_H264_LISTING.replace("#0:0", "#0:1")
        with pytest.raises(GpuDecodeError, match="grayscale H.264"):
            frames.run_decode(
                fake_ffmpeg([10, 250], ["1", "2"], stderr_head=listing) + ["-hwaccel", "cuda", "-i", MOVIE],
                hw_active=True,
                pts_offset_s=0.0,
                detect_boxes=_detector([]),
            )

    # MediaInfo is read only for an input ffmpeg lists as H.264 decoded by NVDEC.
    @pytest.mark.parametrize(
        ("hwaccel", "hw", "listing", "answer", "asked"),
        [
            pytest.param("vaapi", True, GREY_H264_LISTING, ("AVC", "Y"), False, id="vaapi-decodes-grey-right"),
            pytest.param("cuda", False, GREY_H264_LISTING, ("AVC", "Y"), False, id="the-cpu-rerun"),
            pytest.param("cuda", True, HEVC_LISTING, ("HEVC", "Y"), False, id="grey-hevc-nvdec-refuses-by-itself"),
            pytest.param("cuda", True, GREY_H264_LISTING, ("AVC", "YUV"), True, id="colour-h264"),
            pytest.param("cuda", True, GREY_H264_LISTING, OSError("unreadable"), True, id="mediainfo-cant-read-it"),
            # What pymediainfo raises for a tag MediaInfo writes into its XML as it is (U+FFFF in a title).
            pytest.param("cuda", True, GREY_H264_LISTING, ET.ParseError("not well-formed (invalid token): line 50, "
                         "column 8"), True, id="mediainfo-xml-unreadable"),
        ],
    )  # fmt: skip
    def test_everything_else_reads_every_frame(self, monkeypatch, hwaccel, hw, listing, answer, asked):
        mediainfo = _mediainfo(monkeypatch, answer)
        rows = frames.run_decode(
            fake_ffmpeg([10, 250], ["1", "2"], stderr_head=listing) + ["-hwaccel", hwaccel, "-i", MOVIE],
            hw_active=hw,
            pts_offset_s=0.0,
            detect_boxes=_detector([]),
        )
        assert [row[0] for row in rows] == [1.0, 2.0]
        assert mediainfo.parse.called is asked

    def test_an_nvdec_decode_of_a_file_whose_details_mediainfo_cant_read_reads_every_frame(
        self, video_mediainfo_cant_read, loguru_caplog
    ):
        rows = frames.run_decode(
            fake_ffmpeg([10, 250], ["1", "2"], stderr_head=GREY_H264_LISTING)
            + ["-hwaccel", "cuda", "-i", video_mediainfo_cant_read],
            hw_active=True,
            pts_offset_s=0.0,
            detect_boxes=_detector([]),
        )
        warnings = warnings_in(loguru_caplog)
        assert [row[0] for row in rows] == [1.0, 2.0]
        assert len(warnings) == 1 and video_mediainfo_cant_read in warnings[0], warnings


@pytest.fixture
def group_signals(monkeypatch):
    """The signals sent to a process group by the pause, still sent."""
    from media_preview_generator.subprocesses import freeze

    sent: list[tuple[int, int]] = []
    real = os.killpg

    def killpg(pgid, sig):
        if sig in (signal.SIGSTOP, signal.SIGCONT):
            sent.append((pgid, sig))
        real(pgid, sig)

    monkeypatch.setattr(freeze.os, "killpg", killpg)
    return sent


@pytest.fixture
def held_time(monkeypatch):
    """Moves the freeze's monotonic clock on by the seconds asked for, as a long pause would."""
    from media_preview_generator.subprocesses import freeze

    moved = [0.0]
    monkeypatch.setattr(
        freeze, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + moved[0], sleep=time.sleep)
    )

    def move(seconds: float) -> None:
        moved[0] += seconds

    return move


class TestRunDecodePause:
    """Pause all, quiet hours and a schedule's stop time freeze the running decode where it is, as previews' FFmpeg."""

    def _decode_in_background(self, command, **kwargs) -> tuple[threading.Thread, dict]:
        out: dict = {}

        def run():
            try:
                out["rows"] = frames.run_decode(command, hw_active=False, pts_offset_s=0.0, **kwargs)
            except BaseException as exc:
                out["error"] = exc

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread, out

    def test_a_pause_stops_ffmpegs_group_and_the_resume_goes_on_with_the_deadline_moved_out(
        self, tmp_path, group_signals, held_time
    ):
        pid_file, progress = tmp_path / "ffmpeg.pid", tmp_path / "progress"
        paused = threading.Event()
        chunks: list[int] = []

        def detect(planes):
            chunks.append(len(planes))
            if len(chunks) == 1:
                paused.set()  # everything is paused as the first chunk is read
            return [()] * len(planes)

        # 20 frames over about 0.4 s of work; the pause lasts longer than the whole time limit.
        thread, out = self._decode_in_background(
            fake_ffmpeg([10] * 20, ["1"] * 20, sleep_s=0.02, pid_file=str(pid_file), progress_file=str(progress)),
            detect_boxes=detect, pause_check=paused.is_set, chunk_frames=2, timeout_s=30.0,
        )  # fmt: skip
        try:
            wait_for(paused.is_set, timeout=5)
            pid = int(pid_file.read_text())
            wait_for(lambda: _state(pid) == "T", timeout=5)
            frozen_at = _progress(progress)
            held_time(100.0)  # far past the 30 s limit
            assert _state(pid) == "T" and _progress(progress) == frozen_at
            assert thread.is_alive()
        finally:
            paused.clear()
            thread.join(10)
        assert "error" not in out, out.get("error")
        assert len(out["rows"]) == 20  # every frame, nothing lost to the pause or to the time limit
        assert group_signals == [(pid, signal.SIGSTOP), (pid, signal.SIGCONT)]

    def test_a_cancel_while_paused_kills_the_frozen_group(self, tmp_path, group_signals):
        pid_file = tmp_path / "ffmpeg.pid"
        paused, cancelled = threading.Event(), threading.Event()

        def detect(planes):
            paused.set()
            return [()] * len(planes)

        thread, out = self._decode_in_background(
            fake_ffmpeg([10] * 50, ["1"] * 50, sleep_s=0.1, pid_file=str(pid_file)),
            detect_boxes=detect, pause_check=paused.is_set, cancel_check=cancelled.is_set, chunk_frames=2,
        )  # fmt: skip
        wait_for(paused.is_set, timeout=5)
        pid = int(pid_file.read_text())
        wait_for(lambda: _state(pid) == "T", timeout=5)
        started = time.monotonic()
        cancelled.set()
        thread.join(10)
        assert isinstance(out.get("error"), DecodeCancelledError)
        assert time.monotonic() - started < 3
        _assert_gone(pid_file, within_s=5)
        # Stopped by the pause, then killed as it stood: the cancel watcher kills the frozen group directly (SIGKILL
        # reaches a stopped process), so no SIGCONT has to come first.
        assert group_signals[0] == (pid, signal.SIGSTOP)

    def test_no_ffmpeg_starts_while_paused(self, tmp_path, held_time):
        pid_file = tmp_path / "ffmpeg.pid"
        paused = threading.Event()
        paused.set()
        looks: list[None] = []

        def is_paused() -> bool:
            looks.append(None)
            return paused.is_set()

        thread, out = self._decode_in_background(
            fake_ffmpeg([10, 250], ["1", "2"], pid_file=str(pid_file)),
            detect_boxes=lambda planes: [()] * len(planes), pause_check=is_paused, timeout_s=30.0,
        )  # fmt: skip
        wait_for(lambda: len(looks) >= 3, timeout=5)  # holding, not merely not there yet
        held_time(100.0)  # past the time limit: it starts counting once the decode starts
        assert not pid_file.exists() and thread.is_alive()
        paused.clear()
        thread.join(10)
        assert "error" not in out, out.get("error")
        assert [row[2] for row in out["rows"]] == [10.0, 250.0]

    def test_a_cancel_before_the_start_while_paused_starts_nothing(self, tmp_path):
        pid_file = tmp_path / "ffmpeg.pid"
        with pytest.raises(DecodeCancelledError):
            frames.run_decode(
                fake_ffmpeg([10], ["1"], pid_file=str(pid_file)), hw_active=False, pts_offset_s=0.0,
                detect_boxes=lambda planes: [()] * len(planes), pause_check=lambda: True, cancel_check=lambda: True,
            )  # fmt: skip
        assert not pid_file.exists()


class TestNoThreadToBeHad:
    """At a process limit ``Thread.start`` raises RuntimeError: ffmpeg must not be left behind."""

    def _refuse(self, monkeypatch, name: str) -> None:
        real_start = threading.Thread.start

        def start(thread):
            if thread.name == name:
                raise RuntimeError("can't start new thread")
            real_start(thread)

        monkeypatch.setattr(threading.Thread, "start", start)

    def test_no_reader_thread_kills_ffmpeg_and_is_not_the_files_failure(self, monkeypatch):
        self._refuse(monkeypatch, "credits-frames")
        started: list = []
        real_popen = frames.subprocess.Popen

        def popen(*args, **kwargs):
            started.append(real_popen(*args, **kwargs))
            return started[-1]

        monkeypatch.setattr(frames.subprocess, "Popen", popen)
        with pytest.raises(frames.ReadStalledError, match="couldn't start a thread to read Movie.mkv"):
            frames.run_decode(
                fake_ffmpeg([10], ["1"], linger_s=30),
                hw_active=False,
                pts_offset_s=0.0,
                detect_boxes=_detector([]),
                name="Movie.mkv",
            )
        assert started[0].returncode == -signal.SIGKILL and started[0].stdout.closed

    def test_no_temporary_file_is_not_the_files_failure(self, monkeypatch):
        def refuse(*args, **kwargs):
            raise OSError(24, "Too many open files")

        monkeypatch.setattr(frames.tempfile, "TemporaryFile", refuse)
        with pytest.raises(frames.ReadStalledError, match="temporary file to decode Movie.mkv.*Too many open files"):
            frames.run_decode(
                fake_ffmpeg([10], ["1"]),
                hw_active=False,
                pts_offset_s=0.0,
                detect_boxes=_detector([]),
                name="Movie.mkv",
            )

    def test_no_watcher_thread_still_decodes_and_says_so(self, monkeypatch, loguru_caplog):
        self._refuse(monkeypatch, "credits-cancel")
        rows = frames.run_decode(
            fake_ffmpeg([10, 250], ["1", "2"]),
            hw_active=False,
            pts_offset_s=0.0,
            detect_boxes=_detector([]),
            cancel_check=lambda: False,
        )
        assert [row[0] for row in rows] == [1.0, 2.0]
        assert "No cancel watcher for the decode of" in loguru_caplog.text

    def test_no_reaper_thread_does_not_fail_the_release(self, monkeypatch, loguru_caplog):
        self._refuse(monkeypatch, "credits-frames-reaper")
        proc = MagicMock(**{"poll.return_value": None})
        reader = MagicMock(**{"is_alive.return_value": True})
        frames._release(proc, reader, threading.Event(), "Movie.mkv")
        assert "Couldn't start a thread to collect ffmpeg for Movie.mkv" in loguru_caplog.text

    def test_a_decode_that_wont_let_go_is_counted_until_its_reaper_collects_it(self, loguru_caplog):
        proc = MagicMock(**{"poll.return_value": None})
        let_go = threading.Event()
        reader = MagicMock(**{"is_alive.return_value": True})
        reader.join.side_effect = lambda timeout=None: None if timeout is not None else let_go.wait(10)
        frames._release(proc, reader, threading.Event(), "Movie.mkv")
        reapers = _reapers()
        assert bounded_process.stuck_processes("credits-frames-reaper") == 1
        assert "ffmpeg for Movie.mkv still holds its output after being stopped" in loguru_caplog.text
        let_go.set()
        for reaper in reapers:
            reaper.join(timeout=10)
        assert bounded_process.stuck_processes("credits-frames-reaper") == 0
        proc.stdout.close.assert_called_once()
        proc.wait.assert_called_once()

    @pytest.mark.parametrize(("exit_code", "signalled"), [(None, True), (0, False)], ids=["running", "collected"])
    def test_a_collected_process_is_never_signalled(self, monkeypatch, exit_code, signalled):
        killed: list[int] = []
        monkeypatch.setattr(frames.os, "killpg", lambda pid, sig: killed.append(pid))
        frames._kill(MagicMock(pid=4321, **{"poll.return_value": exit_code}))
        assert killed == ([4321] if signalled else [])


class TestRunDecodeProgress:
    def test_stderr_timestamps_become_progress_against_the_window(self, monkeypatch):
        monkeypatch.setattr(frames, "_PROGRESS_EVERY_S", 0.0)  # every look reports, so the live reports are seen
        calls: list[tuple] = []
        pts = ["5101.0", "5105.0", "5111.0"]
        frames.run_decode(
            fake_ffmpeg([10, 20, 30], pts, sleep_s=0.3),
            hw_active=False,
            pts_offset_s=1.0,
            detect_boxes=_detector([]),
            chunk_frames=1,
            progress_callback=lambda *args: calls.append(args),
            window_start_s=5100.0,
            window_length_s=20.0,
        )
        assert calls[0][1] < 10.0  # reported while ffmpeg ran, not only at the end
        # The last look is unthrottled: the row ends at the last frame (5111 - 1 - 5100 = 10 s), however the polls fell.
        assert calls[-1][1] == 10.0
        percents = [args[0] for args in calls]
        assert percents == sorted(percents)
        # showinfo times are from the container's start: 5101 - 1 - 5100 = 0 s into the window, and so on.
        assert {round(args[1], 3) for args in calls} <= {0.0, 4.0, 10.0}
        assert all(args[2] == 20.0 for args in calls)

    def test_the_timestamps_are_looked_for_once_an_interval_and_once_at_the_end(self, monkeypatch):
        looks: list[int] = []
        now = [1000.0]

        def latest_pts(stderr_file, offset):
            looks.append(offset)
            return None, offset

        def detect(planes):
            if now[0] == 1000.0:
                now[0] += 1.5 * frames._PROGRESS_EVERY_S  # one interval passes, during the first chunk only
            return [()] * len(planes)

        monkeypatch.setattr(frames, "_latest_pts", latest_pts)
        monkeypatch.setattr(frames, "time", SimpleNamespace(monotonic=lambda: now[0]))
        frames.run_decode(
            fake_ffmpeg([10] * 6, [str(i) for i in range(6)], sleep_s=0.05),
            hw_active=False,
            pts_offset_s=0.0,
            detect_boxes=detect,
            chunk_frames=1,
            progress_callback=lambda *args: None,
            window_length_s=20.0,
        )
        assert len(looks) == 3  # the first pass, the one after the interval, and the unthrottled last one

    def test_a_timestamp_half_written_is_read_on_the_next_look(self, tmp_path):
        stderr = tmp_path / "stderr"
        line = b"[Parsed_showinfo_0 @ 0x1] n:   1 pts:  3000 pts_time:5101.5 duration:1\n"
        stderr.write_bytes(line[:-20])
        with stderr.open("rb") as file:
            latest, offset = frames._latest_pts(file, 0)
            assert (latest, offset) == (None, 0)
            stderr.write_bytes(line)
            assert frames._latest_pts(file, offset) == (b"5101.5", len(line))

    def test_no_window_length_reports_nothing(self):
        calls: list[tuple] = []
        frames.run_decode(
            fake_ffmpeg([10, 20], ["1.0", "2.0"], sleep_s=0.3),
            hw_active=False,
            pts_offset_s=0.0,
            detect_boxes=_detector([]),
            chunk_frames=1,
            progress_callback=lambda *args: calls.append(args),
        )
        assert calls == []
