"""How ``generate_images`` picks its extraction mode from the keyframe probe, and the seek mode itself.

Three modes: the quick keyframe-only pass (``-skip_frame:v nokey``), a full decode of every frame, and seek mode, which
seeks to each thumbnail time and decodes only from the keyframe before it. Seek mode is for files whose keyframes are a
little too far apart for the quick pass (``gap_limit < max_gap <= KEYFRAME_SEEK_MAX_GAP_FACTOR * interval``).

The FFmpeg runner is replaced by a fake that records each call and writes the thumbnails it was asked for, so these
tests pin the generator's decisions. The runner's own seek command line is covered at the bottom, and real-FFmpeg
tests (skipped without ffmpeg) check that seek mode and the full decode write the same thumbnails, byte for byte.
"""

from __future__ import annotations

import math
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.processing import ffmpeg_runner
from media_preview_generator.processing.generator import (
    KEYFRAME_SEEK_BATCH_SIZE,
    KEYFRAME_SEEK_MAX_GAP_FACTOR,
    _seek_thumbnail_times,
    generate_images,
)

GENERATOR = "media_preview_generator.processing.generator"


def _config(tmp_path: Path, interval: int = 10) -> MagicMock:
    cfg = MagicMock()
    cfg.plex_bif_frame_interval = interval
    cfg.thumbnail_quality = 4
    cfg.tmp_folder = str(tmp_path)
    cfg.ffmpeg_path = "/usr/bin/ffmpeg"
    cfg.ffmpeg_threads = 2
    cfg.tonemap_algorithm = "hable"
    cfg.log_level = "INFO"
    cfg.server_display_name = None
    return cfg


def _unique_jpeg(number: int) -> bytes:
    return b"\xff\xd8\xff" + number.to_bytes(4, "big")


class FakeRunner:
    """Stands in for ``create_ffmpeg_runner``'s closure: records each call and writes its thumbnails.

    ``results`` holds one ``(returncode, stderr_lines)`` per call in order; calls past the list succeed. A successful
    full or keyframe run writes ``frames`` thumbnails; a seek run writes one per requested time.
    """

    def __init__(self, output_folder: Path, frames: int, results: list[tuple[int, list[str]]] | None = None) -> None:
        self.output_folder = output_folder
        self.frames = frames
        self.results = list(results or [])
        self.calls: list[dict] = []
        self.factory_kwargs: list[dict] = []
        # Thumbnail numbers a seek run leaves unwritten while still exiting 0.
        self.seek_skips: set[int] = set()

    def factory(self, **kwargs):
        self.factory_kwargs.append(kwargs)
        return self.run

    def run(self, use_skip: bool, **kwargs):
        self.calls.append({"use_skip": use_skip, **kwargs})
        rc, lines = self.results.pop(0) if self.results else (0, [])
        if rc == 0:
            seek_times = kwargs.get("seek_times")
            if seek_times is None:
                numbers = range(1, self.frames + 1)
            else:
                first = kwargs.get("seek_first_number", 1)
                numbers = range(first, first + len(seek_times))
            for number in numbers:
                if seek_times is not None and number in self.seek_skips:
                    continue
                (self.output_folder / f"img-{number:06d}.jpg").write_bytes(_unique_jpeg(number))
        return rc, 1.0, "1x", lines

    @property
    def seek_calls(self) -> list[dict]:
        return [c for c in self.calls if c.get("seek_times") is not None]

    @property
    def decode_calls(self) -> list[dict]:
        return [c for c in self.calls if c.get("seek_times") is None]


def _media_info(duration_s: float | None, container: str = "Matroska", frame_rate_mode: str = "CFR") -> MagicMock:
    info = MagicMock()
    info.video_tracks = [
        MagicMock(
            hdr_format=None,
            transfer_characteristics="BT.709",
            duration=None if duration_s is None else duration_s * 1000,
            frame_rate_mode=frame_rate_mode,
        )
    ]
    info.general_tracks = [MagicMock(format=container)]
    return info


def _generate(
    tmp_path: Path,
    *,
    max_gap: float | None,
    duration_s: float | None = 600.0,
    interval: int = 10,
    has_duplicates: bool = False,
    results: list[tuple[int, list[str]]] | None = None,
    range_kind: str = "sdr",
    extraction_mode: str | None = None,
    progress_callback=None,
    gpu: str | None = None,
    calls_out: list[dict] | None = None,
    seek_skips: set[int] | None = None,
    container: str = "Matroska",
    seek_inexact: str | None = None,
):
    out = tmp_path / "out"
    frames = math.ceil(duration_s / interval) if duration_s else 2
    fake = FakeRunner(out, frames, results)
    if calls_out is not None:
        fake.calls = calls_out
    fake.seek_skips = set(seek_skips or ())
    reports: list[int] = []
    probe = MagicMock(return_value=max_gap)
    dupes = MagicMock(return_value=has_duplicates)
    with (
        patch(f"{GENERATOR}.read_media_info", return_value=_media_info(duration_s, container)),
        patch(f"{GENERATOR}._seek_inexact_reason", return_value=seek_inexact),
        patch(f"{GENERATOR}.track_dynamic_range", return_value=range_kind),
        patch(f"{GENERATOR}._probe_max_keyframe_gap", probe),
        patch(f"{GENERATOR}._has_duplicate_thumbnails", dupes),
        patch.object(ffmpeg_runner, "create_ffmpeg_runner", side_effect=fake.factory),
    ):
        result = generate_images(
            "/test/film.mkv",
            str(out),
            gpu,
            "cuda:0" if gpu == "NVIDIA" else None,
            _config(tmp_path, interval),
            progress_callback=progress_callback,
            slow_path_callback=lambda: reports.append(1),
            extraction_mode=extraction_mode,
        )
    return SimpleNamespace(result=result, fake=fake, reports=reports, probe=probe, dupes=dupes, out=out)


@pytest.fixture
def loguru_messages():
    from loguru import logger

    messages: list[tuple[str, str]] = []
    handler_id = logger.add(lambda m: messages.append((m.record["level"].name, m.record["message"])), level="DEBUG")
    yield messages
    logger.remove(handler_id)


class TestSeekThumbnailTimes:
    """The times match the thumbnails ``fps=1/interval:round=up:start_time=0`` writes: one per interval mark up to the
    last frame, so a runtime that isn't a whole number of intervals gets one more for its tail."""

    @pytest.mark.parametrize(
        ("duration_s", "interval", "count"),
        [
            (25.0, 10, 3),  # tail past 20 s: thumbnails at 0, 10, 20
            (30.0, 10, 3),  # a whole number of intervals: the 30 s mark is past the last frame
            (30.5, 10, 4),  # the round=up tail thumbnail at 30 s
            (20.01, 10, 3),
            (9.0, 10, 1),  # shorter than one interval: one thumbnail at 0 s
            (2700.0, 10, 270),
            (2700.4, 10, 271),
            (7.0, 2, 4),
        ],
    )
    def test_count_matches_the_fps_filter_when_the_runtime_is(self, duration_s, interval, count):
        times = _seek_thumbnail_times(duration_s, interval)
        assert len(times) == count
        assert times == [k * interval for k in range(count)]


class TestSparseKeyframesUseSeekMode:
    @pytest.mark.parametrize(
        ("duration_s", "max_gap"),
        [(600.0, 13.0), (2700.4, 11.0), (95.0, 20.0), (9.0, 12.0)],
    )
    def test_seeks_to_every_thumbnail_time_when_the_gap_is_within_the_cap(self, tmp_path, duration_s, max_gap):
        run = _generate(tmp_path, max_gap=max_gap, duration_s=duration_s)

        expected = _seek_thumbnail_times(duration_s, 10)
        assert run.fake.decode_calls == [], "no full decode and no quick pass"
        sent = [t for c in run.fake.seek_calls for t in c["seek_times"]]
        assert sent == expected
        numbers = [c["seek_first_number"] for c in run.fake.seek_calls]
        sizes = [len(c["seek_times"]) for c in run.fake.seek_calls]
        assert numbers == [1 + sum(sizes[:i]) for i in range(len(sizes))], "thumbnail numbers continue across batches"
        assert all(size <= KEYFRAME_SEEK_BATCH_SIZE for size in sizes)
        assert sizes[-1] == 1, "the last thumbnail runs alone, so a stated runtime past the end loses only it"
        assert all(c["use_skip"] is False for c in run.fake.calls)
        assert run.reports == [], "seek mode isn't a full decode"
        run.dupes.assert_not_called()
        assert run.result[0] is True
        assert run.result[1] == len(expected)
        names = sorted(os.listdir(run.out))
        assert names == [f"{int(t):010d}.jpg" for t in expected]

    def test_seek_runs_report_no_progress_of_their_own(self, tmp_path):
        """Each seek run's FFmpeg progress covers one batch; the generator reports progress over the whole file."""
        progress = MagicMock()
        run = _generate(tmp_path, max_gap=13.0, duration_s=100.0, progress_callback=progress)

        assert len(run.fake.factory_kwargs) == 1, "one runner for every run of the file, so its SEI state carries over"
        assert all(c["report_progress"] is False for c in run.fake.seek_calls)
        percents = [c.args[0] for c in progress.call_args_list]
        assert percents == sorted(percents)
        assert percents[-1] == 100

    def test_full_decode_when_the_gap_is_above_the_cap(self, tmp_path, loguru_messages):
        run = _generate(tmp_path, max_gap=10 * KEYFRAME_SEEK_MAX_GAP_FACTOR + 0.5)

        assert run.fake.seek_calls == []
        assert [c["use_skip"] for c in run.fake.calls] == [False]
        assert run.reports == [1]
        assert any("Slow path" in m for level, m in loguru_messages if level == "INFO")

    def test_quick_pass_when_the_gap_is_within_tolerance(self, tmp_path):
        run = _generate(tmp_path, max_gap=10.4)

        assert run.fake.seek_calls == []
        assert [c["use_skip"] for c in run.fake.calls] == [True]

    def test_full_decode_when_the_runtime_is_unknown(self, tmp_path):
        """Seek mode needs the runtime to know which times to seek to."""
        run = _generate(tmp_path, max_gap=13.0, duration_s=None)

        assert run.fake.seek_calls == []
        assert [c["use_skip"] for c in run.fake.calls] == [False]
        assert run.reports == [1]

    def test_falls_back_to_a_full_decode_when_a_seek_run_fails(self, tmp_path, loguru_messages):
        run = _generate(tmp_path, max_gap=13.0, results=[(0, []), (1, ["Error while decoding stream"])])

        assert len(run.fake.seek_calls) == 2
        assert run.fake.calls[-1].get("seek_times") is None
        assert run.fake.calls[-1]["use_skip"] is False
        assert len(run.fake.calls) == 3
        assert run.reports == [1]
        assert run.result[0] is True and run.result[1] == 60
        assert any("Seeking" in m for level, m in loguru_messages if level == "WARNING")

    def test_a_batch_one_thumbnail_short_falls_back_to_a_full_decode(self, tmp_path, loguru_messages):
        """FFmpeg can exit 0 with an output that got no frame; a hole in the numbering would shift later thumbnails."""
        short = KEYFRAME_SEEK_BATCH_SIZE + 2  # in the second batch
        run = _generate(tmp_path, max_gap=13.0, seek_skips={short})

        assert len(run.fake.seek_calls) == 2, "no batch runs after the short one"
        assert run.fake.calls[-1].get("seek_times") is None and run.fake.calls[-1]["use_skip"] is False
        assert run.reports == [1]
        assert run.result[0] is True and run.result[1] == 60
        names = sorted(os.listdir(run.out))
        assert names == [f"{t:010d}.jpg" for t in range(0, 600, 10)], "the seek output was discarded"
        assert any("Seeking" in m for level, m in loguru_messages if level == "WARNING")

    def test_no_fallback_after_the_stall_watchdog(self, tmp_path):
        """A stuck mount would stall the full decode too: the file fails like any stalled run."""
        from media_preview_generator.processing.generator import STALL_WATCHDOG_LINE

        run = _generate(tmp_path, max_gap=13.0, results=[(-9, [STALL_WATCHDOG_LINE])])

        assert len(run.fake.calls) == 1
        assert run.result[0] is False

    @pytest.mark.parametrize(
        "no_frame_line",
        [
            "No filtered frames for output stream, trying to initialize anyway.",
            "[vost#3:0/mjpeg @ 0x5c1] Encoder thread received no packets",
        ],
    )
    def test_a_tail_time_past_the_end_is_dropped(self, tmp_path, no_frame_line):
        """A stated runtime past the end of the video adds a mark the fps filter writes nothing for either, so the
        preview keeps the others. FFmpeg says so in either of two ways."""
        no_frame = [no_frame_line]
        duration_s = 30.04
        count = len(_seek_thumbnail_times(duration_s, 10))
        batches = math.ceil((count - 1) / KEYFRAME_SEEK_BATCH_SIZE)
        run = _generate(tmp_path, max_gap=13.0, duration_s=duration_s, results=[(0, [])] * batches + [(1, no_frame)])

        assert run.fake.decode_calls == []
        assert run.fake.seek_calls[-1]["seek_times"] == [30.0]
        assert run.result[0] is True
        assert run.result[1] == count - 1
        assert run.reports == []

    @pytest.mark.parametrize("cause", ["cant_decode", "lacks_decoder"])
    def test_a_gpu_without_the_decoder_goes_to_the_cpu_without_a_full_decode_on_it(self, tmp_path, cause):
        """A full decode on the same GPU would fail the same way: the file goes straight to the CPU hand-off."""
        from media_preview_generator.processing.generator import GPU_CANT_DECODE_LINE, CodecNotSupportedError

        lines = [GPU_CANT_DECODE_LINE] if cause == "cant_decode" else ["hwaccel initialisation returned error"]
        calls: list[dict] = []
        with (
            patch(f"{GENERATOR}.display_turn", return_value=None),
            patch(f"{GENERATOR}.is_greyscale_h264", return_value=False),
            patch(f"{GENERATOR}._gpu_lacks_the_decoder", return_value=cause == "lacks_decoder"),
            pytest.raises(CodecNotSupportedError),
        ):
            _generate(tmp_path, max_gap=13.0, results=[(1, lines)], gpu="NVIDIA", calls_out=calls)

        assert len(calls) == 1
        assert calls[0].get("seek_times") is not None


class TestPathsThatNeverSeek:
    @pytest.mark.parametrize("container", ["MPEG-TS", "BDAV"])
    def test_transport_streams_decode_in_full(self, tmp_path, container):
        """Input -ss lands on the keyframe after the time in an MPEG-TS, so seek mode would shift every thumbnail."""
        run = _generate(tmp_path, max_gap=13.0, container=container)

        assert run.fake.seek_calls == []
        assert [c["use_skip"] for c in run.fake.calls] == [False]
        assert run.reports == [1]

    def test_forcing_seek_mode_on_a_transport_stream_is_refused(self, tmp_path):
        with pytest.raises(ValueError, match="seek"):
            _generate(tmp_path, max_gap=None, container="MPEG-TS", extraction_mode="seek")

    def test_a_file_seeking_cant_match_decodes_in_full(self, tmp_path, loguru_messages):
        run = _generate(tmp_path, max_gap=13.0, seek_inexact="its frame rate varies")

        assert run.fake.seek_calls == []
        assert [c["use_skip"] for c in run.fake.calls] == [False]
        assert run.reports == [1]
        assert any("its frame rate varies" in m for level, m in loguru_messages)

    def test_tone_mapped_hdr_decodes_in_full(self, tmp_path):
        run = _generate(tmp_path, max_gap=13.0, range_kind="hdr")

        assert run.fake.seek_calls == []
        assert [c["use_skip"] for c in run.fake.calls] == [False]
        assert run.reports == [1]

    def test_dolby_vision_profile_5_with_libplacebo_never_seeks(self, tmp_path):
        vulkan = SimpleNamespace(device="NVIDIA GeForce", is_software=False)
        with (
            patch("media_preview_generator.gpu.vulkan_probe.get_vulkan_device_info", return_value=vulkan),
            patch("media_preview_generator.gpu.ffmpeg_capabilities.dv5_uses_cuda", return_value=False),
        ):
            run = _generate(tmp_path, max_gap=13.0, range_kind="dv_profile5")

        assert run.fake.seek_calls == []
        assert [c["init_vulkan"] for c in run.fake.calls] == [True]
        run.probe.assert_not_called()

    def test_forcing_seek_mode_on_libplacebo_is_refused(self, tmp_path):
        vulkan = SimpleNamespace(device="NVIDIA GeForce", is_software=False)
        with (
            patch("media_preview_generator.gpu.vulkan_probe.get_vulkan_device_info", return_value=vulkan),
            patch("media_preview_generator.gpu.ffmpeg_capabilities.dv5_uses_cuda", return_value=False),
            pytest.raises(ValueError, match="seek"),
        ):
            _generate(tmp_path, max_gap=None, range_kind="dv_profile5", extraction_mode="seek")


class TestForcedModes:
    """For benchmarks: one mode, no probe, no safety-net rerun."""

    @pytest.mark.parametrize(("mode", "use_skip"), [("full", False), ("keyframe", True)])
    def test_forced_decode_modes_run_once(self, tmp_path, mode, use_skip):
        run = _generate(tmp_path, max_gap=13.0, has_duplicates=True, extraction_mode=mode)

        run.probe.assert_not_called()
        assert [c["use_skip"] for c in run.fake.calls] == [use_skip]
        assert run.fake.seek_calls == []

    def test_forced_seek_mode_does_not_fall_back(self, tmp_path):
        run = _generate(tmp_path, max_gap=None, results=[(1, ["boom"])], extraction_mode="seek")

        run.probe.assert_not_called()
        assert len(run.fake.calls) == 1
        assert run.fake.seek_calls
        assert run.result[0] is False


def _ffprobe_json(pts: list[float], start_time: float = 0.0) -> str:
    import json

    return json.dumps(
        {"packets": [{"pts_time": f"{t:.6f}"} for t in pts], "format": {"start_time": f"{start_time:.6f}"}}
    )


class TestChooseExtractionMode:
    """The decision ``generate_images`` and the benchmark script share."""

    @staticmethod
    def _choose(max_gap, *, container="Matroska", inexact=None, keyframe_pass=True, path_kind="sdr", duration_s=600.0):
        from media_preview_generator.processing.generator import choose_extraction_mode

        with (
            patch(f"{GENERATOR}._probe_max_keyframe_gap", return_value=max_gap) as probe,
            patch(f"{GENERATOR}._seek_inexact_reason", return_value=inexact) as inexact_check,
        ):
            info = _media_info(duration_s, container)
            choice = choose_extraction_mode("/m/f.mkv", info, 10, keyframe_pass=keyframe_pass, path_kind=path_kind)
        return choice, probe, inexact_check

    @pytest.mark.parametrize(
        ("max_gap", "mode"), [(None, "keyframe"), (5.0, "keyframe"), (10.6, "keyframe"), (13.0, "seek"), (20.5, "full")]
    )
    def test_the_gap_picks_the_mode(self, max_gap, mode):
        choice, _, _ = self._choose(max_gap)

        assert choice.mode == mode
        assert choice.max_gap == max_gap

    @pytest.mark.parametrize(
        "case",
        [
            {"container": "MPEG-TS"},
            {"container": "BDAV"},
            {"path_kind": "hdr10_zscale"},
            {"duration_s": None},
            {"inexact": "its frame rate varies"},
        ],
    )
    def test_a_file_seeking_doesnt_suit_decodes_in_full(self, case):
        choice, _, inexact_check = self._choose(13.0, **case)

        assert choice.mode == "full"
        assert choice.seek_inexact == case.get("inexact")
        if "inexact" not in case:
            inexact_check.assert_not_called()

    def test_no_keyframe_pass_means_a_full_decode_without_a_probe(self):
        choice, probe, _ = self._choose(5.0, keyframe_pass=False)

        assert choice.mode == "full"
        probe.assert_not_called()


class TestSeekInexactReason:
    """Seek mode matches a full decode only on a steady frame rate that starts near 0."""

    @staticmethod
    def _reason(
        stdout: str | None, *, frame_rate_mode: str = "CFR", duration_s: float = 600.0, rc: int = 0, interval: int = 10
    ):
        from media_preview_generator.processing.generator import _seek_inexact_reason

        proc = MagicMock(returncode=rc, stdout=stdout or "", stderr="")
        with patch(f"{GENERATOR}.subprocess.run", return_value=proc) as run:
            reason = _seek_inexact_reason(
                "/m/f.mkv", _media_info(duration_s, frame_rate_mode=frame_rate_mode), interval
            )
        return reason, run

    def test_a_steady_rate_from_0_seeks(self):
        # 23.976 fps in milliseconds: deltas of 41 and 42 ms, out of order (B-frames), two windows far apart.
        pts = [round(n * 1001 / 24000, 3) for n in range(72)]
        later = [300 + t for t in pts]
        reason, run = self._reason(_ffprobe_json([*pts[::-1], *later]))

        assert reason is None
        cmd = run.call_args.args[0]
        assert cmd[cmd.index("-read_intervals") + 1].startswith("0%+")

    def test_a_varying_rate_doesnt(self):
        pts = [n / 24 for n in range(48)] + [2 + n / 12 for n in range(24)]
        reason, _ = self._reason(_ffprobe_json(pts))

        assert reason is not None and "frame rate" in reason

    def test_mediainfo_saying_variable_rate_is_enough(self):
        reason, run = self._reason(None, frame_rate_mode="VFR")

        assert reason is not None and "frame rate" in reason
        run.assert_not_called()

    def test_video_starting_more_than_an_interval_in_doesnt(self):
        pts = [15 + n / 24 for n in range(48)]
        reason, _ = self._reason(_ffprobe_json(pts))

        assert reason is not None and "starts" in reason

    def test_video_starting_late_but_within_an_interval_seeks(self):
        # 595 s, not a whole number of intervals: 0.1 s more doesn't reach another mark.
        pts = [0.1 + n / 24 for n in range(48)]
        assert self._reason(_ffprobe_json(pts), duration_s=595.0)[0] is None

    @pytest.mark.parametrize("fps", [1, 0.4])
    def test_video_under_2_fps_doesnt(self, fps):
        """An input starts SEEK_LOOKBACK_S before its thumbnail: with frames further apart, it can hold no frame at or
        before the mark, where the full decode has one."""
        pts = [n / fps for n in range(12)]
        reason, _ = self._reason(_ffprobe_json(pts))

        assert reason is not None and "2 fps" in reason

    def test_a_late_start_that_adds_a_thumbnail_doesnt(self):
        """Video 0.3 s in, 10 s long, at a 1 s interval: the full decode's marks run to 10.3 s, 11 thumbnails, while the
        runtime alone gives 10."""
        pts = [0.3 + n / 24 for n in range(72)]
        reason, _ = self._reason(_ffprobe_json(pts), duration_s=10.0, interval=1)

        assert reason is not None and "starts 0.3s in" in reason

    def test_a_late_start_that_keeps_the_count_seeks(self):
        pts = [0.3 + n / 24 for n in range(72)]
        assert self._reason(_ffprobe_json(pts), duration_s=25.0, interval=10)[0] is None

    def test_the_containers_start_time_is_0(self):
        pts = [1.4 + n / 24 for n in range(48)]
        assert self._reason(_ffprobe_json(pts, start_time=1.4))[0] is None

    @pytest.mark.parametrize("stdout", ["", "not json", _ffprobe_json([])])
    def test_no_answer_from_ffprobe_doesnt_seek(self, stdout):
        assert self._reason(stdout)[0] is not None

    def test_ffprobe_failing_doesnt_seek(self):
        assert self._reason(_ffprobe_json([0, 1 / 24]), rc=1)[0] is not None


def _runner(path_kind: str = "sdr", gpu: str | None = None, device: str | None = None):
    config = SimpleNamespace(ffmpeg_path="/usr/bin/ffmpeg", thumbnail_quality=4, log_level="INFO", ffmpeg_threads=2)
    return ffmpeg_runner.create_ffmpeg_runner(
        video_file="/media/Movie.mkv",
        output_folder="/tmp/out",
        gpu=gpu,
        gpu_device_path=device,
        config=config,
        progress_callback=None,
        ffmpeg_threads_override=None,
        cancel_check=None,
        path_kind=path_kind,
        libplacebo_vf=None,
        use_libplacebo=False,
        dv5_software_fallback=False,
        base_scale="scale=w=320:h=240:force_original_aspect_ratio=decrease",
        fps_filter="fps=fps=0.1:round=up:start_time=0",
        hdr10_zscale_chain="ZSCALE_CHAIN",
    )


def _seek_argv(gpu: str | None, device: str | None, times: list[float], first: int) -> list[str]:
    runner = _runner(gpu=gpu, device=device)
    proc = MagicMock(returncode=0, pid=4242)
    proc.poll.return_value = 0
    with (
        patch.object(ffmpeg_runner.subprocess, "Popen", return_value=proc) as popen,
        patch.object(ffmpeg_runner.time, "sleep"),
    ):
        runner(use_skip=False, seek_times=times, seek_first_number=first)
    return list(popen.call_args.args[0])


class TestSeekRunner:
    def test_a_seek_run_on_another_chain_is_refused(self):
        with pytest.raises(ValueError, match="plain SDR chain"):
            _runner(path_kind="hdr10_zscale")(use_skip=False, seek_times=[0.0, 10.0])

    def test_a_3d_refusal_returns_from_the_seek_run_and_the_next_run_reads_without_the_sei(self):
        """A seek run FFmpeg refuses for a 3D layout stored twice doesn't rerun itself (earlier batches' thumbnails are
        in the folder): it returns, and the full decode the caller falls back to reads the file without the SEI."""
        proc = MagicMock(returncode=239, pid=4242)
        proc.poll.return_value = 239
        with (
            patch.object(ffmpeg_runner.subprocess, "Popen", return_value=proc) as popen,
            patch.object(ffmpeg_runner.time, "sleep"),
            patch(f"{GENERATOR}.h264_side_data_twice", return_value=True),
            patch(f"{GENERATOR}._save_ffmpeg_failure_log"),
        ):
            runner = _runner()
            rc, *_ = runner(use_skip=False, seek_times=[0.0, 10.0], seek_first_number=1)
            assert rc == 239
            assert popen.call_count == 1, "no rerun of the seek run itself"
            proc.returncode = 0
            proc.poll.return_value = 0
            runner(use_skip=False)

        full_argv = list(popen.call_args.args[0])
        assert "-bsf:V:0" in full_argv


class TestSeekCommandLine:
    @pytest.mark.parametrize(
        ("gpu", "device", "hwaccel", "init"),
        [
            ("NVIDIA", "cuda:1", "cuda", "cuda=hw:1"),
            ("NVIDIA", None, "cuda", "cuda=hw"),
            ("INTEL", "/dev/dri/renderD128", "vaapi", "vaapi=hw:/dev/dri/renderD128"),
            ("AMD", "/dev/dri/renderD129", "vaapi", "vaapi=hw:/dev/dri/renderD129"),
            ("WINDOWS_GPU", None, "d3d11va", "d3d11va=hw"),
        ],
    )
    def test_one_gpu_device_per_run_shared_by_every_input(self, gpu, device, hwaccel, init):
        args = _seek_argv(gpu, device, [20.0, 30.0, 40.0], first=3)

        assert [args[i + 1] for i, a in enumerate(args) if a == "-init_hw_device"] == [init]
        first_input = args.index("-i")
        assert args.index("-init_hw_device") < first_input
        assert [args[i + 1] for i, a in enumerate(args) if a == "-hwaccel"] == [hwaccel] * 3
        assert [args[i + 1] for i, a in enumerate(args) if a == "-hwaccel_device"] == ["hw"] * 3

    def test_thumbnail_0_keeps_the_files_own_fps_filter(self):
        """Only start_time=0 fills mark 0 with the first frame of a video that starts after the file does."""
        args = _seek_argv(None, None, [0.0, 10.0], first=1)

        filters = [args[i + 1] for i, a in enumerate(args) if a == "-vf"]
        assert filters[0].startswith("fps=fps=0.1:round=up:start_time=0,")
        assert filters[1].startswith("fps=fps=0.1:round=up,")
        assert [args[i + 1] for i, a in enumerate(args) if a == "-ss"] == ["0.000", "9.500"]

    def test_videotoolbox_keeps_its_own_session_per_input(self):
        args = _seek_argv("APPLE", None, [20.0, 30.0], first=1)

        assert "-init_hw_device" not in args
        assert [args[i + 1] for i, a in enumerate(args) if a == "-hwaccel"] == ["videotoolbox"] * 2

    @pytest.mark.parametrize(
        ("gpu", "device", "hwaccel"),
        [(None, None, []), ("NVIDIA", "cuda:0", ["-hwaccel", "cuda"]), ("APPLE", None, ["-hwaccel", "videotoolbox"])],
    )
    def test_one_input_and_one_output_per_thumbnail(self, gpu, device, hwaccel):
        args = _seek_argv(gpu, device, [20.0, 30.0, 40.0], first=3)

        inputs = [i for i, a in enumerate(args) if a == "-i"]
        assert len(inputs) == 3
        for i, t in zip(inputs, ["19.500", "29.500", "39.500"], strict=True):
            assert args[i - 2 : i] == ["-ss", t], "input -ss: accurate seek to just before the thumbnail time"
            if hwaccel:
                head = args[:i]
                last_hwaccel = len(head) - 1 - head[::-1].index("-hwaccel")
                assert last_hwaccel > (inputs[inputs.index(i) - 1] if inputs.index(i) else 0), "hwaccel per input"
                assert args[last_hwaccel + 1] == hwaccel[1]
        assert args.index("-copyts") < inputs[0] and args.index("-start_at_zero") < inputs[0]
        assert "-skip_frame:v" not in args
        maps = [args[i + 1] for i, a in enumerate(args) if a == "-map"]
        assert maps == ["0:V:0", "1:V:0", "2:V:0"]
        assert [args[i + 1] for i, a in enumerate(args) if a == "-frames:v"] == ["1", "1", "1"]
        assert [args[i + 1] for i, a in enumerate(args) if a == "-start_number"] == ["3", "4", "5"]
        assert [a for a in args if a.endswith(".jpg")] == ["/tmp/out/img-%06d.jpg"] * 3
        filters = [args[i + 1] for i, a in enumerate(args) if a == "-vf"]
        assert len(filters) == 3
        assert all(f.startswith("fps=fps=0.1:round=up,") for f in filters), (
            "the fps filter picks, from the file's start"
        )
        assert all("320" in f for f in filters)


needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="needs ffmpeg"
)


def _render(path: Path, rate: str, frames: int) -> str:
    try:
        subprocess.run(
            [
                "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size=160x120:rate={rate}",
                "-frames:v", str(frames), "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-g", "300", str(path),
            ],
            check=True,
            capture_output=True,
        )  # fmt: skip
    except subprocess.CalledProcessError:
        pytest.skip("needs ffmpeg with libx264")
    return str(path)


def _extract_both(tmp_path: Path, video: str, interval: int) -> dict[str, dict[str, bytes]]:
    cfg = _config(tmp_path, interval=interval)
    cfg.ffmpeg_path = shutil.which("ffmpeg")
    outputs = {}
    for mode in ("full", "seek"):
        out = tmp_path / mode
        success, _count, *_ = generate_images(video, str(out), None, None, cfg, extraction_mode=mode)
        assert success
        outputs[mode] = {name: (out / name).read_bytes() for name in sorted(os.listdir(out))}
    return outputs


@needs_ffmpeg
@pytest.mark.parametrize("frames", [600, 732, 1464, 721])
def test_seek_mode_writes_the_thumbnails_a_full_decode_writes(tmp_path, frames):
    """Real FFmpeg at 24 fps, frames sitting exactly on each 5 s mark: same names and the same pictures. 721 frames end
    one frame past the 30 s mark."""
    video = _render(tmp_path / "clip.mkv", "24", frames)

    outputs = _extract_both(tmp_path, video, 5)

    assert list(outputs["seek"]) == list(outputs["full"])
    assert outputs["seek"] == outputs["full"]


@needs_ffmpeg
@pytest.mark.parametrize("frames", [900, 899, 1200])
def test_seek_mode_keeps_the_full_decodes_tail_when_frames_sit_between_marks(tmp_path, frames):
    """Real FFmpeg at 29.97 fps, where no frame sits on a mark. 900 frames end at 30.03 s with the last frame at
    29.997 s: the fps filter still writes a thumbnail for the 30 s mark (the last frame), and seek mode must too. 899
    frames end at 29.997 s, short of the mark, so neither writes it."""
    video = _render(tmp_path / "clip.mkv", "30000/1001", frames)

    outputs = _extract_both(tmp_path, video, 10)

    assert list(outputs["seek"]) == list(outputs["full"])
    assert outputs["seek"] == outputs["full"]


@needs_ffmpeg
def test_seek_mode_keeps_the_full_decodes_first_thumbnail_when_the_video_starts_late(tmp_path):
    """Real FFmpeg: the video starts 0.1 s after the audio, with a black first frame. The fps filter's thumbnail 0 is
    that first frame, so seek mode's must be too, not the next mark's picture."""
    video = tmp_path / "late.mkv"
    try:
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=black:size=160x120:rate=24:duration=0.0417",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=160x120:rate=24:duration=25",
                "-f",
                "lavfi",
                "-i",
                "anullsrc=r=48000:cl=mono",
                "-filter_complex",
                "[0:v][1:v]concat=n=2:v=1[v]",
                "-map",
                "[v]",
                "-map",
                "2:a",
                "-t",
                "25",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                "-g",
                "300",
                "-c:a",
                "aac",
                "-output_ts_offset",
                "0",
                str(tmp_path / "raw.mkv"),
            ],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                "ffmpeg", "-v", "error", "-y", "-itsoffset", "0.1", "-i", str(tmp_path / "raw.mkv"),
                "-i", str(tmp_path / "raw.mkv"), "-map", "0:v", "-map", "1:a", "-c", "copy", str(video),
            ],
            check=True,
            capture_output=True,
        )  # fmt: skip
    except subprocess.CalledProcessError:
        pytest.skip("needs ffmpeg with libx264 and aac")

    outputs = _extract_both(tmp_path, str(video), 10)

    assert list(outputs["seek"]) == list(outputs["full"])
    assert outputs["seek"] == outputs["full"]


@needs_ffmpeg
def test_a_late_start_that_adds_a_thumbnail_keeps_the_full_decodes_count_and_pictures(tmp_path):
    """Real FFmpeg at a 1 s interval, video 0.3 s after the audio: the full decode writes a thumbnail for the 10 s mark
    the runtime alone doesn't reach. The app picks the full decode for it, so the preview matches."""
    raw = tmp_path / "raw.mkv"
    video = tmp_path / "late.mkv"
    try:
        subprocess.run(
            [
                "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=24:duration=10",
                "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono", "-t", "10.3", "-c:v", "libx264", "-preset",
                "ultrafast", "-pix_fmt", "yuv420p", "-g", "36", "-c:a", "aac", str(raw),
            ],
            check=True,
            capture_output=True,
        )  # fmt: skip
        subprocess.run(
            [
                "ffmpeg", "-v", "error", "-y", "-itsoffset", "0.3", "-i", str(raw), "-i", str(raw),
                "-map", "0:v", "-map", "1:a", "-c", "copy", str(video),
            ],
            check=True,
            capture_output=True,
        )  # fmt: skip
    except subprocess.CalledProcessError:
        pytest.skip("needs ffmpeg with libx264 and aac")
    cfg = _config(tmp_path, interval=1)
    cfg.ffmpeg_path = shutil.which("ffmpeg")
    outputs = {}
    for mode in ("full", None):
        out = tmp_path / str(mode)
        with patch(f"{GENERATOR}._probe_max_keyframe_gap", return_value=1.5):
            success, _count, *_ = generate_images(str(video), str(out), None, None, cfg, extraction_mode=mode)
        assert success
        outputs[mode] = {name: (out / name).read_bytes() for name in sorted(os.listdir(out))}

    assert len(outputs["full"]) == 11
    assert outputs[None] == outputs["full"]


@needs_ffmpeg
@pytest.mark.parametrize("kind", ["steady", "variable", "late"])
def test_seek_inexact_reason_reads_real_files(tmp_path, kind):
    from media_preview_generator.processing.generator import _seek_inexact_reason

    video = tmp_path / "v.mkv"
    source = ["-f", "lavfi", "-i", "testsrc2=size=160x120:rate=24:duration=60"]
    extra = {
        "steady": [],
        "variable": ["-vf", "setpts='if(lt(N,720),N/24,30+(N-720)/12)/TB'", "-fps_mode", "vfr"],
        # Behind an audio track that starts at 0: a file whose every stream starts late counts from its own start.
        "late": ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono", "-t", "75", "-c:a", "aac"],
    }[kind]
    if kind == "late":
        source = ["-itsoffset", "15", *source]
    try:
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", *source, *extra, "-c:v", "libx264", "-preset", "ultrafast", str(video)],
            check=True,
            capture_output=True,
        )
    except subprocess.CalledProcessError:
        pytest.skip("needs ffmpeg with libx264")
    info = _media_info(60.0 if kind != "variable" else 90.0)

    reason = _seek_inexact_reason(str(video), info, 10)

    assert (reason is None) == (kind == "steady"), reason
