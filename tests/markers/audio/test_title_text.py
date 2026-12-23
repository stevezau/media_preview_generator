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

from media_preview_generator.markers import pipeline
from media_preview_generator.markers.audio import season, title_text
from media_preview_generator.markers.audio.matcher import IntroSegment
from media_preview_generator.markers.credits import frames, textdet_helper
from media_preview_generator.markers.decide import (
    NAME_SHOWN_REASON,
    UNCONFIRMED_OPENING_REASON,
    DecisionStatus,
)
from media_preview_generator.markers.models import Candidate, Marker, MarkerType, Source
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
        assert title_text.name_shown_at(words, PATH)[:2] == ([0.5], [0.0])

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

    @pytest.mark.parametrize(
        ("show", "card", "alone"),
        [
            ("A Real Bug's Life", ["bug's", "life"], True),  # the small "a Real" above it isn't read
            ("A Real Bug's Life", ["Real", "bugs"], True),
            ("A Real Bug's Life", ["life"], False),
            ("A Real Bug's Life", ["bug's", "life", "narrated by"], False),
            ("Top Gear", ["GEAR"], False),  # too short to know by the rest
            ("The Walking Dead World Beyond", ["THE WALKING DEAD"], False),  # another show's name
        ],
    )
    def test_a_card_with_most_of_a_long_name_is_the_shows(self, show, card, alone):
        path = f"/tv/{show}/Season 01/{show} - S01E01.mkv"
        shown = title_text.name_shown_at([card], path)
        assert (bool(shown.alone), shown.beside_others) == (alone, [])

    @pytest.mark.parametrize("recap", ["PREVIOUSLY ON", "Previously...", "Was bisher geschah"])
    def test_a_recaps_card_isnt_the_shows(self, recap):
        """Its smaller words can fade in after the name."""
        card = [["TOP GEAR"], [recap, "TOP GEAR"], [recap, "TOP GEAR"], ["TOP GEAR"]]
        shown = title_text.name_shown_at([*card, *[[]] * 6, ["TOP GEAR"]], PATH)
        assert shown[:2] == ([5.0], [])

    @pytest.mark.parametrize(
        ("name", "card", "shown"),
        [
            ("The Waldo Moment [Bluray-1080p]", ["THE WALDO", "MOMENT"], True),
            ("The Ghouls (1080p)", ["GHOULS", "Written by Someone"], True),
            ("The Ghouls", ["The"], False),
            ("And Maggie Makes Three", ["Maggie"], False),
            ("Episode 7", ["Episode 7"], False),
            ("Ramen", ["SANDCASTLE"], False),
        ],
    )
    def test_the_episodes_name_is_told_too(self, name, card, shown):
        path = f"/tv/Show/Season 02/Show - S02E03 - {name}.mkv"
        assert bool(title_text.name_shown_at([card], path).episode) is shown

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
        assert asked == [(30.0, 20.0)] and shown == ([20.5], [], [])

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


LISTED_S = (200.0, 212.0)
WITHOUT_INTRODB = {**SEASON_RAW, "sources": [{"id": "introdb", "enabled": False}, *SEASON_RAW["sources"]]}


def _card_at(*seconds: float, words: tuple[str, ...] = ("TOP GEAR",)):
    """The words of a read that starts a second before ``LISTED_S``, the show's name on these seconds of the file."""
    return lambda _path: [
        list(words) if LISTED_S[0] - 1 + frame / title_text.FPS in seconds else [] for frame in range(60)
    ]


class TestAnOpeningListedAsLonger:
    """Black Mirror: the episode's own title card follows the opening, and only the listing has it."""

    CARDS = {
        "show": ["TOP GEAR"],
        "episode": ["The Waldo Moment"],
        "most-of-it": ["WALDO MOMENT"],
        "credit": ["BY SOMEONE"],
    }

    @pytest.fixture
    def named(self, episodes):
        path = episodes[0].replace("S32E01.mkv", "S32E01 - The Waldo Moment [Bluray-1080p].mkv")
        os.rename(episodes[0], path)
        return [path, *episodes[1:]]

    def _run(self, store, paths, listed_s: float, card: str, at=(16.5, 18.0), listed_from_s=0.0, **kwargs):
        words = lambda _path: [self.CARDS[card] if frame / 2 in at else [] for frame in range(60)]  # noqa: E731
        with Audio(points=_points(14.0), words=words) as audio:
            _publish(store, paths[1])
            _publish(store, paths[0])
            rec = store.get_file(paths[0])
            audio.read.clear()
            times = round(listed_from_s * 1000), round(listed_s * 1000)
            listing = Candidate(MarkerType.INTRO, *times, Source.INTRODB)
            store.replace_evidence(rec.id, Source.INTRODB, [listing])
            ctx = _context(store, paths[0], **kwargs)
            assert season.season_audio_needs_worker(rec, ctx)
            answer = season.detect_season_audio(rec, ctx=ctx)
        ((_path, read_to_s, _how),) = audio.read[-1:]
        return rec, answer, read_to_s

    @pytest.mark.parametrize(
        ("card", "end_s", "named_so"),
        [("show", 18.5, True), ("episode", 18.5, True), ("most-of-it", 18.5, True), ("credit", 14.0, False)],
    )
    def test_it_ends_with_the_last_card_of_the_show_or_the_episode(self, store, named, card, end_s, named_so):
        _rec, answer, read_to_s = self._run(store, named, 20.0, card)
        (found,) = answer.candidates
        assert found.end_ms / 1000 == pytest.approx(end_s, abs=0.3) and found.shows_name is named_so
        assert read_to_s == 20.0

    @pytest.mark.parametrize(("listed_from_s", "end_s"), [(9.0, 18.5), (15.0, 14.0)])
    def test_the_listing_can_start_inside_the_opening_but_not_after_it(self, store, named, listed_from_s, end_s):
        """A Real Bug's Life: a channel's logo comes first, and the listing starts at the title card."""
        _rec, answer, _read_to_s = self._run(store, named, 20.0, "show", listed_from_s=listed_from_s)
        (found,) = answer.candidates
        assert (found.start_ms, found.end_ms / 1000) == (0, pytest.approx(end_s, abs=0.3))

    def test_the_intro_runs_to_that_card_although_the_season_plays_less_of_it(self, store, named):
        """SkipDB stops short, and the season's other episodes play only the sound before the card."""
        rec, answer, _read_to_s = self._run(store, named, 20.0, "episode")
        store.replace_evidence(rec.id, Source.SKIPDB, [Candidate(MarkerType.INTRO, 0, 10_000, Source.SKIPDB)])
        store.replace_evidence(
            rec.id, Source.SEASON_AUDIO, answer.candidates, version=season.SEASON_AUDIO_ANSWER_VERSION
        )
        store.set_detector_run(rec.id, Source.SEASON_AUDIO, answer.signature)
        with Audio(points=_points(14.0)):
            decision = pipeline._decide(_context(store, named[0]), rec, frozenset({MarkerType.INTRO}))[MarkerType.INTRO]
        assert [(m.start_ms, m.end_ms) for m in decision.markers] == [(0, 18_500)]

    def test_a_card_after_what_is_listed_doesnt_count(self):
        """The read can be an earlier one, of more of the file."""
        opening = IntroSegment(0.0, 14.0, 3)
        for shown in (title_text.NameShown([16.0, 80.0], []), title_text.NameShown([], [], [16.0, 80.0])):
            assert season._with_cards_after(opening, 20.0, shown).end_s == 16.5

    def test_a_listing_well_past_it_isnt_the_same_opening(self, store, named):
        """It holds a scene."""
        _rec, answer, _read_to_s = self._run(store, named, 26.0, "episode")
        (found,) = answer.candidates
        assert found.end_ms / 1000 == pytest.approx(14.0, abs=0.3) and found.shows_name is False

    def test_the_frames_are_read_once_but_for_a_re_detect(self, store, named):
        rec, answer, _read_to_s = self._run(store, named, 20.0, "episode")
        store.replace_evidence(
            rec.id, Source.SEASON_AUDIO, answer.candidates, version=season.SEASON_AUDIO_ANSWER_VERSION
        )
        store.set_detector_run(rec.id, Source.SEASON_AUDIO, answer.signature)
        with Audio(points=_points(14.0)) as audio:
            ctx = _context(store, named[0])
            assert not season.season_audio_due(rec, ctx) and not season.season_audio_needs_worker(rec, ctx)
            assert season.detect_season_audio(rec, ctx=ctx) == answer and audio.read == []
            forced = _context(store, named[0], force=True)
            assert season.season_audio_needs_worker(rec, forced)
            season.detect_season_audio(rec, ctx=forced)
            assert len(audio.read) == 1


class TestTitlesListedOnline:
    """Title cards no other episode tells: a name over a scene (Grey's Anatomy)."""

    def _listed(self, store, path, *spans_s: tuple[float, float], source=Source.INTRODB) -> None:
        found = [Candidate(MarkerType.INTRO, round(a * 1000), round(b * 1000), source) for a, b in spans_s]
        store.replace_evidence(store.get_file(path).id, source, found)

    def _look(self, store, path, raw=SEASON_RAW, **kwargs):
        """The season audio step, its answer stored as the pipeline does, and the intro decided from it."""
        ctx, rec = self._ctx(store, path, raw, **kwargs), store.get_file(path)
        answer = season.detect_season_audio(rec, ctx=ctx)
        version = season.SEASON_AUDIO_ANSWER_VERSION
        store.replace_evidence(rec.id, Source.SEASON_AUDIO, answer.candidates, version=version)
        store.set_detector_run(rec.id, Source.SEASON_AUDIO, answer.signature)
        types = frozenset({MarkerType.INTRO})
        decision = pipeline._decide(self._ctx(store, path, raw), rec, types)[MarkerType.INTRO]
        store.save_decisions(rec.id, {MarkerType.INTRO: decision}, settings_fingerprint="f")
        return [(m.start_ms / 1000, m.end_ms / 1000, m.decided_by) for m in decision.markers]

    @staticmethod
    def _ctx(store, path, raw=SEASON_RAW, **kwargs):
        return _ctx(store, _registry(path, ServerType.PLEX), detectors=(season_spec(),), settings_raw=raw, **kwargs)

    @staticmethod
    def _unshared(path: str) -> np.ndarray:
        return noise(zlib.crc32(os.path.basename(path).encode()), N_POINTS)

    @pytest.mark.parametrize(
        ("words", "card"),
        [
            (_card_at(205.0, 206.0), (203.0, 209.0)),
            (_card_at(205.0, words=("TOP GEAR", "Starring Someone")), (203.0, 208.0)),
            (_card_at(205.0, words=("PREVIOUSLY ON", "TOP GEAR")), None),
            (_card_at(200.5, 211.0), (200.0, 212.0)),
            (_card_at(212.0, 213.5), (210.0, 213.5)),
            (_card_at(205.0, words=("BBC",)), None),
        ],
        ids=["name", "beside-other-words", "previously-on", "as-long-as-listed", "just-after-the-end", "another-name"],
    )
    def test_the_card_with_the_shows_name_counts(self, store, episodes, words, card):
        with Audio(points=self._unshared, words=words) as audio:
            _publish(store, episodes[0])
            self._listed(store, episodes[0], LISTED_S)
            found = self._look(store, episodes[0])
        assert found == ([] if card is None else [(*card, ("introdb", "season_audio"))])
        ((path, read_to_s, how),) = audio.read
        assert (path, read_to_s, how["start_s"]) == (episodes[0], 212.0 + season.NAME_READ_FURTHER_S, 199.0)

    def test_the_name_elsewhere_in_the_file_doesnt_stretch_them(self):
        """The read can be an earlier one, of more of the file."""
        listed = IntroSegment(200.0, 212.0, 0)
        assert season.titles_listed(listed, title_text.NameShown([5.0, 205.0, 300.0], []))[:2] == (203.0, 208.0)
        assert season.titles_listed(listed, title_text.NameShown([5.0], [300.0])) is None

    def test_a_logo_at_the_start_isnt_their_first_part(self, store, episodes):
        """Iwájú: Disney's logo until 12 s, read first, and then a card with the name."""
        card = [["TOP GEAR"] if 6 <= frame <= 8 else [] for frame in range(60)]  # 13 to 14 s, when read from 10 s
        with Audio(points=_points(12.0)) as audio:
            audio.words = lambda _path: card if audio.read[-1][2]["start_s"] else []
            _publish(store, episodes[0])
            self._listed(store, episodes[0], (11.0, 26.0))
            assert self._look(store, episodes[0]) == [(11.0, 17.0, ("introdb", "season_audio"))]

    def test_a_listing_that_comes_later_is_read_then_and_once(self, store, episodes):
        with Audio(points=self._unshared, words=_card_at()) as audio:
            _publish(store, episodes[0])
            assert self._look(store, episodes[0]) == [] and audio.read == []
            rec, due = store.get_file(episodes[0]), lambda: season.season_audio_due(rec, self._ctx(store, episodes[0]))
            assert not due()
            self._listed(store, episodes[0], LISTED_S)
            assert due() and season.season_audio_needs_worker(rec, self._ctx(store, episodes[0]))
            assert self._look(store, episodes[0]) == [] and len(audio.read) == 1
            assert not due() and not season.season_audio_needs_worker(rec, self._ctx(store, episodes[0]))
            assert self._look(store, episodes[0]) == [] and len(audio.read) == 1

    @pytest.mark.parametrize("why", ["heard-in-others", "known-in-others", "turned-off", "too-long"])
    def test_it_isnt_read_when(self, store, episodes, why):
        raw = WITHOUT_INTRODB if why == "turned-off" else SEASON_RAW
        starts = dict(zip(episodes, (200.0, 40.0, 90.0, None), strict=True))

        def points(path: str) -> np.ndarray:
            body, at = self._unshared(path), starts[path] if why.endswith("in-others") else None
            if at is not None:
                Plant(77, at, 8.0).into(body, 0)  # too short for the season to tell
            return body

        with Audio(points=points, words=_card_at(205.0)) as audio:
            for path in episodes:
                _publish(store, path)
            self._listed(store, episodes[0], (200.0, 501.0) if why == "too-long" else (200.0, 208.0))
            if why == "known-in-others":
                self._listed(store, episodes[0], (400.0, 430.0))
                for path in episodes[1:3]:
                    start_ms = round(starts[path] * 1000)
                    known = Marker(MarkerType.INTRO, start_ms, start_ms + 8_000, ())
                    store.lock_marker(store.get_file(path).id, (known,))
            audio.read.clear()
            self._look(store, episodes[0], raw)
        assert audio.read == []
