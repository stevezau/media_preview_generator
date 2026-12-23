"""A short opening's frames read for the show's name: the decode, what counts as the name, and what season audio does
with the answer."""

from __future__ import annotations

import contextlib
import os
import zlib
from datetime import UTC, datetime, timedelta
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
        self.pool = MagicMock()
        self.pool.read_text.side_effect = lambda planes, **_how: [["Top Gear"]] * len(planes)
        monkeypatch.setattr(textdet_helper, "get_textdet_pool", lambda: self.pool)
        words = title_text.read_opening(PATH, 14.5, ffmpeg="/ff", **{"gpu_worker": kwargs["gpu"] is not None, **kwargs})
        return words, calls

    def test_the_opening_and_2_s_past_it_are_read_twice_a_second(self, monkeypatch):
        words, (call,) = self._read(monkeypatch, gpu="NVIDIA", gpu_device_path="cuda:0", ffmpeg_threads=3)
        assert words == [["Top Gear"]] * 2
        assert (call["path"], call["ffmpeg"], call["start_s"], call["length_s"]) == (PATH, "/ff", 0.0, 16.5)
        assert (call["fps"], call["scale"], call["keyframes_only"]) == (2, 2, False)
        assert (call["gpu"], call["gpu_device_path"], call["ffmpeg_threads"]) == ("NVIDIA", "cuda:0", 3)

    def test_titles_after_a_scene_are_read_from_where_they_start(self, monkeypatch):
        _words, (call,) = self._read(monkeypatch, gpu=None, gpu_device_path=None, start_s=9.5)
        assert (call["start_s"], call["length_s"]) == (9.5, 7.0)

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

    @pytest.mark.parametrize("gpu_worker", [True, False])
    def test_the_worker_and_its_device_reach_the_text_detection(self, monkeypatch, gpu_worker):
        how = {"gpu": "INTEL", "gpu_device_path": "/dev/dri/renderD128", "gpu_worker": gpu_worker}
        told, cancelled = MagicMock(), MagicMock(return_value=False)
        self._read(monkeypatch, **how, fallback_callback=told, cancel_check=cancelled)
        assert self.pool.read_text.call_args.kwargs == {**how, "on_cpu": told, "cancel_check": cancelled}

    def test_a_cpu_worker_has_nothing_to_fall_back_to(self, monkeypatch):
        with pytest.raises(frames.GpuDecodeError):
            self._read(monkeypatch, (None,), gpu=None, gpu_device_path=None)


class TestNameShownAt:
    @pytest.mark.parametrize(
        ("words", "shown"),
        [
            ([[], ["TOP", "GEAR"], [], ["Top Gear"]], [0.5, 1.5]),
            ([["Top Gear"], ["BBC"]], [0.0]),
            ([["BBC", "Top Gear"], ["BBC One"], []], []),  # a channel's promo
            ([["TOP"], ["GEAR"]], []),  # never whole on one frame
            ([["NETFLIX"], ["A NETFLIX SERIES"]], []),
            ([], []),
        ],
    )
    def test_a_frame_must_show_the_name_and_nothing_else(self, words, shown):
        assert title_text.name_shown_at(words, PATH).alone == shown

    def test_a_name_beside_other_words_is_told_apart(self):
        words = [["BBC", "Top Gear"], ["Top Gear"], ["TOP", "GEAR", "Xtra"], ["Top Gear Xtra"]]
        assert title_text.name_shown_at(words, PATH) == ([0.5], [0.0])

    @pytest.mark.parametrize(
        ("words", "shown"),
        [
            ([["BBC"], ["B BC"], ["BBC", "THREE"], *[["BBC"]] * 3, ["BBC", "TopGear"]], [3.0]),
            ([*[["BBC"]] * 5, ["BBC", "TopGear"]], []),  # up for under 3 seconds before the name
            ([*[["BBC", "TopGear"]] * 9], []),  # a promo's words stay as long as the name does
            ([["Top Gear"]] * 7, [i / 2 for i in range(7)]),  # the name itself is no mark
            ([*[["TOP"]] * 7, ["TOP", "GEAR"]], [3.5]),
        ],
    )
    def test_a_channels_mark_that_stays_on_screen_is_left_out(self, words, shown):
        assert title_text.name_shown_at(words, PATH).alone == shown

    @pytest.mark.parametrize(
        ("show", "card", "shown"),
        [
            ("Futurama", "EUTURAMA", True),
            ("Futurama", "EUTUBAMA", False),
            ("Futurama", "FUTURAM", False),
            ("Top Gear", "TOP CEAR", False),  # 7 letters: too short to know by the rest
        ],
    )
    def test_one_letter_of_a_long_name_may_be_misread(self, show, card, shown):
        path = f"/tv/{show}/Season 01/{show} - S01E01.mkv"
        assert bool(title_text.name_shown_at([[card]], path).alone) is shown

    def test_the_original_language_title_counts(self):
        words, path = [["LA CASA", "DE PAPEL"]], "/tv/Money Heist/Season 01/Money Heist - S01E01.mkv"
        assert title_text.name_shown_at(words, path).alone == []
        assert title_text.name_shown_at(words, path, "La casa de papel").alone == [0.0]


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
    def test_frames_that_cant_be_read_leave_it_unconfirmed_and_are_read_again_a_day_later(self, store, episodes, error):
        def unreadable(_path):
            raise error

        now = [datetime(2026, 12, 23, tzinfo=UTC)]
        with Audio(points=_points(14.0), words=unreadable) as audio:
            decided, why = _publish(store, episodes[0], now=lambda: now[0])
            assert not decided and why == UNCONFIRMED_OPENING_REASON
            assert _opening(store, episodes[0]).shows_name is None
            audio.words = NAME
            now[0] += timedelta(hours=23)
            assert _publish(store, episodes[0], now=lambda: now[0]) == (False, UNCONFIRMED_OPENING_REASON)
            assert len(audio.read) == 1
            now[0] += timedelta(hours=1)
            ctx = _context(store, episodes[0], now=lambda: now[0])
            assert season.season_audio_needs_worker(store.get_file(episodes[0]), ctx) is True
            assert _publish(store, episodes[0], now=lambda: now[0])[0] is True
            now[0] += timedelta(days=30)
            later = _context(store, episodes[0], now=lambda: now[0])
            assert season.season_audio_due(store.get_file(episodes[0]), later) is False
        assert len(audio.read) == 2

    def test_a_re_detect_that_cant_read_them_keeps_what_was_read_before(self, store, episodes):
        def unreadable(_path):
            raise frames.DecodeTimeoutError("timed out")

        with Audio(points=_points(14.0), words=NAME) as audio:
            _publish(store, episodes[0])
            audio.words = unreadable
            assert _publish(store, episodes[0], force=True) == (True, _publish(store, episodes[0])[1])
            assert len(audio.read) == 2
        assert _opening(store, episodes[0]).shows_name is True

    def test_an_opening_matched_with_the_previous_season_isnt_read(self, store, episodes):
        """Such a match never confirms a short opening, whatever its frames show."""
        folder = os.path.join(os.path.dirname(os.path.dirname(episodes[0])), "Season 33")
        os.mkdir(folder)
        first = os.path.join(folder, "Top Gear (2002) - S33E01.mkv")
        with open(first, "wb") as file:
            file.write(b"x" * 200)
        with Audio(points=_points(14.0), words=NAME) as audio:
            for path in episodes:
                _publish(store, path)
            audio.read.clear()
            _publish(store, first)
            (found,) = store.get_evidence(store.get_file(first).id)
            assert found.source is Source.SEASON_AUDIO_PREVIOUS and found.shows_name is None
            assert season.season_audio_needs_worker(store.get_file(first), _context(store, first)) is False
        assert audio.read == []

    def test_reading_frames_is_a_workers_job(self, store, episodes):
        with Audio(points=_points(14.0), words=LOGO):
            _publish(store, episodes[0])  # fingerprints the season
            _publish(store, episodes[1])
            rec = store.get_file(episodes[1])
            assert season.season_audio_needs_worker(rec, _context(store, episodes[1])) is False  # read already
            store.replace_evidence(rec.id, Source.SEASON_AUDIO, [_opening(store, episodes[1])], version=1)
            assert season.season_audio_needs_worker(rec, _context(store, episodes[1])) is True

    @pytest.mark.parametrize(
        "error",
        [
            frames.DecodeCancelledError("cancelled"),
            textdet_helper.TextDetCancelledError("cancelled"),
            textdet_helper.TextDetShuttingDownError("shutting down"),
        ],
    )
    def test_a_read_stopped_part_way_stores_no_answer(self, store, episodes, error):
        def cancelled(_path):
            raise error

        with Audio(points=_points(14.0), words=cancelled):
            _run(_context(store, episodes[0]), episodes[0], {"plex-1": ready_publisher()}, stage="process")
        assert store.get_detector_run(store.get_file(episodes[0]).id, Source.SEASON_AUDIO) is None

    @pytest.mark.parametrize(("gpu", "gpu_worker"), [("INTEL", True), (None, True), (None, False)])
    def test_the_worker_and_its_device_reach_the_read(self, store, episodes, gpu, gpu_worker):
        device = "/dev/dri/renderD128" if gpu else None
        with Audio(points=_points(14.0), words=NAME) as audio:
            _publish(store, episodes[0])
            audio.read.clear()
            season.detect_season_audio(
                store.get_file(episodes[0]), ctx=_context(store, episodes[0], force=True), gpu=gpu,
                gpu_device_path=device, gpu_worker=gpu_worker, ffmpeg_threads=3,
            )  # fmt: skip
        ((_path, _end_s, how),) = audio.read
        assert (how["gpu"], how["gpu_device_path"], how["gpu_worker"]) == (gpu, device, gpu_worker)
        assert how["ffmpeg_threads"] == 3

    @pytest.mark.parametrize("on_node", [True, False])
    def test_titles_after_a_scene_are_read_from_their_start_on(self, monkeypatch, on_node):
        asked = []
        reader, other = (remote_ops, title_text) if on_node else (title_text, remote_ops)
        monkeypatch.setattr(other, "read_opening", MagicMock(side_effect=AssertionError))
        monkeypatch.setattr(
            reader, "read_opening", lambda path, end_s, **how: asked.append((end_s, how["start_s"])) or [[], ["Top Gear"]]
        )  # fmt: skip
        with placed_on(Placement("n1", "NAS")) if on_node else contextlib.nullcontext():
            shown = title_text.look_for_name(PATH, 30.0, ffmpeg="/ff", original_title=None, start_s=20.0, gpu=None)
        assert asked == [(30.0, 20.0)] and shown == ([20.5], [])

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
