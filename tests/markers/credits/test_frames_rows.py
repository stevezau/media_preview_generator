"""Turning decoded frames into rows of text boxes, and reading the text at a time."""

from __future__ import annotations

import numpy as np
import pytest

from media_preview_generator.ffprobe import (
    MediaProbe,
    ProbeError,
    ProbeStalledError,
    ProbeTimeoutError,
)
from media_preview_generator.markers.credits import frames
from media_preview_generator.markers.credits.frames import (
    DecodeCancelledError,
    DecodeTimeoutError,
    FrameDecodeError,
)
from tests.markers.credits.frames_helpers import FF, MOVIE


class TestDecodeRows:
    @pytest.mark.parametrize(
        ("gpu", "device", "hw"),
        [("NVIDIA", "cuda:0", True), (None, None, False)],
    )
    def test_runs_the_worker_command_with_the_callers_limits(self, monkeypatch, gpu, device, hw):
        seen: dict = {}

        def fake_run(command, **kwargs):
            seen["command"] = command
            seen.update(kwargs)
            return [(1.0, 0, 10.0, ())]

        monkeypatch.setattr(frames, "run_decode", fake_run)

        def count(planes):
            return [()] * len(planes)

        def cancel():
            return False

        def progress(*args):
            pass

        def paused():
            return False

        rows = frames.decode_rows(
            MOVIE,
            ffmpeg=FF,
            start_s=5680.5,
            length_s=21.0,
            keyframes_only=False,
            fps=1,
            gpu=gpu,
            gpu_device_path=device,
            detect_boxes=count,
            cancel_check=cancel,
            pause_check=paused,
            timeout_s=42.0,
            start_time_s=0.0,
            download_format="p010le",
            ffmpeg_threads=3,
            skip_non_ref=True,
            progress_callback=progress,
            with_colour=True,
        )
        expected_command, _ = frames.decode_command(
            FF, MOVIE, start_s=5680.5, length_s=21.0, keyframes_only=False, fps=1, gpu=gpu, gpu_device_path=device,
            download_format="p010le", ffmpeg_threads=3, skip_non_ref=True,
        )  # fmt: skip
        assert ("-threads" in seen["command"]) is hw  # the worker's threads reached the command it runs
        assert rows == [(1.0, 0, 10.0, ())]
        assert seen == {
            "command": expected_command,
            "hw_active": hw,
            "detect_boxes": count,
            "cancel_check": cancel,
            "pause_check": paused,
            "timeout_s": 42.0,
            "pts_offset_s": 0.0,
            "name": "Movie.mkv",
            "scale": 1,
            "chunk_frames": frames.CHUNK_FRAMES,
            "progress_callback": progress,
            "window_start_s": 5680.5,
            "window_length_s": 21.0,
            "with_colour": True,
        }

    @pytest.mark.parametrize(("gpu", "device"), [("NVIDIA", "cuda:0"), (None, None)], ids=["gpu", "cpu"])
    def test_the_scale_reaches_both_the_command_and_the_frame_reader(self, monkeypatch, gpu, device):
        # Half of it alone breaks the decode: a 640x360 command read as 320x180 frames, or the other way round.
        seen: dict = {}

        def fake_run(command, **kwargs):
            seen["command"] = command
            seen.update(kwargs)
            return []

        monkeypatch.setattr(frames, "run_decode", fake_run)
        frames.decode_rows(MOVIE, ffmpeg=FF, start_s=5100.0, length_s=None, keyframes_only=True, fps=None, gpu=gpu,
                           gpu_device_path=device, detect_boxes=lambda planes: [], start_time_s=0.0, scale=2,
                           download_format="nv12")  # fmt: skip
        expected_command, _ = frames.decode_command(FF, MOVIE, start_s=5100.0, length_s=None, keyframes_only=True,
                                                    fps=None, gpu=gpu, gpu_device_path=device, scale=2,
                                                    download_format="nv12")  # fmt: skip
        assert (seen["command"], seen["scale"]) == (expected_command, 2)
        # A quarter of the frames per text detection request: the same pixels, so the helper's per-request timeout
        # (sized for 64 frames at 320x180) holds at 640x360 too, and the queue holds the same bytes.
        assert seen["chunk_frames"] == frames.CHUNK_FRAMES // 4 == 16

    @pytest.mark.parametrize(
        ("length_s", "duration_s", "expected"),
        [
            (21.0, None, 21.0),
            (None, 5400.0, 5400.0 - 100.0),
            (None, None, None),
            (None, 100.0, None),
            (None, 50.0, None),
        ],
        ids=["explicit-length", "to-the-end", "unknown", "duration-equals-start", "duration-before-start"],
    )
    def test_the_window_length_reaches_the_decode(self, monkeypatch, length_s, duration_s, expected):
        seen: dict = {}
        monkeypatch.setattr(frames, "run_decode", lambda command, **kwargs: seen.update(kwargs) or [])
        frames.decode_rows(MOVIE, ffmpeg=FF, start_s=100.0, length_s=length_s, keyframes_only=True, fps=None, gpu=None,
                           gpu_device_path=None, detect_boxes=lambda p: [()] * len(p), start_time_s=0.0,
                           duration_s=duration_s)  # fmt: skip
        assert (seen["window_length_s"], seen["window_start_s"]) == (expected, 100.0)

    @pytest.mark.parametrize(
        ("start_time_ms", "expected"),
        [(30_000_000, 30000.0), (0, 0.0), (None, 0.0)],  # a recorded .ts, a normal file, a container with no start
    )
    def test_the_containers_own_start_is_read_with_the_ffprobe_beside_ffmpeg(
        self, monkeypatch, start_time_ms, expected
    ):
        probed: dict = {}

        def fake_probe(path, **kwargs):
            probed["path"] = path
            probed.update(kwargs)
            return MediaProbe(1000, (), start_time_ms=start_time_ms)

        monkeypatch.setattr(frames, "probe_media", fake_probe)
        assert frames.container_start_s("/m/Recording.ts", FF) == expected
        # Handing ffprobe the ffmpeg binary, or leaving its 60 s default, would only show up in production.
        assert probed == {"path": "/m/Recording.ts", "ffprobe": frames.ffprobe_path_for(FF), "timeout_s": 30.0}

    def test_the_probes_time_limit_can_be_shortened(self, monkeypatch):
        probed: dict = {}
        monkeypatch.setattr(frames, "probe_media", lambda path, **kwargs: probed.update(kwargs) or MediaProbe(1000, ()))
        frames.container_start_s("/m/Recording.ts", FF, timeout_s=5.0)
        assert probed["timeout_s"] == 5.0

    def test_a_cancelled_job_never_decodes_or_probes(self, monkeypatch):
        # The probe runs before ffmpeg exists, outside run_decode's cancel checks: on a stalled mount it would hold the
        # worker for the probe's timeout after the job was cancelled.
        monkeypatch.setattr(frames, "run_decode", lambda command, **kwargs: pytest.fail("decoded anyway"))
        monkeypatch.setattr(frames, "probe_media", lambda path, **kwargs: pytest.fail("probed anyway"))
        with pytest.raises(DecodeCancelledError, match="cancelled before decoding Recording.ts"):
            frames.decode_rows(
                "/m/Recording.ts",
                ffmpeg=FF,
                start_s=20.0,
                length_s=None,
                keyframes_only=True,
                fps=None,
                gpu=None,
                gpu_device_path=None,
                detect_boxes=lambda p: [()] * len(p),
                start_time_s=0.0,
                cancel_check=lambda: True,
            )
        with pytest.raises(DecodeCancelledError, match="cancelled before decoding Recording.ts"):
            frames.container_start_s("/m/Recording.ts", FF, cancel_check=lambda: True)

    def test_the_start_time_given_is_subtracted_from_every_row(self, monkeypatch):
        seen: dict = {}
        monkeypatch.setattr(frames, "run_decode", lambda command, **kwargs: seen.update(kwargs) or [])
        frames.decode_rows(
            "/m/Recording.ts",
            ffmpeg=FF,
            start_s=20.0,
            length_s=None,
            keyframes_only=True,
            fps=None,
            gpu=None,
            gpu_device_path=None,
            detect_boxes=lambda p: [()] * len(p),
            start_time_s=30000.0,
        )
        assert seen["pts_offset_s"] == 30000.0

    def test_a_file_whose_start_time_cannot_be_read_is_a_decode_error(self, monkeypatch):
        # Guessing 0.0 would time a recorded .ts 30000 s out and store it as a good answer; no answer is the safe one.
        def boom(path, **kwargs):
            raise ProbeError("ffprobe exited 1")

        monkeypatch.setattr(frames, "probe_media", boom)
        with pytest.raises(FrameDecodeError, match="could not read the start time of Recording.ts") as excinfo:
            frames.container_start_s("/m/Recording.ts", FF)
        assert type(excinfo.value) is FrameDecodeError

    def test_a_start_time_probe_that_times_out_is_a_decode_timeout(self, monkeypatch):
        # A stalled mount stalls ffprobe as surely as ffmpeg. As a plain decode error the file would take a worker
        # every run only to stall again; as a timeout it is left alone for a day, like a decode that timed out.
        def stalled(path, **kwargs):
            raise ProbeTimeoutError("ffprobe failed for /m/Recording.ts: TimeoutExpired")

        monkeypatch.setattr(frames, "probe_media", stalled)
        with pytest.raises(DecodeTimeoutError, match="reading the start time of Recording.ts timed out after 30 s"):
            frames.container_start_s("/m/Recording.ts", FF)

    def test_a_probe_not_started_for_earlier_stuck_ones_is_no_answer_this_time(self, monkeypatch):
        # Not this file's timeout: it isn't left alone for a day, only unanswered this run.
        def gated(path, **kwargs):
            raise ProbeStalledError(f"Not reading {path}: 2 earlier ffprobes are still stuck reading their files")

        monkeypatch.setattr(frames, "probe_media", gated)
        with pytest.raises(frames.ReadStalledError, match="could not read the start time of Recording.ts"):
            frames.container_start_s("/m/Recording.ts", FF)

    @pytest.mark.parametrize(
        ("keep_every", "drop_non_key", "bsf"),
        [(50, False, r"noise=drop=mod(n\,50)"), (None, True, "noise=drop=not(key)"),
         (50, True, r"noise=drop=not(key)+mod(n\,50)")],
    )  # fmt: skip
    def test_the_packet_drops_reach_the_command(self, monkeypatch, keep_every, drop_non_key, bsf):
        seen: dict = {}
        monkeypatch.setattr(frames, "run_decode", lambda command, **kwargs: seen.update(command=command) or [])
        frames.decode_rows(MOVIE, ffmpeg=FF, start_s=5100.0, length_s=None, keyframes_only=True, fps=None, gpu=None,
                           gpu_device_path=None, detect_boxes=lambda p: [()] * len(p), start_time_s=0.0,
                           keep_every=keep_every, drop_non_key=drop_non_key)  # fmt: skip
        expected, _ = frames.decode_command(FF, MOVIE, start_s=5100.0, length_s=None, keyframes_only=True, fps=None,
                                            gpu=None, gpu_device_path=None, keep_every=keep_every,
                                            drop_non_key=drop_non_key)  # fmt: skip
        assert seen["command"] == expected
        assert expected[expected.index("-bsf:V:0") + 1] == bsf


class TestReadTextAt:
    @pytest.mark.parametrize(
        ("gpu", "device", "hw"), [("NVIDIA", "cuda:0", True), (None, None, False)], ids=["gpu", "cpu"]
    )
    def test_one_second_at_the_read_size_on_the_workers_device_one_frame_per_request(
        self, monkeypatch, gpu, device, hw
    ):
        seen: dict = {}
        asked: list[tuple] = []

        def fake_run(command, **kwargs):
            seen["command"] = command
            seen.update(kwargs)
            assert kwargs["detect_boxes"](np.zeros((1, 720, 1280), np.uint8)) == [()]
            assert kwargs["detect_boxes"](np.zeros((1, 720, 1280), np.uint8)) == [()]
            return []

        def read_text(planes):
            asked.append(planes.shape)
            return [["THE INVESTIGATION", "IS NOW CLOSED."] if len(asked) == 1 else ["LATER"]]

        def cancel():
            return False

        def paused():
            return False

        def progress(*args):
            pass

        monkeypatch.setattr(frames, "run_decode", fake_run)
        lines = frames.read_text_at(MOVIE, ffmpeg=FF, at_s=5692.0, scale=4, gpu=gpu, gpu_device_path=device,
                                    read_text=read_text, cancel_check=cancel, timeout_s=42.0, start_time_s=0.0,
                                    download_format="p010le", ffmpeg_threads=3, pause_check=paused,
                                    progress_callback=progress)  # fmt: skip
        expected_command, _ = frames.decode_command(
            FF, MOVIE, start_s=5692.0, length_s=1.0, keyframes_only=False, fps=1, gpu=gpu, gpu_device_path=device,
            scale=4, download_format="p010le", ffmpeg_threads=3,
        )  # fmt: skip
        # The first frame of the second is the card's: a second frame (the next second's, when ffmpeg rounds) is never
        # read at all.
        assert lines == ["THE INVESTIGATION", "IS NOW CLOSED."]
        assert asked == [(1, 720, 1280)]
        seen.pop("detect_boxes")
        assert seen == {
            "command": expected_command,
            "hw_active": hw,
            "cancel_check": cancel,
            "pause_check": paused,
            "timeout_s": 42.0,
            "pts_offset_s": 0.0,
            "name": "Movie.mkv",
            "scale": 4,
            "chunk_frames": 1,
            "progress_callback": progress,
            "window_start_s": 5692.0,
            "window_length_s": 1.0,
            "with_colour": False,
        }

    def test_no_frame_there_reads_nothing(self, monkeypatch):
        monkeypatch.setattr(frames, "run_decode", lambda command, **kwargs: [])
        lines = frames.read_text_at(MOVIE, ffmpeg=FF, at_s=5692.0, scale=4, gpu=None, gpu_device_path=None,
                                    read_text=lambda planes: [["NEVER"]], start_time_s=0.0)  # fmt: skip
        assert lines == []

    def test_a_cancel_before_the_decode_starts_none(self, monkeypatch):
        monkeypatch.setattr(frames, "run_decode", lambda command, **kwargs: pytest.fail("decoded after a cancel"))
        with pytest.raises(frames.DecodeCancelledError):
            frames.read_text_at(MOVIE, ffmpeg=FF, at_s=5692.0, scale=4, gpu=None, gpu_device_path=None,
                                read_text=lambda planes: [], cancel_check=lambda: True, start_time_s=0.0)  # fmt: skip
