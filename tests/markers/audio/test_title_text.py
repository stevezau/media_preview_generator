"""A short opening's frames read for the show's name: the decode, what counts as the name, and what season audio does
with the answer."""

from __future__ import annotations

import os
import zlib
from unittest.mock import MagicMock

import numpy as np
import pytest

from media_preview_generator.markers.audio import season, title_text
from media_preview_generator.markers.credits import frames, textdet_helper
from media_preview_generator.markers.decide import (
    NAME_SHOWN_REASON,
    UNCONFIRMED_OPENING_REASON,
    DecisionStatus,
)
from media_preview_generator.markers.models import Candidate, MarkerType, Source
from media_preview_generator.nodes import remote_ops
from media_preview_generator.nodes.executor import Placement, placed_on
from media_preview_generator.servers.base import ServerType
from tests.markers.audio.helpers import N_POINTS, SEASON_RAW, Audio, Plant, noise, season_spec
from tests.markers.fakes import ready_publisher
from tests.markers.pipeline_helpers import _ctx, _registry, _run

PATH = "/tv/Top Gear (2002) {tvdb-1}/Season 32/Top Gear (2002) - S32E03 - Episode 3.mkv"


class TestReadOpening:
    def _read(self, monkeypatch, fail_on=(), **kwargs):
        calls = []

        def decode_rows(path, *, detect_boxes, gpu, **options):
            calls.append({"path": path, "gpu": gpu, **options})
            assert detect_boxes(np.zeros((2, 360, 640), dtype=np.uint8)) == [(), ()]
            if gpu in fail_on:
                raise frames.GpuDecodeError("no NVDEC")

        monkeypatch.setattr(frames, "decode_rows", decode_rows)
        words = title_text.read_opening(
            PATH, 14.5, ffmpeg="/ff", read_text=lambda planes: [["Top Gear"]] * len(planes), **kwargs
        )
        return words, calls

    def test_the_opening_and_2_s_past_it_are_read_twice_a_second(self, monkeypatch):
        words, (call,) = self._read(monkeypatch, gpu="NVIDIA", gpu_device_path="cuda:0", ffmpeg_threads=3)
        assert words == [["Top Gear"]] * 2
        assert (call["path"], call["ffmpeg"], call["start_s"], call["length_s"]) == (PATH, "/ff", 0.0, 16.5)
        assert (call["fps"], call["scale"], call["keyframes_only"]) == (2, 2, False)
        assert (call["gpu"], call["gpu_device_path"], call["ffmpeg_threads"]) == ("NVIDIA", "cuda:0", 3)

    def test_a_failed_gpu_decode_is_read_again_on_the_cpu(self, monkeypatch):
        told = []
        words, calls = self._read(
            monkeypatch, ("NVIDIA",), gpu="NVIDIA", gpu_device_path="cuda:0", ffmpeg_threads=3,
            fallback_callback=told.append,
        )  # fmt: skip
        assert [(c["gpu"], c["gpu_device_path"], c["ffmpeg_threads"]) for c in calls] == [
            ("NVIDIA", "cuda:0", 3),
            (None, None, None),
        ]
        assert words == [["Top Gear"]] * 2  # not the failed decode's frames as well
        assert len(told) == 1 and "no NVDEC" in told[0]

    def test_a_cpu_worker_has_nothing_to_fall_back_to(self, monkeypatch):
        with pytest.raises(frames.GpuDecodeError):
            self._read(monkeypatch, (None,), gpu=None, gpu_device_path=None)


class TestShowsName:
    @pytest.mark.parametrize(
        ("words", "shown"),
        [
            ([[], ["TOP", "GEAR"]], True),
            ([["Top Gear"], ["BBC"]], True),
            ([["BBC", "Top Gear"]], False),  # a channel's promo
            ([["TOP"], ["GEAR"]], False),  # never whole on one frame
            ([["NETFLIX"], ["A NETFLIX SERIES"]], False),
            ([], False),
        ],
    )
    def test_a_frame_must_show_the_name_and_nothing_else(self, words, shown):
        assert title_text.shows_name(words, PATH) is shown

    def test_the_original_language_title_counts(self):
        assert (
            title_text.shows_name([["LA CASA", "DE PAPEL"]], "/tv/Money Heist/Season 01/Money Heist - S01E01.mkv")
            is False
        )
        assert title_text.shows_name(
            [["LA CASA", "DE PAPEL"]], "/tv/Money Heist/Season 01/Money Heist - S01E01.mkv", "La casa de papel"
        )  # fmt: skip


def _points(length_s: float):
    def points(path: str) -> np.ndarray:
        body = noise(zlib.crc32(os.path.basename(path).encode()), N_POINTS)
        Plant(77, 0.0, length_s).into(body, 0)
        return body

    return points


@pytest.fixture
def episodes(tmp_path):
    folder = tmp_path / "media" / "tv" / "Top Gear (2002) {tvdb-1}" / "Season 32"
    folder.mkdir(parents=True)
    paths = [folder / f"Top Gear (2002) - S32E{e:02d}.mkv" for e in range(1, 5)]
    for size, path in enumerate(paths, 100):
        path.write_bytes(b"x" * size)
    return [str(path) for path in paths]


def _context(store, path, **kwargs):
    return _ctx(store, _registry(path, ServerType.PLEX), detectors=(season_spec(),), settings_raw=SEASON_RAW, **kwargs)


def _publish(store, path, **kwargs):
    _run(_context(store, path, **kwargs), path, {"plex-1": ready_publisher()}, stage="process")
    decision = store.get_decisions(store.get_file(path).id)[MarkerType.INTRO]
    return decision.status is DecisionStatus.DECIDED, decision.reason


def _opening(store, path) -> Candidate:
    (found,) = store.get_evidence(store.get_file(path).id)
    assert found.source is Source.SEASON_AUDIO
    return found


NAME, LOGO = (lambda _path: [[], ["TOP GEAR"]]), (lambda _path: [["BBC"], []])


class TestTheDetector:
    @pytest.mark.parametrize(
        ("words", "shown", "reason"), [(NAME, True, NAME_SHOWN_REASON), (LOGO, False, UNCONFIRMED_OPENING_REASON)]
    )
    def test_a_short_opening_counts_when_it_shows_the_shows_name(self, store, episodes, words, shown, reason):
        with Audio(points=_points(14.0), words=words) as audio:
            decided, why = _publish(store, episodes[0])
        assert decided is shown and why.startswith(reason)
        assert _opening(store, episodes[0]).shows_name is shown
        ((path, end_s, _how),) = audio.read
        assert path == episodes[0] and end_s == pytest.approx(14.0, abs=0.3)

    def test_an_opening_long_enough_to_count_alone_isnt_read(self, store, episodes):
        with Audio(points=_points(24.0), words=LOGO) as audio:
            assert _publish(store, episodes[0]) == (True, "single source (season_audio)")
        assert audio.read == [] and _opening(store, episodes[0]).shows_name is None

    @pytest.mark.parametrize(("force", "reads"), [(False, 1), (True, 2)])
    @pytest.mark.parametrize("words", [NAME, LOGO])
    def test_its_frames_are_read_once_but_for_a_re_detect(self, store, episodes, words, force, reads):
        with Audio(points=_points(14.0), words=words) as audio:
            first = _publish(store, episodes[0])
            store.get_file(episodes[0])
            season.detect_season_audio(store.get_file(episodes[0]), ctx=_context(store, episodes[0], force=force))
            assert _publish(store, episodes[0]) == first
        assert len(audio.read) == reads

    @pytest.mark.parametrize(
        "error", [frames.DecodeTimeoutError("timed out"), textdet_helper.TextDetUnavailableError("no helper")]
    )
    def test_frames_that_cant_be_read_leave_it_unconfirmed_and_are_read_the_next_time(self, store, episodes, error):
        def unreadable(_path):
            raise error

        rec_ctx = lambda: (store.get_file(episodes[0]), _context(store, episodes[0]))  # noqa: E731
        with Audio(points=_points(14.0), words=unreadable) as audio:
            decided, why = _publish(store, episodes[0])
            assert not decided and why == UNCONFIRMED_OPENING_REASON
            assert _opening(store, episodes[0]).shows_name is None
            assert season.season_audio_needs_worker(*rec_ctx()) is True
            audio.words = NAME
            assert season.detect_season_audio(rec_ctx()[0], ctx=rec_ctx()[1]).candidates[0].shows_name is True

    def test_reading_frames_is_a_workers_job(self, store, episodes):
        with Audio(points=_points(14.0), words=LOGO):
            _publish(store, episodes[0])  # fingerprints the season
            _publish(store, episodes[1])
            rec = store.get_file(episodes[1])
            assert season.season_audio_needs_worker(rec, _context(store, episodes[1])) is False  # read already
            store.replace_evidence(rec.id, Source.SEASON_AUDIO, [_opening(store, episodes[1])], version=1)
            assert season.season_audio_needs_worker(rec, _context(store, episodes[1])) is True

    def test_a_cancelled_read_stores_no_answer(self, store, episodes):
        def cancelled(_path):
            raise frames.DecodeCancelledError("cancelled")

        with Audio(points=_points(14.0), words=cancelled):
            _run(_context(store, episodes[0]), episodes[0], {"plex-1": ready_publisher()}, stage="process")
        assert store.get_detector_run(store.get_file(episodes[0]).id, Source.SEASON_AUDIO) is None

    def test_the_workers_device_reaches_the_decode_and_the_text_detection(self, store, episodes, monkeypatch):
        pool = MagicMock()
        monkeypatch.setattr(textdet_helper, "get_textdet_pool", lambda: pool)
        with Audio(points=_points(14.0), words=NAME) as audio:
            _publish(store, episodes[0])
            audio.read.clear()
            season.detect_season_audio(
                store.get_file(episodes[0]), ctx=_context(store, episodes[0], force=True), gpu="INTEL",
                gpu_device_path="/dev/dri/renderD128", gpu_worker=True, ffmpeg_threads=3,
            )  # fmt: skip
            ((_path, _end_s, how),) = audio.read
            how["read_text"]("planes")
        assert (how["gpu"], how["gpu_device_path"], how["ffmpeg_threads"]) == ("INTEL", "/dev/dri/renderD128", 3)
        (asked,) = pool.read_text.call_args_list
        assert asked.args == ("planes",)
        assert (asked.kwargs["gpu"], asked.kwargs["gpu_worker"]) == ("INTEL", True)

    def test_a_remote_worker_reads_on_its_node(self, store, episodes, monkeypatch):
        asked = []
        monkeypatch.setattr(
            remote_ops, "read_opening", lambda path, end_s, **how: asked.append((path, how["gpu_worker"])) or [["Top Gear"]]
        )  # fmt: skip
        monkeypatch.setattr(remote_ops, "compute_fingerprint", lambda path, *_a, **_k: _points(14.0)(path))
        rec = self._stored(store, episodes)
        ctx = _context(store, episodes[0], force=True)
        with Audio(points=_points(14.0)) as audio, placed_on(Placement("n1", "NAS")):
            answer = season.detect_season_audio(rec, ctx=ctx)
        assert answer.candidates[0].shows_name is True
        assert asked == [(episodes[0], False)] and audio.read == []

    @staticmethod
    def _stored(store, episodes):
        with Audio(points=_points(14.0)):
            _publish(store, episodes[0])
        return store.get_file(episodes[0])
