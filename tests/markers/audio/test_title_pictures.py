"""Titles told by their pictures: what the comparison finds, and the season step that reads and uses it (The Magicians
S03E09, Mayday S03E08 and E11: a presenter talks over them, or their music is another one)."""

from __future__ import annotations

import os
import zlib

import numpy as np
import pytest

from media_preview_generator.marker_types import Candidate, FileIdentity, MarkerType, Source
from media_preview_generator.markers import intro_passes
from media_preview_generator.markers.audio import (
    end_picture,
    season,
    season_clock,
    season_files,
    season_known,
    season_members,
    season_titles,
    title_pictures,
)
from media_preview_generator.markers.audio.matcher import IntroSegment
from media_preview_generator.markers.audio.title_text import NameShown
from media_preview_generator.markers.decision_rules import Rule
from media_preview_generator.media.ffprobe import MediaProbe
from media_preview_generator.servers.base import ServerType
from tests.markers.audio.helpers import DUR, Audio, season_spec
from tests.markers.audio.season_helpers import (
    SIX,
    _answers,
    _context,
    _decide,
    _fingerprint,
    _intro,
    _know,
    _points,
)
from tests.markers.fakes import ready_publisher
from tests.markers.pipeline_helpers import _ctx, _registry, _run
from tests.markers.store_seeds import set_detector_run

FPS = title_pictures.FPS
TITLES_S = 12.0


def picture(*seed: object) -> np.ndarray:
    """A decoded frame of its own: every seed looks different."""
    blocks = np.random.default_rng(zlib.crc32(repr(seed).encode())).uniform(0, 255, (9, 8))
    return np.kron(blocks, np.ones((4, 8))).astype(np.float32)


def film(titles: dict[str, float | None], length_s: float = TITLES_S, name: str = "titles"):
    """``pictures(path, start_s, length_s)``: each episode's own pictures, with the titles at ``titles[path]``."""

    def pictures(path: str, start_s: float, wanted_s: float) -> end_picture.Frames:
        at = titles.get(path)
        frames = []
        for n in range(round(wanted_s * end_picture.DECODE_FPS)):
            time = start_s + n / end_picture.DECODE_FPS
            inside = at is not None and at <= time < at + length_s
            moment = int((time - at) * FPS + 1e-6) if inside else int(time * FPS + 1e-6)
            frames.append((time, picture(name if inside else path, moment)))
        return frames

    return pictures


def _hashes(name: str, first_s: float, length_s: float) -> np.ndarray:
    return title_pictures.hashes(film({})(name, first_s, length_s), first_s, length_s)


class TestHashes:
    def test_a_picture_is_the_same_brighter_and_nothing_like_another(self):
        frame = picture("a")
        alike = title_pictures.hashes([(0.0, frame), (0.25, frame * 0.5 + 40), (0.5, picture("b"))], 0.0, 0.75)
        assert alike[0] == alike[1] != 0
        assert np.bitwise_count(alike[0] ^ alike[2]) > title_pictures.MAX_BIT_DIFF

    def test_a_flat_frame_and_one_the_file_lacks_show_no_picture(self):
        flat = np.full((end_picture.FRAME_H, end_picture.FRAME_W), 16, dtype=np.float32)
        assert title_pictures.hashes([(10.0, flat), (10.25, picture("a"))], 10.0, 1.0).astype(bool).tolist() == [
            False,
            True,
            True,  # the nearest frame is a quarter of a second away
            False,
        ]

    def test_a_file_without_video_has_none(self):
        assert title_pictures.hashes([], 0.0, 2.0).tolist() == [0] * 8


class TestTitlesShown:
    @staticmethod
    def _shown(own: np.ndarray, titles: np.ndarray) -> tuple[float, float, float] | None:
        found = title_pictures.titles_shown(own, titles)
        return None if found is None else (found.start_s, found.end_s, round(found.share, 2))

    def _episode(self, *parts: np.ndarray) -> np.ndarray:
        return np.concatenate(parts)

    def test_where_they_play(self):
        titles = _hashes("t", 0, 12)
        own = self._episode(_hashes("scene", 0, 30), titles, _hashes("scene", 50, 30))
        assert self._shown(own, titles) == (30.0, 42.0, 1.0)

    @pytest.mark.parametrize(
        ("shown_s", "found"),
        [(7, (30.0, 37.0, 0.58)), (5, None)],
        ids=["more-than-half", "less"],
    )
    def test_how_much_of_them_must_show(self, shown_s, found):
        titles = _hashes("t", 0, 12)
        own = self._episode(_hashes("scene", 0, 30), titles[: shown_s * FPS], _hashes("scene", 50, 30))
        assert self._shown(own, titles) == found

    def test_a_few_seconds_of_short_ones_arent_enough(self):
        titles = _hashes("t", 0, 3)
        assert self._shown(self._episode(_hashes("scene", 0, 30), titles), titles) is None

    def test_they_start_and_end_with_their_fades(self):
        titles = _hashes("t", 0, 12)
        own = self._episode(_hashes("scene", 0, 30), titles, _hashes("scene", 50, 30))
        own[30 * FPS : 32 * FPS] = own[40 * FPS : 42 * FPS] = 0
        assert self._shown(own, titles) == (30.0, 42.0, 0.67)

    def test_the_same_pictures_in_another_order_arent_them(self):
        titles = _hashes("t", 0, 12)
        shuffled = np.random.default_rng(1).permutation(titles)
        assert self._shown(self._episode(_hashes("scene", 0, 30), shuffled), titles) is None

    def test_black_isnt_a_match(self):
        titles = _hashes("t", 0, 12)
        titles[2 * FPS :] = 0
        assert self._shown(np.zeros(400, dtype=np.uint64), titles) is None


class TestSharedStretch:
    @pytest.mark.parametrize(
        ("length_s", "found"), [(12, (20.0, 32.0)), (7, None)], ids=["long-enough", "a-few-seconds"]
    )
    def test_how_long_it_must_be(self, length_s, found):
        both = _hashes("t", 0, length_s)
        own = np.concatenate([_hashes("a", 0, 20), both, _hashes("a", 40, 20)])
        other = np.concatenate([_hashes("b", 0, 35), both, _hashes("b", 60, 9)])
        assert title_pictures.shared_stretch(own, other) == found

    def test_a_scene_between_two_parts_ends_it(self):
        both = _hashes("t", 0, 20)
        own = np.concatenate([_hashes("a", 0, 20), both])
        own[(20 + 9) * FPS : (20 + 11) * FPS] = _hashes("a", 90, 2)
        assert title_pictures.shared_stretch(own, both) == (20.0, 29.0)


class TestTitlesToTheirCard:
    STRETCH = IntroSegment(28.0, 40.0, 1)

    @pytest.mark.parametrize(
        ("shown", "end_s"),
        [
            (NameShown([41.0, 41.5, 42.0], [], [], []), 42.5),
            (NameShown([], [], [41.0, 42.0, 43.0, 44.0, 45.5], []), 46.0),
            (NameShown([], [30.0], [], []), 40.0),
            (NameShown([44.0], [], [], []), None),
            (NameShown([42.0, 46.0], [], [], []), 42.5),
            (NameShown([], [], [], []), None),
        ],
        ids=["show", "episode", "during-it", "too-late", "gone-in-between", "no-name"],
    )
    def test_to_the_end_of_the_card(self, shown, end_s):
        found = season_titles.titles_to_their_card(self.STRETCH, shown)
        assert (None if found is None else (found.start_s, found.end_s)) == (end_s and (28.0, end_s))

    def test_a_channels_promo_at_the_file_start_names_the_show_beside_other_words(self):
        shown = NameShown([], [11.0], [], [])
        assert season_titles.titles_to_their_card(IntroSegment(1.0, 10.0, 1), shown) is None


def _job(store, path, pictures, *, words=lambda _path: [], force=False, points=None) -> Audio:
    """One job of a file whose season has its fingerprints already."""
    with Audio(points=points or _points(dict.fromkeys(range(1, 10))), pictures=pictures, words=words) as audio:
        _run(
            _context(store, path, force=force),
            path,
            {"plex-1": ready_publisher()},
            probe=MediaProbe(DUR, ()),
            stage="process",
        )
    return audio


def _steps(store, path) -> frozenset[str] | None:
    return store.get_detector_steps(store.get_file(path).id, Source.SEASON_AUDIO)


def _needs_worker(store, path) -> bool:
    ctx = _context(store, path)
    return season.season_audio_needs_worker(store.get_file(path), ctx)


def _at(paths: list[str], at: dict[int, float | None]) -> dict[str, float | None]:
    return {paths[number - 1]: start_s for number, start_s in at.items()}


def _season(store, paths, at: dict[int, float | None], *, length_s=TITLES_S, **known):
    """No two episodes share a sound; those from the second on have the titles at these times as their intro."""
    _fingerprint(store, paths, _points(dict.fromkeys(range(1, 10))))
    for number, start_s in at.items():
        if number > 1:
            _know(store, paths[number - 1], (start_s, start_s + length_s), **known)
    return store.get_file(paths[0])


class TestTheSeasonStep:
    """Episodes 2 and up have an intro from an earlier job; no two episodes share a sound."""

    def test_two_others_tell_it(self, store, episodes):
        paths = episodes(*SIX)
        at = _at(paths, {1: 100.0, 2: 40.0, 3: 90.0, 4: 80.0})
        _season(store, paths, {1: 100.0, 2: 40.0, 3: 90.0, 4: 80.0}, length_s=9.0)
        audio = _job(store, paths[0], film(at, 9.0))
        assert _intro(store, paths[0]) == [(100, 109)]
        assert _decide(store, paths[0])[MarkerType.INTRO].rule is Rule.KNOWN_PICTURES
        assert "pictures" in _steps(store, paths[0])
        # Its own from a minute before the earliest to a minute after the last, a minute at a time; then theirs.
        assert audio.decoded == [
            (paths[0], 0.0, 60.0, False),
            (paths[0], 60.0, 60.0, False),
            (paths[0], 120.0, 60.0, False),
            (paths[1], 40.0, 9.0, True),
            (paths[2], 90.0, 9.0, True),
        ]

    def test_they_are_read_once(self, store, episodes):
        paths = episodes(*SIX)
        at = _at(paths, {1: 100.0, 2: 40.0, 3: 90.0})
        _season(store, paths, {1: 100.0, 2: 40.0, 3: 90.0})
        _job(store, paths[0], film(at))
        assert _job(store, paths[0], film(at), force=True).decoded == []
        assert _intro(store, paths[0]) == [(100, 112)]

    @pytest.mark.parametrize(
        ("length_s", "intro"), [(12.0, [(100, 112)]), (9.0, [])], ids=["long-enough", "a-short-one"]
    )
    def test_one_other_is_enough_when_nearly_all_of_it_shows(self, store, episodes, length_s, intro):
        """Mayday S03E08 has the pictures of one other episode's titles only."""
        paths = episodes(*SIX)
        at = _at(paths, {1: 100.0, 2: 40.0, 3: 90.0})
        _season(store, paths, {1: 100.0, 2: 40.0, 3: 90.0}, length_s=length_s)
        _job(store, paths[0], film({**at, paths[2]: None}, length_s))
        assert _intro(store, paths[0]) == intro

    def test_none_has_them(self, store, episodes):
        paths = episodes(*SIX)
        at = _at(paths, {1: 100.0, 2: 40.0, 3: 90.0})
        _season(store, paths, {1: 100.0, 2: 40.0, 3: 90.0})
        _job(store, paths[0], film({**at, paths[0]: None}))
        assert _intro(store, paths[0]) == []
        assert not _needs_worker(store, paths[0])

    @pytest.mark.parametrize(("at_s", "intro"), [(0.0, []), (5.0, [(5, 17)])], ids=["logo", "after-a-logo"])
    def test_a_short_stretch_that_opens_the_file_isnt_the_titles(self, store, episodes, at_s, intro):
        paths = episodes(*SIX)
        at = _at(paths, {1: at_s, 2: 40.0, 3: 90.0})
        _season(store, paths, {1: at_s, 2: 40.0, 3: 90.0})
        _job(store, paths[0], film(at))
        assert _intro(store, paths[0]) == intro

    def test_one_told_by_pictures_doesnt_tell_the_next(self, store, episodes):
        paths = episodes(*SIX)
        at = _at(paths, {1: 100.0, 2: 40.0, 3: 90.0})
        _season(store, paths, {1: 100.0, 2: 40.0, 3: 90.0}, told_by_others=True)
        assert _job(store, paths[0], film(at)).decoded == []
        assert _intro(store, paths[0]) == []

    @pytest.mark.parametrize("known", [{2: 40.0}, {}], ids=["one", "none"])
    def test_nothing_is_read_without_two_intros_in_the_season(self, store, episodes, known):
        paths = episodes(*SIX)
        at = _at(paths, {1: 100.0, **known})
        _season(store, paths, {1: 100.0, **known})
        assert _job(store, paths[0], film(at)).decoded == []

    def test_nothing_is_read_when_other_sources_give_the_intro(self, store, episodes):
        paths = episodes(*SIX)
        _season(store, paths, {1: 100.0, 2: 40.0, 3: 90.0})
        rec = store.get_file(paths[0])
        _answers(store, paths[0], introdb=(100_000, 112_000), skipdb=(100_500, 112_000))
        ctx = _context(store, paths[0])
        assert intro_passes.intro_settled(ctx, rec, [], None)
        assert not season._pictures_can_tell(ctx, rec, [])

    def test_the_worker_reads_and_the_check_only_asks(self, store, episodes):
        paths = episodes(*SIX)
        at = _at(paths, {1: 100.0, 2: 40.0, 3: 90.0})
        _season(store, paths, {1: 100.0, 2: 40.0, 3: 90.0})
        with Audio(pictures=film(at)) as audio:
            assert _needs_worker(store, paths[0])
        assert audio.decoded == []
        _job(store, paths[0], film(at))
        with Audio(pictures=film(at)):
            assert not _needs_worker(store, paths[0])

    def test_an_episode_looked_at_before_the_others_had_theirs_is_asked_again(self, store, episodes):
        paths = episodes(*SIX)
        at = _at(paths, {1: 100.0, 2: 40.0})
        _season(store, paths, {1: 100.0, 2: 40.0})
        _job(store, paths[0], film({**at, paths[2]: 90.0}))
        assert _intro(store, paths[0]) == []
        _know(store, paths[2], (90.0, 102.0))
        _job(store, paths[0], film({**at, paths[2]: 90.0}))
        assert _intro(store, paths[0]) == [(100, 112)]

    def test_an_intro_corrected_since_is_read_where_it_is_now(self, store, episodes):
        paths = episodes(*SIX)
        at = _at(paths, {1: 100.0, 2: 10.0, 3: 90.0})
        _season(store, paths, {1: 100.0, 2: 10.0, 3: 90.0})
        _job(store, paths[0], film({**at, paths[1]: 40.0, paths[2]: None}))
        assert _intro(store, paths[0]) == []
        _know(store, paths[1], (40.0, 52.0))
        audio = _job(store, paths[0], film({**at, paths[1]: 40.0, paths[2]: None}))
        assert audio.decoded == [(paths[1], 40.0, 12.0, True)]
        assert _intro(store, paths[0]) == [(100, 112)]

    def test_an_intro_chapter_too_long_to_decide_alone_leaves_them_to_be_read(self, store, episodes, monkeypatch):
        paths = episodes(*SIX)
        rec = _season(store, paths, {1: 100.0, 2: 40.0, 3: 90.0})
        store.replace_evidence(rec.id, Source.CHAPTERS, [Candidate(MarkerType.INTRO, 0, 150_000, Source.CHAPTERS)])
        settings = {"sources": [{"id": name, "enabled": True} for name in ("chapters", "season_audio")]}
        ctx = _ctx(
            store,
            _registry(paths[0], ServerType.PLEX),
            detectors=(season_spec(),),
            settings_raw={**settings, "detect": {"intro": True, "credits": False}},
        )
        for limit_ms, read in ((None, False), (60_000, True)):
            monkeypatch.setattr(season, "season_intro_chapter_limit", lambda _ctx, _path, limit=limit_ms: limit)
            assert season._pictures_can_tell(ctx, rec, []) is read

    def test_reading_an_intro_again_keeps_the_matched_sound(self, store, episodes):
        paths = episodes(*SIX)
        at = _at(paths, {1: 100.0, 2: 40.0, 3: 90.0})
        _season(store, paths, {1: 100.0, 2: 40.0, 3: 90.0}, length_s=9.0)
        _job(store, paths[0], film(at, 9.0))
        first, second = store.get_file(paths[0]), store.get_file(paths[1])
        version = season_clock.PAIR_RUNS_VERSION
        matched = [(1.0, 2.0, 1.0, 2.0)]  # what matching them again wouldn't give
        assert store.set_season_pair(
            first.id,
            second.id,
            version,
            matched,
            identity_a=(first.size, first.mtime_ns),
            identity_b=(second.size, second.mtime_ns),
        )
        _know(store, paths[1], (41.0, 49.0))
        assert _job(store, paths[0], film(at, 9.0)).decoded == [(paths[1], 41.0, 8.0, True)]
        assert store.get_season_pair(first.id, second.id, version) == matched

    def test_it_stays_when_the_others_are_deleted(self, store, episodes):
        paths = episodes(*SIX)
        at = _at(paths, {1: 100.0, 2: 40.0, 3: 90.0})
        _season(store, paths, {1: 100.0, 2: 40.0, 3: 90.0})
        _job(store, paths[0], film(at))
        for path in paths[1:3]:
            os.remove(path)
            assert store.mark_missing(store.get_file(path))
        assert _intro(store, paths[0]) == [(100, 112)]

    def test_another_file_that_cant_be_read_is_left_out(self, store, episodes):
        paths = episodes(*SIX)
        at = _at(paths, {1: 100.0, 2: 40.0, 3: 90.0, 4: 70.0})
        _season(store, paths, {1: 100.0, 2: 40.0, 3: 90.0, 4: 70.0})
        shown = film(at)

        def pictures(path, start_s, length_s):
            if path == paths[1]:
                raise end_picture.ReadFailedError(path, "ffmpeg exited 1")
            return shown(path, start_s, length_s)

        _job(store, paths[0], pictures)
        assert _intro(store, paths[0]) == [(100, 112)]
        with Audio(pictures=pictures):
            assert not _needs_worker(store, paths[0])

    def test_its_own_file_that_cant_be_read_is_tried_again_a_day_later(self, store, episodes):
        paths = episodes(*SIX)
        _season(store, paths, {1: 100.0, 2: 40.0, 3: 90.0})

        def pictures(path, _start_s, _length_s):
            raise end_picture.ReadFailedError(path, "ffmpeg exited 1")

        audio = _job(store, paths[0], pictures)
        assert [path for path, *_ in audio.decoded] == [paths[0]]
        assert season_members._OPENING_UNREAD in store.get_detector_run(
            store.get_file(paths[0]).id, Source.SEASON_AUDIO
        )
        _know(store, paths[3], (50.0, 62.0))  # due again on the same day: it isn't read, and stays to be read
        assert _job(store, paths[0], pictures).decoded == []
        assert season_members._OPENING_UNREAD in store.get_detector_run(
            store.get_file(paths[0]).id, Source.SEASON_AUDIO
        )

    def test_its_own_file_replaced_while_it_is_read_isnt_read_again_and_again(self, store, episodes):
        paths = episodes(*SIX)
        rec = _season(store, paths, {1: 100.0, 2: 40.0, 3: 90.0})
        shown = film(_at(paths, {1: 100.0, 2: 40.0, 3: 90.0}))

        def pictures(path, start_s, length_s):
            assert len(audio.decoded) < 20, "decodes the replaced file's opening over and over"
            replaced = FileIdentity(path, rec.size + 1, rec.mtime_ns)
            store.upsert_file(replaced, duration_ms=DUR, season_key=rec.season_key, is_movie=False)
            return shown(path, start_s, length_s)

        with Audio(points=_points(dict.fromkeys(range(1, 10))), pictures=pictures) as audio:
            answer = season.detect_season_audio(rec, ctx=_context(store, paths[0]))
        assert {path for path, *_rest in audio.decoded} == {paths[0]}
        assert len(audio.decoded) == len(set(audio.decoded))
        assert season_members._OPENING_UNREAD in answer.signature

    def test_another_file_only_the_gpu_failed_on_is_tried_again(self, store, episodes):
        paths = episodes(*SIX)
        at = _at(paths, {1: 100.0, 2: 40.0, 3: 90.0})
        rec = _season(store, paths, {1: 100.0, 2: 40.0, 3: 90.0}, length_s=9.0)
        shown = film(at, 9.0)

        def pictures(path, start_s, length_s):
            if path == paths[1]:
                raise end_picture.ReadFailedError(path, "ffmpeg timed out", gpu_attempt=True)
            return shown(path, start_s, length_s)

        _job(store, paths[0], pictures)
        assert season_members._OPENING_UNREAD in store.get_detector_run(rec.id, Source.SEASON_AUDIO)
        assert _job(store, paths[0], shown, force=True).decoded == [(paths[1], 40.0, 9.0, True)]
        assert _intro(store, paths[0]) == [(100, 109)]

    def test_a_gpu_that_cant_read_its_own_file_leaves_it_to_the_cpu(self, store, episodes):
        paths = episodes(*SIX)
        at = _at(paths, {1: 100.0, 2: 40.0, 3: 90.0})
        _season(store, paths, {1: 100.0, 2: 40.0, 3: 90.0})
        before = store.get_detector_run(store.get_file(paths[0]).id, Source.SEASON_AUDIO)

        def pictures(path, _start_s, _length_s):
            raise end_picture.ReadFailedError(path, "ffmpeg timed out", gpu_attempt=True)

        _job(store, paths[0], pictures)
        assert store.get_detector_run(store.get_file(paths[0]).id, Source.SEASON_AUDIO) == before
        _job(store, paths[0], film(at))
        assert _intro(store, paths[0]) == [(100, 112)]


class TestATitleCardAListingGives:
    """Big Mouth S03E05: TheIntroDB lists the titles, and the show's name is only on screen as they start."""

    @pytest.mark.parametrize(
        ("at_s", "intro"),
        [(100.0, (100, 130)), (None, (100, 104)), (60.0, (60, 90))],
        ids=["the-seasons-titles", "not-shown-here", "elsewhere"],
    )
    def test_the_seasons_pictures_tell_the_whole_titles(self, store, episodes, at_s, intro):
        paths = episodes(*SIX)
        rec = _season(store, paths, {1: at_s, 2: 40.0, 3: 90.0}, length_s=30.0)
        _answers(store, paths[0], theintrodb=(100_000, 128_000))
        ctx = _context(store, paths[0])
        with Audio(
            pictures=film(_at(paths, {1: at_s, 2: 40.0, 3: 90.0}), 30.0), words=lambda _path: [[]] + [["SHOW"]] * 5
        ):
            answer = season.detect_season_audio(rec, ctx=ctx)
        store.replace_evidence(
            rec.id, Source.SEASON_AUDIO, answer.candidates, version=season_files.SEASON_AUDIO_ANSWER_VERSION
        )
        set_detector_run(store, rec.id, Source.SEASON_AUDIO, answer.signature)
        assert _intro(store, paths[0]) == [intro]
        assert not _needs_worker(store, paths[0])


class TestACardAfterPicturesOneOtherShares:
    """Mayday S03E11 and E12: neither has an intro, and only the card after the pictures they share tells them."""

    def _job_of(self, store, paths, at, card: str, card_s=(112.5, 116.0)) -> list[tuple[int, int]]:
        def words(_path):
            return [
                [card] if card_s[0] <= 99.0 + n / season.title_text.FPS < card_s[1] else [] for n in range(60)
            ]  # read from a second before the stretch

        for path in (paths[1], paths[0]):
            _job(store, path, film(at), words=words)
        return _intro(store, paths[0])

    @pytest.fixture
    def unresolved(self, store, episodes):
        paths = episodes("S01E01 - Collision Course", "S01E02 - Head On", *SIX[2:])
        _fingerprint(store, paths, _points(dict.fromkeys(range(1, 10))))
        for number in (3, 4):
            _know(store, paths[number - 1], (90.0, 102.0))
        return paths, {paths[0]: 100.0, paths[1]: 30.0}

    @pytest.mark.parametrize(
        ("card", "intro"),
        [("SHOW", [(100, 116)]), ("COLLISION COURSE", [(100, 116)]), ("STARRING SOMEONE", [])],
        ids=["show", "episode", "other-words"],
    )
    def test_the_card_tells_them(self, store, unresolved, card, intro):
        paths, at = unresolved
        assert self._job_of(store, paths, at, card) == intro

    def test_pictures_stored_while_the_card_is_read_make_it_due(self, store, unresolved):
        """Two workers at once, one on each episode."""
        paths, at = unresolved
        first, second = store.get_file(paths[0]), store.get_file(paths[1])
        stored = {}

        def words(_path):
            if stored:
                store.set_fingerprint(second.id, size=second.size, mtime_ns=second.mtime_ns, **stored)
            return []

        _job(store, paths[1], film(at))
        kept = store.get_fingerprint(second.id, season_known.OPENING_PICTURES, algorithm=title_pictures.VERSION)
        with store._tx() as conn:
            conn.execute(
                "DELETE FROM fingerprints WHERE file_id=? AND window=?", (second.id, season_known.OPENING_PICTURES)
            )
        _know(store, paths[4], (84.0, 102.0))  # two thirds of its titles show here, so a card is looked for
        stored |= {name: getattr(kept, name) for name in ("window", "start_s", "length_s", "algorithm", "points")}
        shown = film({**at, paths[4]: 90.0})
        _job(store, paths[0], shown, words=words)
        assert season.season_audio_due(first, _context(store, paths[0]))

    def test_a_card_that_comes_later_doesnt(self, store, unresolved):
        paths, at = unresolved
        assert self._job_of(store, paths, at, "SHOW", (117.0, 120.0)) == []
