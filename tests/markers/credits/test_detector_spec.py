"""The detector the pipeline runs: what it stores, when a file needs a worker, and nodes."""

# ruff: noqa: F811 - imported fixtures

from __future__ import annotations

import dataclasses
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from media_preview_generator.marker_types import Candidate, FileIdentity, MarkerType, Source
from media_preview_generator.markers.credits import (
    detector,
    detector_due,
    detector_reads,
    detector_start,
    frames,
)
from media_preview_generator.markers.credits.textdet_helper import (
    TextDetCancelledError,
    TextDetUnavailableError,
)
from media_preview_generator.markers.decide_chapters import chapter_hint, chapter_over_story
from media_preview_generator.markers.pipeline_context import DetectorAnswer, DetectorUnavailableError
from media_preview_generator.markers.store import MarkerStore
from media_preview_generator.markers.store_rows import FileRecord
from media_preview_generator.media.ffprobe import MediaProbe, ProbeStalledError, ProbeTimeoutError
from media_preview_generator.processing.ffmpeg_exits import CodecNotSupportedError
from media_preview_generator.servers.base import ServerType
from tests.markers import pipeline_helpers
from tests.markers.credits.detector_helpers import (
    CARDS,
    DOWNLOAD,
    EPISODE,
    LONG_EPISODE_S,
    MOVIE,
    STORY,
    Decodes,
    FileDecodes,
    probes,  # noqa: F401 - fixtures
)
from tests.markers.fakes import ready_publisher


class FakePool:
    def __init__(self):
        self.calls = []
        self.gpu_workers = []
        self.hooks = []

    def detect_boxes(self, planes, *, gpu, gpu_device_path, gpu_worker=None, on_cpu=None, cancel_check=None):
        self.calls.append((gpu, gpu_device_path))
        self.gpu_workers.append(gpu_worker)
        self.hooks.append((on_cpu, cancel_check))
        return [()] * len(planes)

    def read_text(self, planes, *, gpu, gpu_device_path, gpu_worker=None, on_cpu=None, cancel_check=None):
        self.calls.append(("read", gpu, gpu_device_path))
        self.gpu_workers.append(gpu_worker)
        self.hooks.append((on_cpu, cancel_check))
        return [["A LINE."]] * len(planes)


@pytest.fixture
def pool(monkeypatch):
    fake = FakePool()
    monkeypatch.setattr(detector, "get_textdet_pool", lambda: fake)
    return fake


NOW = datetime(2026, 9, 16, 12, 0, tzinfo=UTC)


class _Settings(SimpleNamespace):
    """The detection settings the detector reads: the credits windows and which sources are on (``off``)."""

    def source_enabled(self, source_id: str) -> bool:
        return source_id not in self.off


@pytest.fixture
def ctx(tmp_path):
    store = MarkerStore(str(tmp_path / "markers.db"))
    clock = SimpleNamespace(now=NOW)
    # run_memo as PipelineContext answers outside a run of the file: a fresh dict every call, nothing kept.
    yield SimpleNamespace(config=SimpleNamespace(ffmpeg_path="/usr/lib/jellyfin-ffmpeg/ffmpeg"), force=False, store=store,
                          now=lambda: clock.now, clock=clock, run_memo=lambda path: {},
                          settings=_Settings(credits_tv_s=None, credits_movie_s=None, off=set()))  # fmt: skip
    store.close()


class TestDetect:
    def _find(self, monkeypatch, answer):
        seen: list[dict] = []

        def find(path, **kwargs):
            seen.append({"path": path, **kwargs})
            if isinstance(answer, BaseException):
                raise answer
            start, end = answer if isinstance(answer, tuple) else (answer, None)
            return detector_reads.CreditsTextResult(start, end, (), (), ())

        monkeypatch.setattr(detector, "find_credits", find)
        return seen

    def test_a_roll_to_the_end_becomes_one_credits_candidate_without_an_end(self, monkeypatch, pool, ctx):
        seen = self._find(monkeypatch, 5690.4996)
        phase = []
        cancel = lambda: False  # noqa: E731 — identity is asserted: the detector must forward this exact callable
        assert detector.detect_credits_text(
            MOVIE, ctx=ctx, gpu="NVIDIA", gpu_device_path="cuda:0", phase_callback=phase.append, cancel_check=cancel
        ) == DetectorAnswer(
            (Candidate(MarkerType.CREDITS, 5_690_500, None, Source.CREDITS_TEXT, credit_roll=True),),
            "steps back to the earliest kept start",
        )
        (call,) = seen
        assert (call["path"], call["duration_ms"], call["is_episode"], call["ffmpeg"], call["gpu"], call["gpu_device_path"]) == (
            MOVIE.canonical_path, 6_000_000, False, "/usr/lib/jellyfin-ffmpeg/ffmpeg", "NVIDIA", "cuda:0")  # fmt: skip
        assert call["cancel_check"] is cancel
        # The GPU decode check is no worker's work: it runs in the background when a job builds the pool.
        # Call it rather than checking it is set: a phase callback wired to something else would leave the worker row
        # showing the pipeline's last text for the whole decode. Equality, not identity — ``phase.append`` is a fresh
        # bound method on every access.
        call["phase"](detector.READING_PHASE)
        assert phase == [detector.READING_PHASE]
        call["detect_boxes"](frames.np.zeros((2, 180, 320), frames.np.uint8))
        assert pool.calls == [("NVIDIA", "cuda:0")]

    @pytest.mark.parametrize("start_s", [5690.0, None], ids=["found", "nothing-found"])
    @pytest.mark.parametrize(
        ("steps", "saved"),
        [(("scene",), {"scene"}), ((), set()), (None, None)],
        ids=["one", "none", "a-node-named-none"],
    )
    def test_the_steps_it_went_through_come_with_the_answer(self, monkeypatch, pool, ctx, start_s, steps, saved):
        found = detector_reads.CreditsTextResult(start_s, None, (), (), (), steps=steps)
        monkeypatch.setattr(detector, "find_credits", lambda path, **kwargs: found)
        assert detector.detect_credits_text(MOVIE, ctx=ctx).steps == saved

    def test_a_films_original_title_reaches_find_credits(self, monkeypatch, pool, ctx):
        seen = self._find(monkeypatch, None)
        detector.detect_credits_text(dataclasses.replace(MOVIE, original_title="PREZIDENTKA"), ctx=ctx)
        assert seen[0]["original_title"] == "PREZIDENTKA"
        detector.detect_credits_text(MOVIE, ctx=ctx)
        assert "original_title" not in seen[1]

    def test_a_films_original_title_reaches_the_node(self, monkeypatch, pool, ctx):
        from media_preview_generator.nodes import executor, remote_ops

        sent: list[dict] = []

        def find_on_node(path, **kwargs):
            sent.append(kwargs)
            return detector_reads.CreditsTextResult(None, None, (), (), ())

        monkeypatch.setattr(executor, "current_placement", lambda: object())
        monkeypatch.setattr(remote_ops, "find_credits", find_on_node)
        detector.detect_credits_text(dataclasses.replace(MOVIE, original_title="PREZIDENTKA"), ctx=ctx)
        assert sent[0]["original_title"] == "PREZIDENTKA"

    def test_the_workers_progress_callback_reaches_find_credits(self, monkeypatch, pool, ctx):
        seen = self._find(monkeypatch, None)
        sentinel = MagicMock()
        detector.detect_credits_text(MOVIE, ctx=ctx, progress_callback=sentinel)
        assert seen[0]["progress_callback"] is sentinel

    @pytest.mark.parametrize(
        ("which", "tv_s", "movie_s", "tail_s"),
        [
            ("movie", None, None, 900.0),
            ("episode", None, None, 450.0),
            ("movie", 1800, None, 900.0),
            ("episode", None, 1800, 450.0),
            ("movie", None, 1800, 1800.0),
            ("episode", 300, None, 300.0),
            ("movie", 300, 600, 600.0),
            ("episode", 300, 600, 300.0),
        ],
    )
    def test_the_tail_it_asks_for_is_the_users_window_for_the_files_kind(
        self, monkeypatch, pool, ctx, which, tv_s, movie_s, tail_s
    ):
        seen = self._find(monkeypatch, None)
        ctx.settings.credits_tv_s, ctx.settings.credits_movie_s = tv_s, movie_s
        rec = MOVIE if which == "movie" else EPISODE
        detector.detect_credits_text(rec, ctx=ctx)
        assert seen[0]["tail_s"] == tail_s
        assert seen[0]["is_episode"] is (which == "episode")

    @pytest.mark.parametrize(
        ("rec", "tv_s", "movie_s", "earliest_s"),
        [
            (MOVIE, None, None, 5100.0),  # a 100 min movie on Automatic: the 900 s cap
            (MOVIE, None, 1800, 4200.0),  # a 30 min movie window raises the cap to its own reach
            (MOVIE, None, 300, 5100.0),  # a small window never lowers the cap
            # A 3 h movie on Automatic: a tenth of the file, the tail that is read, not 900 s.
            (dataclasses.replace(MOVIE, duration_ms=10_800_000), None, None, 9720.0),
            (EPISODE, None, None, 990.0),  # a 22 min episode: the last 25 %
            (EPISODE, 600, None, 720.0),  # a 10 min TV window reaches further, never before the middle
            # Neither a movie nor in a season: the movie window's tail, but no movie cap.
            (FileRecord(9, "/m/Some Show - Pilot.mkv", 100, 1, 6_000_000, None, False), None, None, 4500.0),
        ],
    )
    def test_the_steps_are_bounded_by_the_earliest_start_the_decision_keeps(
        self, monkeypatch, pool, ctx, rec, tv_s, movie_s, earliest_s
    ):
        seen = self._find(monkeypatch, None)
        ctx.settings.credits_tv_s, ctx.settings.credits_movie_s = tv_s, movie_s
        detector.detect_credits_text(rec, ctx=ctx)
        assert seen[0]["earliest_start_s"] == earliest_s

    def test_a_scene_after_the_roll_gives_the_candidate_its_end(self, monkeypatch, pool, ctx):
        self._find(monkeypatch, (5690.4996, 5899.0004))
        assert detector.detect_credits_text(MOVIE, ctx=ctx).candidates == (
            Candidate(MarkerType.CREDITS, 5_690_500, 5_899_000, Source.CREDITS_TEXT, credit_roll=True),
        )

    @pytest.mark.parametrize(
        ("rec", "episode"),
        [
            (EPISODE, True),
            (MOVIE, False),
            # Neither a movie nor in a season (a "Pilot" file on its own): read as a movie. Only this cell tells
            # ``season_key is not None`` from ``not is_movie``.
            (FileRecord(9, "/m/Some Show - Pilot.mkv", 100, 1, 1_320_000, None, False), False),
        ],
    )
    def test_only_a_file_in_a_season_is_read_as_an_episode(self, monkeypatch, pool, ctx, rec, episode):
        seen = self._find(monkeypatch, None)
        # "Nothing found" is stored with this build's basis too, or credits_text_due would ask it again every run.
        assert detector.detect_credits_text(rec, ctx=ctx) == DetectorAnswer((), "steps back to the earliest kept start")
        assert seen[0]["is_episode"] is episode

    def test_the_pause_and_the_workers_threads_are_handed_on(self, monkeypatch, pool, ctx):
        seen = self._find(monkeypatch, None)

        def paused():
            return False

        detector.detect_credits_text(MOVIE, ctx=ctx, gpu="NVIDIA", gpu_device_path="cuda:0", pause_check=paused,
                                     ffmpeg_threads=3, fallback_callback=lambda _reason: None)  # fmt: skip
        assert seen[0]["pause_check"] is paused and seen[0]["ffmpeg_threads"] == 3

    def test_a_gpu_decode_failure_is_a_codec_error_for_the_workers_cpu_rerun(self, monkeypatch, pool, ctx):
        said = ("[hevc @ 0x1] Failed to sync surface 0x5 (operation failed).",)
        failure = frames.GpuDecodeError("ffmpeg exited 1 decoding Movie (2020).mkv on the GPU", stderr_tail=said)
        self._find(monkeypatch, failure)
        with pytest.raises(CodecNotSupportedError, match="exited 1") as excinfo:
            detector.detect_credits_text(MOVIE, ctx=ctx, gpu="NVIDIA", gpu_device_path="cuda:0")
        # What ffmpeg said goes with it, for the job log's line before the CPU rerun.
        assert frames.gpu_failure_lines(excinfo.value) == said

    @pytest.mark.parametrize(
        "kind",
        [None, "codec", "hwaccel", "stopped_part_way", "io_error", "stall", "signal"],
    )
    def test_a_gpu_decode_failure_keeps_why_it_failed_for_the_worker(self, monkeypatch, pool, ctx, kind):
        # The worker keeps a read error or a stall away from the other GPUs by this kind.
        failure = frames.GpuDecodeError("ffmpeg failed", fallback_kind=kind)
        self._find(monkeypatch, failure)

        with pytest.raises(CodecNotSupportedError) as excinfo:
            detector.detect_credits_text(MOVIE, ctx=ctx, gpu="NVIDIA", gpu_device_path="cuda:0")

        assert excinfo.value.kind == (kind or "codec")

    @pytest.mark.parametrize(("gpu", "device"), [("NVIDIA", "cuda:0"), (None, None)], ids=["gpu-worker", "cpu-worker"])
    def test_a_video_no_device_can_decode_is_the_files_failure_and_isnt_rerun_on_the_cpu(
        self, monkeypatch, pool, ctx, gpu, device
    ):
        # Previews' rule for "no decoder found for": the CPU rerun would fail the same way.
        rec = ctx.store.upsert_file(
            FileIdentity(MOVIE.canonical_path, MOVIE.size, MOVIE.mtime_ns), duration_ms=MOVIE.duration_ms,
            season_key=None, is_movie=True,
        )  # fmt: skip
        seen = self._find(monkeypatch, frames.NoDecoderError("This file's video can't be decoded by any device"))
        with pytest.raises(DetectorUnavailableError, match="can't be decoded by any device") as caught:
            detector.detect_credits_text(rec, ctx=ctx, gpu=gpu, gpu_device_path=device)
        assert caught.value.this_file is True
        assert [call["gpu"] for call in seen] == [gpu]
        assert "can't be decoded by any device" in ctx.store.get_detector_failure(rec.id, Source.CREDITS_TEXT)

    # GPU decode read no frames of the tail (exit 0): the CPU reads the same file to tell a GPU that missed them from a
    # file that has none there. Seen in production: 14 of 19 GPU->CPU fallbacks were files cut short (
    # Tomorrow S03E01: 104,856,928 bytes of a 42-minute remux), blamed on the GPU, and the CPU found nothing either.
    READ = detector_reads.CreditsTextResult(5690.5, None, ((5100.0, 0, 120.0, ()), (5690.0, 2, 12.0, CARDS)), (), ())
    READ_NOTHING = detector_reads.CreditsTextResult(None, None, (), (), ())

    @staticmethod
    def _gpu_reads_nothing(monkeypatch, cpu_answer, gpu_answer=None):
        """find_credits that reads no frames on the GPU (or ``gpu_answer``), and ``cpu_answer`` on the CPU."""
        seen: list[dict] = []

        def find(path, **kwargs):
            seen.append({"path": path, **kwargs})
            if kwargs["gpu"] is None:
                return cpu_answer
            if gpu_answer is not None:
                return gpu_answer
            raise frames.GpuReadNothingError()

        monkeypatch.setattr(detector, "find_credits", find)
        return seen

    @staticmethod
    def _readable(monkeypatch, seconds):
        """How far the file's video can be read, as ``frames.readable_video_s`` answers it (None: can't tell)."""
        calls: list[dict] = []

        def readable(path, ffmpeg, **kwargs):
            calls.append({"path": path, "ffmpeg": ffmpeg, **kwargs})
            return seconds

        monkeypatch.setattr(detector.frames, "readable_video_s", readable)
        return calls

    @staticmethod
    def _stored(ctx, rec=MOVIE):
        return ctx.store.upsert_file(FileIdentity(rec.canonical_path, rec.size, rec.mtime_ns),
                                     duration_ms=rec.duration_ms, season_key=rec.season_key,
                                     is_movie=rec.is_movie)  # fmt: skip

    def test_a_file_cut_short_is_recorded_as_that_not_as_a_gpu_failure(self, monkeypatch, pool, ctx, loguru_caplog):
        rec = self._stored(ctx)
        seen = self._gpu_reads_nothing(monkeypatch, self.READ_NOTHING)
        readable = self._readable(monkeypatch, 1630.4)
        flagged: list[str] = []
        cancel = lambda: False  # noqa: E731 — identity is asserted
        with pytest.raises(DetectorUnavailableError) as caught:
            detector.detect_credits_text(rec, ctx=ctx, gpu="NVIDIA", gpu_device_path="cuda:0", ffmpeg_threads=3,
                                         cancel_check=cancel, fallback_callback=flagged.append,
                                         gpu_worker=True)  # fmt: skip
        cut_short = "the file ends before its stated length (27:10 of 1:40:00 readable)"
        assert str(caught.value) == cut_short
        # The GPU's reading, then the CPU's of the same file, at ffmpeg's own thread count as any CPU work.
        assert [(c["gpu"], c["gpu_device_path"], c["ffmpeg_threads"]) for c in seen] == [
            ("NVIDIA", "cuda:0", 3),
            (None, None, None),
        ]
        # Still a GPU worker's request with no GPU: its CPU text detection gets a helper of its own.
        seen[1]["detect_boxes"](frames.np.zeros((1, 180, 320), frames.np.uint8))
        assert (pool.calls[-1], pool.gpu_workers[-1]) == ((None, None), True)
        # Measured from the tail the decodes read, with the job's cancel.
        assert readable == [{"path": rec.canonical_path, "ffmpeg": "/usr/lib/jellyfin-ffmpeg/ffmpeg",
                             "from_s": 5100.0, "cancel_check": cancel}]  # fmt: skip
        # Not the GPU's fault: the worker's row shows no CPU fallback, and nothing reruns the file on the CPU.
        assert flagged == []
        assert ctx.store.get_detector_failure(rec.id, Source.CREDITS_TEXT) == cut_short
        assert detector_due.credits_text_failed_here(rec, ctx) is True  # rule 3 stops waiting for its credit text
        assert (
            "Movie (2020).mkv: the GPU read no frames in that part of the file; checking on CPU" in loguru_caplog.text
        )
        assert "couldn't" not in loguru_caplog.text.lower()
        assert f"Credit text can't be read for Movie (2020).mkv: {cut_short}" in loguru_caplog.text

    def test_a_file_cut_short_is_not_read_again_until_it_changes_or_is_forced(self, monkeypatch, pool, ctx):
        rec = self._stored(ctx)
        seen = self._gpu_reads_nothing(monkeypatch, self.READ_NOTHING)
        self._readable(monkeypatch, 1630.4)
        with pytest.raises(DetectorUnavailableError) as first:
            detector.detect_credits_text(rec, ctx=ctx, gpu="NVIDIA", gpu_device_path="cuda:0")
        assert first.value.this_file is True
        assert len(seen) == 2

        # Every later scan: no worker, no decode, the same reason.
        assert detector_due.credits_text_needs_worker(rec, ctx) is False
        with pytest.raises(
            DetectorUnavailableError, match=r"^the file ends before its stated length \(27:10 of"
        ) as cut:
            detector.detect_credits_text(rec, ctx=ctx, gpu="NVIDIA", gpu_device_path="cuda:0")
        assert cut.value.this_file is False
        assert len(seen) == 2

        # A new download of the file is read.
        replaced = ctx.store.upsert_file(
            FileIdentity(rec.canonical_path, rec.size + 1, rec.mtime_ns), duration_ms=rec.duration_ms,
            season_key=None, is_movie=True,
        )  # fmt: skip
        assert detector_due.credits_text_needs_worker(replaced, ctx) is True
        # So is the same file on a forced re-detect.
        ctx.force = True
        assert detector_due.credits_text_needs_worker(rec, ctx) is True

    def test_a_file_cut_short_against_another_length_is_read_again(self, monkeypatch, pool, ctx):
        # #434: older builds took a subtitle track's length as the file's and recorded intact files as cut short.
        rec = self._stored(ctx)
        ctx.store.set_detector_failure(
            rec.id, Source.CREDITS_TEXT, "the file ends before its stated length (52:30 of 59:39 readable)"
        )
        assert detector_due.credits_text_needs_worker(rec, ctx) is True

    def test_a_gpu_that_missed_frames_the_cpu_reads_is_a_gpu_fallback_on_the_workers_row(
        self, monkeypatch, pool, ctx, loguru_caplog
    ):
        rec = self._stored(ctx)
        seen = self._gpu_reads_nothing(monkeypatch, self.READ)
        readable = self._readable(monkeypatch, 1630.4)
        flagged: list[str] = []
        answer = detector.detect_credits_text(rec, ctx=ctx, gpu="NVIDIA", gpu_device_path="cuda:0",
                                              fallback_callback=flagged.append)  # fmt: skip
        assert answer == DetectorAnswer(
            (Candidate(MarkerType.CREDITS, 5_690_500, None, Source.CREDITS_TEXT, credit_roll=True),),
            detector_due.LOOK_BACK_BASIS,
        )
        assert [c["gpu"] for c in seen] == ["NVIDIA", None]
        assert readable == []  # the file has frames there: nothing to measure
        assert flagged == [
            "The GPU read no frames in the end of Movie (2020).mkv, but the CPU did; its credits were read on the CPU"
        ]
        assert ctx.store.get_detector_failure(rec.id, Source.CREDITS_TEXT) is None
        assert (
            "Movie (2020).mkv: the GPU read no frames in that part of the file; checking on CPU" in loguru_caplog.text
        )

    def test_a_gpu_that_reads_the_tail_needs_no_cpu_check(self, monkeypatch, pool, ctx):
        rec = self._stored(ctx)
        seen = self._gpu_reads_nothing(monkeypatch, self.READ_NOTHING, gpu_answer=self.READ)
        readable = self._readable(monkeypatch, 1630.4)
        flagged: list[str] = []
        answer = detector.detect_credits_text(rec, ctx=ctx, gpu="NVIDIA", gpu_device_path="cuda:0",
                                              fallback_callback=flagged.append)  # fmt: skip
        assert answer.candidates == (
            Candidate(MarkerType.CREDITS, 5_690_500, None, Source.CREDITS_TEXT, credit_roll=True),
        )
        assert [c["gpu"] for c in seen] == ["NVIDIA"]
        assert (readable, flagged) == ([], [])

    @pytest.mark.parametrize(
        ("error", "timed_out", "failure"),
        [
            (frames.DecodeTimeoutError("decoding Movie (2020).mkv timed out after 600 s"), True, None),
            (frames.FrameDecodeError("ffmpeg exited 1 decoding Movie (2020).mkv on the CPU"), False, "exited 1"),
            (frames.DecodeCancelledError("cancelled while decoding"), False, None),
        ],
        ids=["timeout", "decode-error", "cancel"],
    )
    def test_the_cpu_check_failing_is_that_failure_not_a_gpu_one(
        self, monkeypatch, pool, ctx, error, timed_out, failure
    ):
        # The CPU's reading after the GPU read nothing is any CPU reading: its timeout holds the file back a day, its
        # decode error is the file's own, a cancel is nothing; none is the GPU's, and nothing reruns the file.
        rec = self._stored(ctx)
        self._gpu_reads_nothing(monkeypatch, self.READ_NOTHING)
        monkeypatch.setattr(detector, "find_credits", self._raising_on_the_cpu(detector.find_credits, error))
        readable = self._readable(monkeypatch, 1630.4)
        flagged: list[str] = []
        with pytest.raises(DetectorUnavailableError):
            detector.detect_credits_text(rec, ctx=ctx, gpu="NVIDIA", gpu_device_path="cuda:0",
                                         fallback_callback=flagged.append)  # fmt: skip
        identity = FileIdentity(rec.canonical_path, rec.size, rec.mtime_ns)
        assert (ctx.store.credits_text_timed_out_at(identity) is not None) is timed_out
        recorded = ctx.store.get_detector_failure(rec.id, Source.CREDITS_TEXT)
        assert recorded is None if failure is None else failure in recorded
        assert (readable, flagged) == ([], [])

    @staticmethod
    def _raising_on_the_cpu(find, error):
        def wrapped(path, **kwargs):
            if kwargs["gpu"] is None:
                raise error
            return find(path, **kwargs)

        return wrapped

    def test_a_cpu_worker_reading_a_file_cut_short_records_it_the_same_way(self, monkeypatch, pool, ctx):
        rec = self._stored(ctx, EPISODE)
        seen = self._gpu_reads_nothing(monkeypatch, self.READ_NOTHING)
        readable = self._readable(monkeypatch, 700.0)
        with pytest.raises(DetectorUnavailableError) as caught:
            detector.detect_credits_text(rec, ctx=ctx, gpu=None, gpu_device_path=None)
        assert [c["gpu"] for c in seen] == [None]  # nothing more to read it on
        assert readable[0]["from_s"] == 870.0  # a 22-minute episode's 450 s tail
        assert str(caught.value) == "the file ends before its stated length (11:40 of 22:00 readable)"
        assert ctx.store.get_detector_failure(rec.id, Source.CREDITS_TEXT) == str(caught.value)

    @pytest.mark.parametrize(
        "readable_s",
        [None, 5_990.0, 5_970.1],
        ids=["can't-tell", "reads-to-the-end", "under-the-margin"],
    )
    def test_a_tail_without_frames_in_a_file_that_isnt_cut_short_is_nothing_found_as_before(
        self, monkeypatch, pool, ctx, readable_s
    ):
        # A VP9 tail whose container flags no keyframe gives no frames on either decoder, and so does a probe that
        # can't answer: "nothing found" is stored, as it always was, and the file isn't read again.
        rec = self._stored(ctx)
        self._gpu_reads_nothing(monkeypatch, self.READ_NOTHING)
        self._readable(monkeypatch, readable_s)
        flagged: list[str] = []
        answer = detector.detect_credits_text(rec, ctx=ctx, gpu="NVIDIA", gpu_device_path="cuda:0",
                                              fallback_callback=flagged.append)  # fmt: skip
        assert answer == DetectorAnswer((), detector_due.LOOK_BACK_BASIS)
        assert flagged == []
        assert ctx.store.get_detector_failure(rec.id, Source.CREDITS_TEXT) is None

    @staticmethod
    def _commands(monkeypatch):
        commands: list[dict] = []

        def run_decode(command, **kwargs):
            commands.append({"command": command, **kwargs})
            kwargs["detect_boxes"](frames.np.zeros((1, 180, 320), frames.np.uint8))
            return []

        monkeypatch.setattr(detector.frames, "run_decode", run_decode)
        return commands

    @pytest.mark.parametrize("pix_fmt_surfaces", [DOWNLOAD, None], ids=["4:2:0-surfaces", "ffmpeg-downloads"])
    def test_the_files_decodes_run_on_the_workers_gpu_with_its_threads(
        self, monkeypatch, pool, ctx, probes, pix_fmt_surfaces
    ):
        # The worker model: a GPU worker decodes on its GPU, every codec included, with its GPU's ffmpeg_threads.
        probes.thinning = frames.KeyframeThinning(None, False, pix_fmt_surfaces)
        commands = self._commands(monkeypatch)
        detector.detect_credits_text(MOVIE, ctx=ctx, gpu="NVIDIA", gpu_device_path="cuda:0", ffmpeg_threads=3)
        hwaccel = ["-hwaccel", "cuda", "-hwaccel_device", "0"]
        if pix_fmt_surfaces:
            hwaccel += ["-hwaccel_output_format", "cuda"]
            video_filter = (
                "hwdownload,format=nv12,setparams=color_trc=bt709,scale=320:180:flags=neighbor,format=nv12,showinfo"
            )
        else:
            video_filter = "setparams=color_trc=bt709,scale=320:180:flags=neighbor,format=nv12,showinfo"
        # The tail's keyframe pass, on the GPU either way.
        (call,) = commands
        assert call["command"] == [
            "/usr/lib/jellyfin-ffmpeg/ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "info",
            "-threads", "3", "-filter_threads", "3", *hwaccel, "-skip_frame", "nokey", "-ss", "5100.000", "-copyts",
            "-i", MOVIE.canonical_path, "-an", "-sn", "-dn", "-fps_mode", "passthrough", "-vf", video_filter,
            "-f", "rawvideo", "-",
        ]  # fmt: skip
        assert call["hw_active"] is True
        # Text detection is not the decode's: it stays on the worker's GPU (its own self-test decides it).
        assert pool.calls == [("NVIDIA", "cuda:0")]

    @pytest.mark.parametrize(
        ("gpu", "gpu_worker", "asks_as_gpu_worker"),
        [
            ("NVIDIA", True, True),
            (None, True, True),  # a GPU worker's CPU rerun after its GPU decode failed
            (None, False, False),  # a CPU worker
            ("NVIDIA", False, True),  # a caller that didn't say: a GPU is a GPU worker's
        ],
        ids=["gpu-worker", "gpu-workers-cpu-rerun", "cpu-worker", "gpu-unsaid"],
    )
    def test_text_detection_is_asked_as_the_workers_own_kind(self, monkeypatch, pool, ctx, gpu, gpu_worker,
                                                             asks_as_gpu_worker):  # fmt: skip
        seen = self._find(monkeypatch, None)
        device = "cuda:0" if gpu else None
        detector.detect_credits_text(MOVIE, ctx=ctx, gpu=gpu, gpu_device_path=device, gpu_worker=gpu_worker)
        seen[0]["detect_boxes"](frames.np.zeros((2, 180, 320), frames.np.uint8))
        assert pool.calls == [(gpu, device)]
        assert pool.gpu_workers == [asks_as_gpu_worker]

    @pytest.mark.parametrize(
        ("gpu", "gpu_worker", "asks_as_gpu_worker"),
        [("NVIDIA", True, True), (None, True, True), (None, False, False)],
        ids=["gpu-worker", "gpu-workers-cpu-rerun", "cpu-worker"],
    )
    def test_the_card_at_the_start_is_read_on_the_workers_own_device_with_its_hooks(
        self, monkeypatch, pool, ctx, gpu, gpu_worker, asks_as_gpu_worker
    ):
        # The recognition model runs where the detection model does: the same routing, the
        # same CPU fallback shown on the worker's row, the same cancel.
        seen = self._find(monkeypatch, None)
        device = "cuda:0" if gpu else None
        shown = lambda reason: None  # noqa: E731 — identity is asserted
        cancel = lambda: False  # noqa: E731 — identity is asserted
        detector.detect_credits_text(MOVIE, ctx=ctx, gpu=gpu, gpu_device_path=device, gpu_worker=gpu_worker,
                                     cancel_check=cancel, fallback_callback=shown)  # fmt: skip
        assert seen[0]["read_text"](frames.np.zeros((1, 720, 1280), frames.np.uint8)) == [["A LINE."]]
        assert pool.calls == [("read", gpu, device)]
        assert pool.gpu_workers == [asks_as_gpu_worker]
        assert pool.hooks == [(shown, cancel)]

    def test_text_detection_reports_a_cpu_fallback_to_the_worker_row_and_stops_waiting_on_a_cancel(
        self, monkeypatch, pool, ctx
    ):
        # The pool calls on_cpu when a GPU worker's request is read on the CPU, and cancel_check ends a wait for a CPU
        # helper: both are the worker's own callbacks.
        seen = self._find(monkeypatch, None)
        shown = lambda reason: None  # noqa: E731 — identity is asserted
        cancel = lambda: False  # noqa: E731 — identity is asserted
        detector.detect_credits_text(
            MOVIE, ctx=ctx, gpu="NVIDIA", gpu_device_path="cuda:0", cancel_check=cancel, fallback_callback=shown
        )
        seen[0]["detect_boxes"](frames.np.zeros((2, 180, 320), frames.np.uint8))
        assert pool.hooks == [(shown, cancel)]

    @pytest.mark.parametrize("scale", [1, 2], ids=["320x180", "640x360"])
    def test_a_cancel_while_text_detection_waits_is_no_answer_and_stores_nothing(
        self, monkeypatch, pool, ctx, probes, scale
    ):
        answers = (TextDetCancelledError("cancelled"),) if scale == 1 else (STORY, TextDetCancelledError("cancelled"))
        monkeypatch.setattr(detector.frames, "decode_rows", Decodes(*answers))
        rec = ctx.store.upsert_file(FileIdentity(MOVIE.canonical_path, MOVIE.size, MOVIE.mtime_ns),
                                    duration_ms=MOVIE.duration_ms, season_key=None, is_movie=True)  # fmt: skip
        with pytest.raises(DetectorUnavailableError, match="^cancelled$") as cancelled:
            detector.detect_credits_text(rec, ctx=ctx, gpu=None, gpu_device_path=None)
        assert cancelled.value.this_file is False  # nothing about the file
        assert ctx.store.get_detector_failure(rec.id, Source.CREDITS_TEXT) is None
        assert ctx.store.credits_text_timed_out_at(FileIdentity(rec.canonical_path, rec.size, rec.mtime_ns)) is None
        assert ctx.store.evidence_version(rec.id, Source.CREDITS_TEXT) is None

    def test_a_cpu_workers_decode_has_ffmpegs_own_thread_count(self, monkeypatch, pool, ctx, probes):
        commands = self._commands(monkeypatch)
        detector.detect_credits_text(MOVIE, ctx=ctx, gpu=None, gpu_device_path=None, ffmpeg_threads=None)
        (call,) = commands
        assert "-threads" not in call["command"] and "-filter_threads" not in call["command"]
        assert call["hw_active"] is False

    @pytest.mark.parametrize(
        ("error", "message", "failed_here"),
        [
            # The file's own: rule 3 stops waiting for credit text on it; it is still read on later runs.
            (frames.FrameDecodeError("ffmpeg exited 1 decoding Movie (2020).mkv on the CPU"), "exited 1", True),
            # The mount's, or the helper's: nothing about the file.
            (frames.ReadStalledError("2 earlier ffprobes are still stuck"), "still stuck", False),
            (frames.DecodeCancelledError("cancelled while decoding"), "cancelled", False),
            (TextDetUnavailableError("Text detection failed: the helper exited"), "Text detection failed", False),
        ],
    )
    def test_other_failures_are_no_answer_this_time_and_only_the_files_own_is_remembered(
        self, monkeypatch, pool, ctx, error, message, failed_here
    ):
        identity = FileIdentity(MOVIE.canonical_path, MOVIE.size, MOVIE.mtime_ns)
        rec = ctx.store.upsert_file(identity, duration_ms=MOVIE.duration_ms, season_key=None, is_movie=True)
        self._find(monkeypatch, error)
        with pytest.raises(DetectorUnavailableError, match=message):
            detector.detect_credits_text(rec, ctx=ctx)
        assert ctx.store.credits_text_timed_out_at(identity) is None
        assert detector_due.credits_text_failed_here(rec, ctx) is failed_here
        assert detector_due.credits_text_needs_worker(rec, ctx) is True  # asked again on the next run either way

        replaced = ctx.store.upsert_file(
            FileIdentity(MOVIE.canonical_path, MOVIE.size + 1, MOVIE.mtime_ns), duration_ms=MOVIE.duration_ms,
            season_key=None, is_movie=True,
        )  # fmt: skip
        assert detector_due.credits_text_failed_here(replaced, ctx) is False

    def test_a_timed_out_640x360_reading_of_a_tail_with_no_answer_waits_a_day(self, monkeypatch, pool, ctx, probes):
        decodes = Decodes(STORY, frames.DecodeTimeoutError("decoding Movie (2020).mkv timed out after 600 s"))
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        with pytest.raises(DetectorUnavailableError, match="timed out after 600 s") as timed_out:
            detector.detect_credits_text(MOVIE, ctx=ctx)
        assert timed_out.value.this_file is True
        assert [call["scale"] for call in decodes.calls] == [1, 2]
        identity = FileIdentity(MOVIE.canonical_path, MOVIE.size, MOVIE.mtime_ns)
        assert ctx.store.credits_text_timed_out_at(identity) == NOW
        assert detector_due.credits_text_needs_worker(MOVIE, ctx) is False  # not decoded again for a day

    def test_a_timed_out_decode_waits_a_day_unless_forced_or_the_file_changes(self, monkeypatch, pool, ctx):
        seen = self._find(monkeypatch, frames.DecodeTimeoutError("decoding Movie (2020).mkv timed out after 600 s"))
        with pytest.raises(DetectorUnavailableError, match="timed out after 600 s"):
            detector.detect_credits_text(MOVIE, ctx=ctx)
        assert (
            ctx.store.credits_text_timed_out_at(FileIdentity(MOVIE.canonical_path, MOVIE.size, MOVIE.mtime_ns)) == NOW
        )
        # A second path that timed out around the same time: recording MOVIE's next timeout must not sweep it away
        # (``forget_before`` is what the SUT controls here — passing ``now`` instead of ``now - TIMEOUT_RETRY`` would
        # delete every other path's still-live entry on every new timeout).
        other = FileIdentity("/media/movies/Other (2019)/Other (2019).mkv", 200, 2)
        ctx.store.record_credits_text_timeout(other, NOW, forget_before=NOW - detector_due.TIMEOUT_RETRY)
        ctx.clock.now = NOW + timedelta(hours=23)
        with pytest.raises(DetectorUnavailableError, match="less than a day ago"):
            detector.detect_credits_text(MOVIE, ctx=ctx)
        assert len(seen) == 1  # not decoded again
        changed = FileRecord(
            MOVIE.id, MOVIE.canonical_path, MOVIE.size + 1, MOVIE.mtime_ns, MOVIE.duration_ms, None, True
        )
        for rec, force in ((changed, False), (MOVIE, True)):
            ctx.force = force
            with pytest.raises(DetectorUnavailableError, match="timed out after"):
                detector.detect_credits_text(rec, ctx=ctx)
        assert len(seen) == 3  # each timed out again, so the latest entry is from 23 h
        assert ctx.store.credits_text_timed_out_at(other) == NOW  # the other path's entry survived
        ctx.force, ctx.clock.now = False, NOW + timedelta(hours=23) + timedelta(days=1, minutes=1)
        with pytest.raises(DetectorUnavailableError, match="timed out after"):
            detector.detect_credits_text(MOVIE, ctx=ctx)
        assert len(seen) == 4

    def test_a_later_step_before_the_tail_that_runs_out_of_time_waits_a_day_and_stores_nothing(
        self, monkeypatch, pool, ctx, probes
    ):
        # The real find_credits on a 44 min episode whose roll fills the tail and the first step; the second step
        # stalls. A stored "nothing found" would never be asked again; a timeout is, the next day.
        rec = FileRecord(8, EPISODE.canonical_path, 100, 1, LONG_EPISODE_S * 1000, EPISODE.season_key, False)
        monkeypatch.setattr(detector.frames, "decode_rows", FileDecodes(1990.0, timeouts=(1950.0,)))
        with pytest.raises(DetectorUnavailableError, match="timed out"):
            detector.detect_credits_text(rec, ctx=ctx)
        identity = FileIdentity(rec.canonical_path, rec.size, rec.mtime_ns)
        assert ctx.store.credits_text_timed_out_at(identity) == NOW

    def test_a_cancel_between_steps_before_the_tail_is_a_cancel_not_a_timeout(self, monkeypatch, pool, ctx, probes):
        # The job is cancelled while the first step decodes, and by the time the second would start the look-back's
        # time is up too. The cancel is what happened: nothing is recorded, and the file isn't kept back for a day.
        monkeypatch.setattr(detector_start, "LOOK_BACK_TIMEOUT_S", 0.0)
        rec = FileRecord(8, EPISODE.canonical_path, 100, 1, LONG_EPISODE_S * 1000, EPISODE.season_key, False)
        decodes = FileDecodes(1990.0)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        with pytest.raises(DetectorUnavailableError, match="cancelled"):
            detector.detect_credits_text(rec, ctx=ctx, cancel_check=lambda: len(decodes.calls) >= 2)
        assert decodes.windows() == [(2190.0, None), (2070.0, 120.0)]
        identity = FileIdentity(rec.canonical_path, rec.size, rec.mtime_ns)
        assert ctx.store.credits_text_timed_out_at(identity) is None

    def test_a_start_time_probe_that_times_out_waits_a_day_like_a_decode(self, monkeypatch, pool, ctx):
        # The real find_credits: only ffprobe is replaced, stalled on a mount.
        def stalled(path, **kwargs):
            raise ProbeTimeoutError(f"ffprobe failed for {path}: TimeoutExpired")

        monkeypatch.setattr(frames, "probe_media", stalled)
        monkeypatch.setattr(frames, "decode_rows", lambda path, **kwargs: pytest.fail("decoded anyway"))
        with pytest.raises(DetectorUnavailableError, match="reading the start time of Movie \\(2020\\).mkv timed out"):
            detector.detect_credits_text(MOVIE, ctx=ctx)
        identity = FileIdentity(MOVIE.canonical_path, MOVIE.size, MOVIE.mtime_ns)
        assert ctx.store.credits_text_timed_out_at(identity) == NOW
        assert detector_due.credits_text_needs_worker(MOVIE, ctx) is False  # settled on the checking thread for a day

    def test_a_packet_probe_that_times_out_waits_a_day_like_a_decode(self, monkeypatch, pool, ctx):
        # The real find_credits and intra-only check: the start time is read, then ffprobe stalls on the packets.
        def packets_stalled(path, **kwargs):
            raise ProbeTimeoutError(f"ffprobe failed for {path}: TimeoutExpired")

        monkeypatch.setattr(frames, "probe_media", lambda path, **kwargs: MediaProbe(6_000_000, ()))
        monkeypatch.setattr(frames, "video_packets", packets_stalled)
        monkeypatch.setattr(frames, "decode_rows", lambda path, **kwargs: pytest.fail("decoded anyway"))
        with pytest.raises(
            DetectorUnavailableError, match="reading the video packets of Movie \\(2020\\).mkv timed out"
        ):
            detector.detect_credits_text(MOVIE, ctx=ctx)
        identity = FileIdentity(MOVIE.canonical_path, MOVIE.size, MOVIE.mtime_ns)
        assert ctx.store.credits_text_timed_out_at(identity) == NOW
        assert detector_due.credits_text_needs_worker(MOVIE, ctx) is False

    def test_a_packet_probe_not_started_for_earlier_stuck_ones_records_nothing(self, monkeypatch, pool, ctx):
        # The mount's fault, not this file's: no answer this run, and the file isn't left alone for a day.
        def gated(path, **kwargs):
            raise ProbeStalledError(f"Not reading {path}: 2 earlier ffprobes are still stuck reading their files")

        monkeypatch.setattr(frames, "probe_media", lambda path, **kwargs: MediaProbe(6_000_000, ()))
        monkeypatch.setattr(frames, "video_packets", gated)
        monkeypatch.setattr(frames, "decode_rows", lambda path, **kwargs: pytest.fail("decoded anyway"))
        identity = FileIdentity(MOVIE.canonical_path, MOVIE.size, MOVIE.mtime_ns)
        rec = ctx.store.upsert_file(identity, duration_ms=MOVIE.duration_ms, season_key=None, is_movie=True)
        with pytest.raises(DetectorUnavailableError, match="could not read the video packets of Movie \\(2020\\).mkv"):
            detector.detect_credits_text(rec, ctx=ctx)
        assert ctx.store.credits_text_timed_out_at(identity) is None
        assert detector_due.credits_text_failed_here(rec, ctx) is False

    @staticmethod
    def _with_chapter(ctx, chapter_ms):
        identity = FileIdentity(MOVIE.canonical_path, MOVIE.size, MOVIE.mtime_ns)
        rec = ctx.store.upsert_file(identity, duration_ms=MOVIE.duration_ms, season_key=None, is_movie=True)
        chapters = [Candidate(MarkerType.CREDITS, chapter_ms, None, Source.CHAPTERS, 1.0, "End Credits")]
        ctx.store.replace_evidence(rec.id, Source.CHAPTERS, chapters, version=1)
        return rec

    @pytest.mark.parametrize(
        ("rows", "moves"),
        [
            # Text on every keyframe from the roll's start to the chapter: the chapter sits inside the roll.
            (tuple((float(t), 2, 120.0, ((40, 20, 280, 44),) * 2) for t in range(5_580, 5_652, 4)), True),
            # Nothing on screen between the two: the roll the roll rule found is no part of the chapter's.
            ((), False),
        ],
        ids=["inside-the-roll", "cut-off"],
    )
    def test_a_file_with_a_credits_chapter_is_read_against_it(self, monkeypatch, pool, ctx, rows, moves):
        rec = self._with_chapter(ctx, 5_650_000)

        def find(path, **kwargs):
            return detector_reads.CreditsTextResult(5_580.0, None, rows, (), ())

        monkeypatch.setattr(detector, "find_credits", find)
        answer = detector.detect_credits_text(rec, ctx=ctx)
        assert answer == DetectorAnswer(
            (
                Candidate(
                    MarkerType.CREDITS,
                    5_580_000,
                    None,
                    Source.CREDITS_TEXT,
                    1.0,
                    chapter_hint(5_650_000, moves=moves),
                    credit_roll=True,
                ),
            ),  # fmt: skip
            "steps back to the earliest kept start; credits chapter at 5650000 ms",
        )

    def test_a_chapter_on_the_story_is_moved_to_the_first_text_after_it(self, monkeypatch, pool, ctx):
        # lit footage without text after the chapter, then text the roll rule reads only in pieces before its own
        # start (a crawl over a rooftop band). The answer keeps the roll rule's start; the label
        # says where the chapter moves.
        rec = self._with_chapter(ctx, 5_650_000)
        story = tuple((float(t), 0, 120.0, ()) for t in range(5_650, 5_692, 4))
        crawl = tuple((float(t), 1, 120.0, ((200, 150, 270, 160),)) for t in range(5_694, 5_780, 8))
        monkeypatch.setattr(
            detector,
            "find_credits",
            lambda path, **kwargs: detector_reads.CreditsTextResult(5_780.0, None, story + crawl, (), ()),
        )
        answer = detector.detect_credits_text(rec, ctx=ctx)
        assert answer.candidates == (
            Candidate(
                MarkerType.CREDITS, 5_780_000, None, Source.CREDITS_TEXT, 1.0,
                chapter_hint(5_650_000, moves=True, to_ms=5_694_000), credit_roll=True,
            ),
        )  # fmt: skip

    def test_a_chapter_where_people_talk_to_the_end_is_answered_as_story(self, monkeypatch, pool, ctx):
        rec = self._with_chapter(ctx, 5_650_000)
        monkeypatch.setattr(
            detector,
            "find_credits",
            lambda path, **kwargs: detector_reads.CreditsTextResult(
                None, None, (), (), (), story_spans=((5_652.0, rec.duration_ms / 1000),)
            ),
        )
        assert detector.detect_credits_text(rec, ctx=ctx) == DetectorAnswer(
            (chapter_over_story(5_650_000, rec.duration_ms),),
            "steps back to the earliest kept start; credits chapter at 5650000 ms",
        )

    def test_a_chapter_on_dropped_credits_is_story_beside_an_earlier_section(self, monkeypatch, pool, ctx):
        # The roll went; the earlier section stands in for it, and no label of its own may keep the chapter.
        rec = self._with_chapter(ctx, 5_650_000)
        monkeypatch.setattr(
            detector,
            "find_credits",
            lambda path, **kwargs: detector_reads.CreditsTextResult(
                5_580.0, 5_600.0, (), (), (), sections=(detector_reads.Section(5_580.0, 5_600.0, ("casting",)),),
                story_spans=((5_652.0, rec.duration_ms / 1000),),
            ),
        )  # fmt: skip
        earlier = Candidate(
            MarkerType.CREDITS, 5_580_000, 5_600_000, Source.CREDITS_TEXT, origin="casting", credit_roll=True
        )
        assert detector.detect_credits_text(rec, ctx=ctx).candidates == (
            earlier,
            chapter_over_story(5_650_000, rec.duration_ms),
        )

    @pytest.mark.parametrize(
        ("stored_basis", "chapters_off", "due"),
        [
            ("steps back to the earliest kept start; credits chapter at 5650000 ms", False, False),
            ("steps back to the earliest kept start; credits chapter at 5600000 ms", False, True),
            ("steps back to the earliest kept start; credits chapter at 5650000 ms", True, False),
        ],
        ids=["same-chapter", "other-chapter", "chapters-off"],
    )
    def test_a_chapter_on_story_is_asked_again_as_nothing_found_is(
        self, monkeypatch, ctx, stored_basis, chapters_off, due
    ):
        rec = self._with_chapter(ctx, 5_650_000)
        ctx.settings.off = {"chapters"} if chapters_off else set()
        ctx.store.replace_detector_answer(
            rec.id,
            {Source.CREDITS_TEXT: [chapter_over_story(5_650_000, rec.duration_ms)]},
            version=detector_due.CREDITS_TEXT_VERSION,
            run=(Source.CREDITS_TEXT, stored_basis),
        )
        assert detector_due.credits_text_due(rec, ctx) is due
        # An online start that arrives later is read once, as for any other file without credits.
        monkeypatch.setattr(detector_due, "online_credits_starts_ms", lambda rec, ctx: (5_600_000,))
        assert detector_due.credits_text_due(rec, ctx)

    def test_with_chapters_off_the_answer_is_read_without_one(self, monkeypatch, pool, ctx):
        rec = self._with_chapter(ctx, 5_650_000)
        ctx.settings.off = {"chapters"}
        monkeypatch.setattr(
            detector, "find_credits", lambda path, **kwargs: detector_reads.CreditsTextResult(5580.0, None, (), (), ())
        )
        assert detector.detect_credits_text(rec, ctx=ctx) == DetectorAnswer(
            (Candidate(MarkerType.CREDITS, 5_580_000, None, Source.CREDITS_TEXT, credit_roll=True),),
            "steps back to the earliest kept start",
        )

    @pytest.mark.parametrize(
        ("stored_basis", "chapters_off", "due"),
        [
            ("steps back to the earliest kept start; credits chapter at 5650000 ms", False, False),
            ("steps back to the earliest kept start; credits chapter at 5600000 ms", False, True),  # another chapter
            ("steps back to the earliest kept start", False, True),  # read before the chapter was there
            # Chapters off now: the label moves nothing and the start is the same, so no decode for it (nor again
            # when chapters come back on with this chapter).
            ("steps back to the earliest kept start; credits chapter at 5650000 ms", True, False),
            ("steps back to the earliest kept start", True, False),
        ],
        ids=["same-chapter", "other-chapter", "no-chapter-then", "chapters-off", "off-and-read-without"],
    )
    def test_a_found_start_is_due_again_when_the_chapter_it_was_read_against_changes(
        self, ctx, stored_basis, chapters_off, due
    ):
        rec = self._with_chapter(ctx, 5_650_000)
        ctx.settings.off = {"chapters"} if chapters_off else set()
        ctx.store.replace_detector_answer(
            rec.id,
            {Source.CREDITS_TEXT: [Candidate(MarkerType.CREDITS, 5_580_000, None, Source.CREDITS_TEXT)]},
            version=detector_due.CREDITS_TEXT_VERSION,
            run=(Source.CREDITS_TEXT, stored_basis),
        )
        assert detector_due.credits_text_due(rec, ctx) is due

    def test_an_unknown_duration_is_no_answer(self, pool, ctx):
        rec = FileRecord(9, "/m/x.mkv", 1, 1, None, None, True)
        with pytest.raises(DetectorUnavailableError, match="duration"):
            detector.detect_credits_text(rec, ctx=ctx)


class TestDetectOnANode:
    """A remote worker reads the credits on its node: the same answer, the node's CPU notes shown here."""

    def _remote(self, monkeypatch, answer):
        from media_preview_generator.nodes import remote_ops
        from media_preview_generator.nodes.server.ops import _jsonable

        calls: list[tuple] = []

        def run_on_node(op, app_path, params, **kwargs):
            calls.append((op, app_path, params, kwargs["gpu"]))
            if isinstance(answer, BaseException):
                raise answer
            kwargs["progress_callback"]({"percent": 0.0, "phase": "Reading credits…", "fallbacks": ["on the CPU"]})
            return {"result": _jsonable(answer)}

        monkeypatch.setattr(remote_ops, "run_on_node", run_on_node)
        return calls

    def test_the_node_runs_find_credits_and_the_answer_is_the_local_one(self, monkeypatch, pool, ctx):
        from media_preview_generator.nodes import protocol
        from media_preview_generator.nodes.executor import Placement, placed_on

        result = detector_reads.CreditsTextResult(5690.4996, None, ((5690.0, 2, 12.0, CARDS),), (), ())
        calls = self._remote(monkeypatch, result)
        monkeypatch.setattr(detector, "find_credits", lambda *a, **k: pytest.fail("ran locally"))
        phases, notes = [], []
        with placed_on(Placement("n1", "NAS")):
            answer = detector.detect_credits_text(
                MOVIE,
                ctx=ctx,
                gpu="NVIDIA",
                gpu_device_path="cuda:0",
                ffmpeg_threads=3,
                phase_callback=phases.append,
                fallback_callback=notes.append,
            )
        assert answer == DetectorAnswer(
            (Candidate(MarkerType.CREDITS, 5_690_500, None, Source.CREDITS_TEXT, credit_roll=True),),
            "steps back to the earliest kept start",
        )
        ((op, path, params, gpu),) = calls
        assert (op, path, gpu) == (protocol.OP_CREDITS_FIND, MOVIE.canonical_path, ("NVIDIA", "cuda:0"))
        assert params == {
            "duration_ms": 6_000_000,
            "is_episode": False,
            "tail_s": 900.0,
            "earliest_start_s": 5100.0,
            "ffmpeg_threads": 3,
            "gpu_worker": True,
            "read_text": True,
            "progress": False,
        }
        assert phases == ["Reading credits…"] and notes == ["on the CPU"]
        assert pool.calls == []  # the node's own text detection, not this app's

    def test_a_gpu_decode_failure_on_the_node_reruns_the_file_on_the_cpu(self, monkeypatch, pool, ctx):
        from media_preview_generator.nodes.executor import NodeTaskError, Placement, placed_on

        failed = NodeTaskError("gpu_failed", "cuda died", error_type="GpuDecodeError", extra={"stderr_tail": ["x"]})
        self._remote(monkeypatch, failed)
        with placed_on(Placement("n1", "NAS")), pytest.raises(CodecNotSupportedError, match="cuda died"):
            detector.detect_credits_text(MOVIE, ctx=ctx, gpu="NVIDIA", gpu_device_path="cuda:0")

    def test_a_node_drop_is_no_answer_of_the_file(self, monkeypatch, pool, ctx):
        from media_preview_generator.nodes.executor import NodeUnavailableError, Placement, placed_on

        self._remote(monkeypatch, NodeUnavailableError("n1", "NAS", "NAS stopped answering"))
        with placed_on(Placement("n1", "NAS")), pytest.raises(NodeUnavailableError):
            detector.detect_credits_text(MOVIE, ctx=ctx)
        assert ctx.store.get_detector_failure(MOVIE.id, Source.CREDITS_TEXT) is None


def test_spec_carries_the_version_and_asks_whether_a_worker_is_needed():
    spec = detector.credits_text_spec()
    assert (spec.source, spec.types, spec.version) == (
        Source.CREDITS_TEXT,
        frozenset({MarkerType.CREDITS}),
        detector_due.CREDITS_TEXT_VERSION,
    )
    assert (spec.stored_sources, spec.due, spec.needs_worker) == (
        frozenset({Source.CREDITS_TEXT}),
        detector_due.credits_text_due,
        detector_due.credits_text_needs_worker,
    )


class TestNeedsWorker:
    """A file the detector would give up on at once is answered on the checking thread: a worker (one by default) is
    held only for a real decode, not for a day of ``DetectorUnavailableError`` after a timeout."""

    def _timed_out(self, ctx, rec, at):
        ctx.store.record_credits_text_timeout(
            FileIdentity(rec.canonical_path, rec.size, rec.mtime_ns), at, forget_before=at - detector_due.TIMEOUT_RETRY
        )

    @pytest.mark.parametrize(
        ("duration_ms", "timed_out_ago", "force", "expected"),
        [
            (6_000_000, None, False, True),  # never timed out: decode on a worker
            (None, None, False, False),  # no duration: gives up at once
            (6_000_000, timedelta(hours=23), False, False),  # timed out lately: gives up at once
            (6_000_000, timedelta(hours=23), True, True),  # a forced re-detect decodes again
            (6_000_000, timedelta(days=1), False, True),  # a day on, it is decoded again
        ],
        ids=["fresh", "no-duration", "timed-out-lately", "forced", "a-day-later"],
    )
    def test_only_a_file_that_will_be_decoded_takes_a_worker(self, ctx, duration_ms, timed_out_ago, force, expected):
        rec = FileRecord(MOVIE.id, MOVIE.canonical_path, MOVIE.size, MOVIE.mtime_ns, duration_ms, None, True)
        if timed_out_ago is not None:
            self._timed_out(ctx, rec, NOW - timed_out_ago)
        ctx.force = force
        assert detector_due.credits_text_needs_worker(rec, ctx) is expected

    def test_another_identity_of_the_path_still_takes_a_worker(self, ctx):
        self._timed_out(ctx, MOVIE, NOW - timedelta(hours=1))
        replaced = FileRecord(MOVIE.id, MOVIE.canonical_path, MOVIE.size + 1, 2, MOVIE.duration_ms, None, True)
        assert detector_due.credits_text_needs_worker(replaced, ctx) is True


class TestCheckStage:
    """The pipeline's check stage with the real spec: the hand-off decision is ``needs_worker``'s."""

    def _ctx(self, store, media, *, force=False):
        return pipeline_helpers._ctx(
            store,
            pipeline_helpers._registry(media, ServerType.PLEX),
            settings_raw={
                "detect": {"intro": False, "credits": True},
                "sources": [{"id": "credits_text", "enabled": True}],
            },
            detectors=(detector.credits_text_spec(),),
            force=force,
        )

    def _time_out(self, store, media, ctx):
        st = os.stat(media)
        at = ctx.now() - timedelta(hours=1)
        store.record_credits_text_timeout(
            FileIdentity(media, st.st_size, st.st_mtime_ns), at, forget_before=at - detector_due.TIMEOUT_RETRY
        )

    def test_a_file_that_timed_out_lately_is_settled_without_a_worker(self, store, media, monkeypatch):
        decoded: list[str] = []
        monkeypatch.setattr(detector, "find_credits", lambda path, **kwargs: decoded.append(path))
        ctx = self._ctx(store, media)
        self._time_out(store, media, ctx)
        out, _ = pipeline_helpers._run(ctx, media, {"plex-1": ready_publisher()}, stage="check")
        assert out is not None  # None would hand the file to a worker only to give up there
        assert decoded == []

    def test_the_hand_off_and_the_detector_read_one_verdict(self, store, media, monkeypatch):
        # The day after a timeout can end between the hand-off check and the detector's own guard. Read twice, the
        # second read would say "decode" on the checking thread; the verdict is read once per run of the file.
        answers = iter([True, False])
        monkeypatch.setattr(detector_due, "_timed_out_lately", lambda rec, ctx: next(answers))
        monkeypatch.setattr(detector, "find_credits", lambda path, **kwargs: pytest.fail("decoded on the check thread"))
        out, _ = pipeline_helpers._run(self._ctx(store, media), media, {"plex-1": ready_publisher()}, stage="check")
        assert out is not None

    def test_a_forced_run_of_it_still_goes_to_a_worker(self, store, media, monkeypatch):
        monkeypatch.setattr(detector, "find_credits", lambda path, **kwargs: pytest.fail("decoded on the check thread"))
        ctx = self._ctx(store, media, force=True)
        self._time_out(store, media, ctx)
        out, _ = pipeline_helpers._run(ctx, media, {"plex-1": ready_publisher()}, stage="check")
        assert out is None


class TestCutShortReason:
    """The stored reason carries where the file ends, so a later run clamps markers without reading the file."""

    def test_the_reason_round_trips_to_the_end_it_names(self):
        reason = detector_due.cut_short_reason(1630.4, 6_000_000)
        assert reason == "the file ends before its stated length (27:10 of 1:40:00 readable)"
        assert detector_due.readable_end_from_reason(reason, 6_000_000) == 1_630_000

    def test_an_hour_long_end_round_trips(self):
        reason = detector_due.cut_short_reason(3725.0, 7_200_000)
        assert detector_due.readable_end_from_reason(reason, 7_200_000) == 3_725_000

    def test_a_reason_measured_against_another_length_gives_no_end(self):
        reason = detector_due.cut_short_reason(1630.4, 6_000_000)
        assert detector_due.readable_end_from_reason(reason, 6_100_000) is None

    @pytest.mark.parametrize(
        "failure",
        [None, "", "the GPU read no frames", "reading the file timed out", "the file ends before its stated length"],
    )
    def test_anything_but_a_cut_short_reason_gives_no_end(self, failure):
        assert detector_due.readable_end_from_reason(failure, 6_000_000) is None
