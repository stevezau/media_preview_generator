"""An opening whose titles stop for clips of the episode and then go on (Top Gear: 0-17 s, clips, 27-32 s): season
audio finds the first part, under 20 s, which alone reads like a logo. The whole of it counts once two other seasons of
the show agree on where the titles end."""

# ruff: noqa: F811 - imported fixtures

from __future__ import annotations

import os
import re
import zlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

from media_preview_generator.marker_types import Source
from media_preview_generator.markers import pipeline_detectors, versions
from media_preview_generator.markers.audio import (
    POINT_S,
    season,
    season_files,
    season_members,
    season_titles,
    title_text,
)
from media_preview_generator.markers.audio.matcher import IntroSegment
from media_preview_generator.markers.changes import Change, Step
from media_preview_generator.markers.credits import frames
from media_preview_generator.markers.decide import UNCONFIRMED_OPENING_REASON
from media_preview_generator.markers.season_cache import SeasonCache
from media_preview_generator.markers.speed import FILM_FPS, PAL_FPS
from media_preview_generator.media.ffprobe import MediaProbe
from media_preview_generator.servers.base import Library, ServerType
from tests.markers.audio.helpers import DUR, N_POINTS, SIL, Audio, Plant, noise, pts, season_spec
from tests.markers.audio.season_helpers import (
    REST,
    TITLES,
    _episode_points,
    _fingerprint_seasons,
    _publish,
    season_context,
    show,  # noqa: F401 - fixtures
)
from tests.markers.fakes import server_config

LOGO = 23
OPENING = IntroSegment(0.0, 14.0, 4)


class TestTitlesEnd:
    @staticmethod
    def _end(at: float = 0.0, length_s: float = 14.0, *, own_rest: float = 27.0, rest_at: float | None = 25.0,
             rest_s: float = 6.0, after_clips: bool = False) -> float | None:  # fmt: skip
        """The titles of an episode (14 s, the rest at ``own_rest``) by a file that opens on them at ``at``."""
        own, other = noise(1, pts(200.0)), noise(2, pts(200.0))
        Plant(TITLES, 0.0, 14.0).into(own, 0)
        Plant(REST, own_rest, rest_s).into(own, 0)
        titles = noise(TITLES, pts(14.0))[: pts(length_s)]
        other[pts(at) : pts(at) + len(titles)] = titles
        if rest_at is not None:
            Plant(REST, at + rest_at, rest_s).into(other, 0)
        end_s = season_titles.titles_end_s(own, OPENING, other, after_clips=after_clips)
        return None if end_s is None else round(end_s)

    @pytest.mark.parametrize(("at", "end_s"), [(0.0, 33), (6.0, 33), (9.5, 33), (11.0, None), (60.0, None)])
    def test_the_other_file_holds_the_titles_in_its_first_10_s(self, at, end_s):
        assert self._end(at) == end_s

    @pytest.mark.parametrize(("length_s", "end_s"), [(14.0, 33), (9.0, 33), (8.2, None)])
    def test_most_of_the_first_part_is_there(self, length_s, end_s):
        assert self._end(length_s=length_s) == end_s

    @pytest.mark.parametrize(
        ("own_rest", "rest_at", "end_s"), [(27.0, 33.0, 33), (27.0, 36.0, None), (36.0, 25.0, None), (27.0, None, None)]
    )
    def test_the_rest_of_the_titles_follows_within_20_s_in_both(self, own_rest, rest_at, end_s):
        assert self._end(own_rest=own_rest, rest_at=rest_at) == end_s

    @pytest.mark.parametrize(("rest_s", "end_s"), [(4.0, 31), (2.0, None)])
    def test_the_rest_lasts_3_s_or_more(self, rest_s, end_s):
        assert self._end(rest_s=rest_s) == end_s

    @pytest.mark.parametrize(("rest_s", "end_s"), [(7.0, 21), (4.0, None)])
    def test_titles_played_straight_through_end_there_too(self, rest_s, end_s):
        assert self._end(own_rest=14.0, rest_at=14.0, rest_s=rest_s) == end_s

    @pytest.mark.parametrize(
        ("own_rest", "end_s"), [(27.0, 33), (20.0, 26), (18.2, None), (14.0, None)],
        ids=["13-s-of-clips", "6-s-of-clips", "another-logo-4-s-later", "straight-on"],
    )  # fmt: skip
    def test_an_opening_the_season_turned_down_takes_clips_before_the_rest(self, own_rest, end_s):
        assert self._end(own_rest=own_rest, rest_at=own_rest, after_clips=True) == end_s

    def test_silence_after_the_titles_is_no_part_of_them(self):
        own, other = noise(1, pts(200.0)), noise(2, pts(200.0))
        for points in (own, other):
            Plant(TITLES, 0.0, 14.0).into(points, 0)
            points[pts(20.0) : pts(30.0)] = SIL
        assert season_titles.titles_end_s(own, OPENING, other) is None


class TestTurnedDownOpening:
    """What two other episodes open on too, when season audio finds no intro."""

    @staticmethod
    def _opening(at: dict[int, float], length_s: float = 14.0, *, silent: bool = False, names: str = "S01E{:02d}"):
        files = [f"/tv/Show/Season 01/Show - {names.format(e)}.mkv" for e in range(1, 7)]
        points = {path: noise(500 + e, pts(200.0)) for e, path in enumerate(files, 1)}
        for e, start_s in at.items():
            Plant(TITLES, start_s, length_s).into(points[files[e - 1]], 0)
            if silent:
                points[files[e - 1]][pts(start_s) : pts(start_s + length_s)] = SIL
        found = season_titles.turned_down_opening(files[0], files, points)
        return None if found is None else (round(found.start_s), round(found.end_s), found.support)

    @pytest.mark.parametrize(
        ("at", "found"),
        [
            ({1: 0.0, 2: 0.0, 3: 5.0}, (0, 14, 2)),
            ({1: 0.0, 2: 0.0}, None),
            ({1: 1.0, 2: 0.0, 3: 0.0, 4: 0.0}, (1, 15, 3)),
            ({1: 4.0, 2: 0.0, 3: 0.0, 4: 0.0}, None),
        ],
        ids=["two-others", "one-other", "within-2-s-of-the-start", "later-in-this-file"],
    )
    def test_two_others_share_it_from_the_start(self, at, found):
        assert self._opening(at) == found

    @pytest.mark.parametrize(("length_s", "found"), [(9.0, None), (11.0, (0, 11, 3)), (22.0, None)])
    def test_it_lasts_10_to_20_s(self, length_s, found):
        assert self._opening({1: 0.0, 2: 0.0, 3: 0.0, 4: 0.0}, length_s) == found

    def test_silence_isnt_an_opening(self):
        assert self._opening({1: 0.0, 2: 0.0, 3: 0.0}, silent=True) is None


def _touch(folder: Path, *names: str) -> list[str]:
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        (folder / name).write_bytes(b"x")
    return [str(folder / name) for name in names]


class TestOtherSeasonFiles:
    def test_the_files_of_each_other_season_the_nearest_season_first(self, tmp_path):
        show = tmp_path / "Show"
        seasons = {n: _touch(show / f"Season {n:02d}", *(f"Show - S{n:02d}E{e:02d}.mkv" for e in range(1, 9))) for n in (1, 2, 3, 5)}  # fmt: skip
        found = season_files.other_season_files(seasons[3][0], ())
        assert found == tuple(tuple(seasons[n]) for n in (2, 1, 5))

    @pytest.mark.parametrize(("files", "asked"), [(8, [2, 4, 6]), (3, [0, 1, 2]), (2, [0, 1]), (1, [0])])
    def test_up_to_three_spread_over_a_season_are_asked_first(self, files, asked):
        assert season_files.sample(range(files)) == asked

    def test_a_short_season_gives_what_it_has(self, tmp_path):
        (own,) = _touch(tmp_path / "Show" / "Season 01", "Show - S01E01.mkv")
        (other,) = _touch(tmp_path / "Show" / "Season 02", "Show - S02E01.mkv")
        assert season_files.other_season_files(own, ()) == ((other,),)

    def test_a_long_shows_seasons_are_all_there(self, tmp_path):
        paths = {n: _touch(tmp_path / f"Season {n:02d}", f"Show - S{n:02d}E01.mkv")[0] for n in range(1, 13)}
        found = season_files.other_season_files(paths[10], ())
        assert found == tuple((paths[n],) for n in (9, 11, 8, 12, 7, 6, 5, 4, 3, 2, 1))

    def test_specials_are_neither_asked_for_nor_counted(self, tmp_path):
        (own,) = _touch(tmp_path / "Show" / "Season 01", "Show - S01E01.mkv", )  # fmt: skip
        (special,) = _touch(tmp_path / "Show" / "Specials", "Show - S00E01.mkv")
        assert season_files.other_season_files(own, ()) == ()
        assert season_files.other_season_files(special, ()) == ()

    def test_a_show_kept_in_one_folder_is_split_by_the_names(self, tmp_path):
        own, second, third, _special, _bare = _touch(
            tmp_path / "Show", "Show - S01E01.mkv", "Show - S02E01.mkv", "Show - S03E01.mkv", "Show - S00E01.mkv", "Show - 101.mkv"
        )  # fmt: skip
        assert season_files.other_season_files(own, ()) == ((second,), (third,))

    def test_a_season_split_over_disks_is_one_season(self, tmp_path):
        disks = [tmp_path / f"disk{n}" / "TV" for n in (1, 2)]
        (own,) = _touch(disks[0] / "Show {tvdb-1}" / "Season 01", "Show - S01E01.mkv")
        (here,) = _touch(disks[0] / "Show {tvdb-1}" / "Season 02", "Show - S02E01.mkv")
        (there,) = _touch(disks[1] / "Show {tvdb-1}" / "Season 02", "Show - S02E02.mkv")
        config = server_config("plex-1", ServerType.PLEX, libraries=[Library("1", "TV", tuple(map(str, disks)))])
        assert season_files.other_season_files(own, [config]) == ((here, there),)

    def test_a_file_whose_name_carries_no_season_has_no_other_seasons(self, tmp_path):
        (own,) = _touch(tmp_path / "Show" / "Season 01", "Show - Pilot.mkv")
        _touch(tmp_path / "Show" / "Season 02", "Show - S02E01.mkv")
        assert season_files.other_season_files(own, ()) == ()


def _logo_season(*seasons: int):
    """Every season as :func:`_episode_points`, but these open with another sound than the titles."""

    def points(path: str) -> np.ndarray:
        body = _episode_points(path)
        if int(re.search(r"S(\d\d)E", path).group(1)) in seasons:
            Plant(LOGO, 0.0, 14.0).into(body, 0)
        return body

    return points


def _rest_played(rest_at):
    """Every season as :func:`_episode_points`, with the rest of the titles where ``rest_at(season, episode)`` says, or
    nowhere (None)."""

    def points(path: str) -> np.ndarray:
        number, episode = (int(n) for n in re.search(r"S(\d\d)E(\d\d)", path).groups())
        body = noise(zlib.crc32(os.path.basename(path).encode()), N_POINTS)
        Plant(TITLES, 0.0, 14.0).into(body, 0)
        if (at := rest_at(number, episode)) is not None:
            Plant(REST, at, 8.0).into(body, 0)
        return body

    return points


def _one_logo_in_every_season(path: str) -> np.ndarray:
    """A network's logo at 0-14 s of every season, and after the cold open a stretch only the season's episodes
    share."""
    number, episode = (int(n) for n in re.search(r"S(\d\d)E(\d\d)", path).groups())
    body = noise(zlib.crc32(os.path.basename(path).encode()), N_POINTS)
    Plant(LOGO, 0.0, 14.0).into(body, 0)
    Plant(100 + number, 24.0 + episode, 6.0).into(body, 0)
    return body


def _due(store, path, **kwargs) -> bool:
    return season.season_audio_due(store.get_file(path), season_context(store, path, **kwargs))


class TestTheDetector:
    def test_the_whole_opening_is_published_with_no_online_answer_once_two_other_seasons_open_alike(self, store, show):
        s1, s2, s3 = show(1), show(2), show(3)
        with Audio(points=_episode_points):
            _fingerprint_seasons(store, s1, s2)
            assert _publish(store, s3[0]) == ((0, 31), "single source (season_audio)")

    @pytest.mark.parametrize(("starts_s", "whole"), [(3.6, True), (9.5, True), (10.5, False)])
    def test_titles_that_start_after_a_channels_ident_are_completed_too(self, store, show, starts_s, whole):
        """Top Gear S22E01: 3.6-14.0 s, its first part."""
        s1, s2, s3 = show(1), show(2), show(3)

        def points(path: str) -> np.ndarray:
            body = _episode_points(path)
            if path not in s3:
                return body
            moved = noise(zlib.crc32(os.path.basename(path).encode()) + 1, N_POINTS)
            Plant(TITLES, starts_s, 14.0).into(moved, 0)
            Plant(REST, starts_s + 24.0, 6.0).into(moved, 0)
            return moved

        with Audio(points=points):
            _fingerprint_seasons(store, s1, s2)
            intro, _reason = _publish(store, s3[0])
        assert intro == (pytest.approx(starts_s, abs=1), pytest.approx(starts_s + (30.0 if whole else 14.0), abs=1))

    @pytest.mark.parametrize("others_alike", [0, 1])
    def test_fewer_other_seasons_leave_it_unconfirmed(self, store, show, others_alike):
        s1, s2, s3 = show(1), show(2), show(3)
        with Audio(points=_logo_season(*(1, 2)[others_alike:])):
            _fingerprint_seasons(store, s1, s2)
            assert _publish(store, s3[0]) == (None, UNCONFIRMED_OPENING_REASON)

    @pytest.mark.parametrize(("own_at", "end_s"), [(25.0, 33), (14.0, 22)], ids=["after-clips", "straight-through"])
    def test_an_episode_whose_season_doesnt_share_the_rest_gets_it_from_the_others(self, store, show, own_at, end_s):
        s1, s2, s3 = show(1), show(2), show(3)
        rest = _rest_played(lambda season_no, e: 24.0 + e if season_no < 3 else own_at if e == 1 else None)
        with Audio(points=rest):
            _fingerprint_seasons(store, s1, s2)
            assert _publish(store, s3[0])[0] == (0, end_s)
            assert _publish(store, s3[1]) == (None, UNCONFIRMED_OPENING_REASON)  # it has no rest to find

    def test_one_other_season_that_ends_them_elsewhere_is_outvoted(self, store, show):
        s1, s2, s3, s4 = show(1), show(2), show(3), show(4)

        def points(path: str) -> np.ndarray:
            body = _rest_played(lambda season_no, e: 20.0 if season_no < 3 or (season_no, e) == (4, 1) else None)(path)
            if path in (*s3, s4[0]):  # the nearest season plays something else after them, and so does this episode
                Plant(33, 30.0, 8.0).into(body, 0)
            return body

        with Audio(points=points):
            _fingerprint_seasons(store, s1, s2, s3)
            assert _publish(store, s4[0])[0] == (0, 28)

    def test_a_logo_that_opens_every_season_doesnt_make_what_follows_it_an_intro(self, store, show):
        s1, s2, s3 = show(1), show(2), show(3)
        with Audio(points=_one_logo_in_every_season):
            _fingerprint_seasons(store, s1, s2)
            assert _publish(store, s3[0]) == (None, UNCONFIRMED_OPENING_REASON)

    def test_an_episode_checked_before_the_other_seasons_gets_it_the_next_time(self, store, show):
        s1, s2, s3 = show(1), show(2), show(3)
        with Audio(points=_episode_points):
            assert _publish(store, s1[0]) == (None, UNCONFIRMED_OPENING_REASON)
            assert _due(store, s1[0]) is False  # nothing changed
            _fingerprint_seasons(store, s2)
            assert _publish(store, s1[0]) == (None, UNCONFIRMED_OPENING_REASON)  # one other season only
            assert _due(store, s1[0]) is False
            _fingerprint_seasons(store, s3)
            assert _due(store, s1[0]) is True
            assert _publish(store, s1[0])[0] == (0, 31)
            assert _due(store, s1[0]) is False
            _fingerprint_seasons(store, show(4))
            assert _due(store, s1[0]) is False  # it has its answer

    def test_an_answer_that_waits_for_no_other_season_isnt_asked_again_when_one_arrives(self, store, show):
        def later_intro(path: str) -> np.ndarray:
            body = noise(zlib.crc32(os.path.basename(path).encode()), N_POINTS)
            Plant(TITLES, 60.0, 40.0).into(body, 0)
            return body

        s1, s2 = show(1), show(2)
        with Audio(points=later_intro):
            assert _publish(store, s1[0])[0] == (60, 100)
            _fingerprint_seasons(store, s2)
            assert _due(store, s1[0]) is False

    def test_a_waiting_answer_of_an_earlier_version_is_held_until_a_redo(self, store, show, monkeypatch):
        s1, s2, s3 = show(1), show(2), show(3)
        with Audio(points=_episode_points):
            _publish(store, s1[0])
            _fingerprint_seasons(store, s2, s3)
            monkeypatch.setattr(season_files, "SEASON_AUDIO_VERSION", season_files.SEASON_AUDIO_VERSION + 1)
            monkeypatch.setattr(
                season_files, "SEASON_AUDIO_ANSWER_VERSION", season_files.SEASON_AUDIO_ANSWER_VERSION + 1
            )
            rec = store.get_file(s1[0])
            assert pipeline_detectors._detector_due(season_context(store, s1[0]), rec, season_spec()) is False
            redo = season_context(store, s1[0], redo_older=True)
            assert pipeline_detectors._detector_due(redo, rec, season_spec()) is True

    @pytest.mark.parametrize(("changed", "redone"), [("show_name", True), ("pictures", False)])
    def test_a_redo_reads_only_the_answers_the_new_version_can_change(self, store, show, monkeypatch, changed, redone):
        (path, *_) = show(1)
        now = season_files.SEASON_AUDIO_ANSWER_VERSION
        with Audio(points=_episode_points):
            _publish(store, path)
            rec = store.get_file(path)
            assert store.get_detector_steps(rec.id, Source.SEASON_AUDIO) == {"show_name"}
            monkeypatch.setattr(season_files, "SEASON_AUDIO_VERSION", season_files.SEASON_AUDIO_VERSION + 1)
            monkeypatch.setattr(season_files, "SEASON_AUDIO_ANSWER_VERSION", now + 1)
            monkeypatch.setattr(versions, "SEASON_AUDIO_ANSWER_VERSION", now + 1)
            monkeypatch.setitem(season_files.SEASON_AUDIO_CHANGES, now + 1, Change(steps=frozenset({Step(changed)})))
            redo = season_context(store, path, redo_older=True)
            assert pipeline_detectors._detector_due(redo, rec, season_spec()) is redone
        assert versions.count_files_with_older_answers(store.db_path) == int(redone)

    def test_it_stays_once_the_other_seasons_are_gone(self, store, show):
        s1, s2, s3 = show(1), show(2), show(3)
        with Audio(points=_episode_points):
            _fingerprint_seasons(store, s1, s2)
            assert _publish(store, s3[0])[0] == (0, 31)
            for path in (*s1, *s2):
                os.remove(path)
            *_, new = show(3, 5)  # a new episode makes the season's answers due again
            assert _due(store, s3[0]) is True
            assert _publish(store, s3[0])[0] == (0, 31)
            assert _publish(store, new) == (None, UNCONFIRMED_OPENING_REASON)  # it never had the other seasons

    @pytest.mark.parametrize(("far", "end_s"), [(9, 31), (10, 14)])
    def test_the_eight_nearest_seasons_are_asked_where_the_titles_end(self, store, show, far, end_s):
        own, alike = show(1), (show(2), show(far))
        between = [show(n, 1) for n in range(3, far)]

        def points(path: str) -> np.ndarray:
            here = any(path in paths for paths in (own, *alike))
            return _episode_points(path) if here else noise(zlib.crc32(os.path.basename(path).encode()), N_POINTS)

        with Audio(points=points):
            _fingerprint_seasons(store, *alike, *between)
            _publish(store, own[0])
            (found,) = [c for c in store.get_evidence(store.get_file(own[0]).id) if c.source is Source.SEASON_AUDIO]
            assert round(found.end_ms / 1000) == end_s

    def test_an_opening_the_season_itself_found_longer_isnt_kept_when_it_shortens(self, store, show):
        paths = show(1, 3)
        with Audio(points=_rest_played(lambda _season, e: 14.0 if e < 4 else None)):
            assert _publish(store, paths[0])[0] == (0, 22)
            show(1, 8)
            assert _publish(store, paths[0])[0] is None

    @pytest.mark.parametrize(("clips_s", "intro"), [(11.0, (0, 33)), (4.2, None)], ids=["clips", "the-next-logo"])
    def test_an_opening_too_few_episodes_share_counts_when_the_other_seasons_complete_it(
        self, store, show, clips_s, intro
    ):
        """Top Gear S20E05: two of the other five open on a BBC ident first, so half the season doesn't share it."""
        s1, s2, s3 = show(1), show(2), show(3, 7)
        rest = _rest_played(lambda _season, _e: 14.0 + clips_s)

        def points(path: str) -> np.ndarray:
            body = rest(path)
            if path in s3[3:]:
                body[: pts(60.0)] = noise(zlib.crc32(os.path.basename(path).encode()), pts(60.0))
            return body

        with Audio(points=points):
            assert _publish(store, s3[0])[0] is None
            assert not any(c.source is Source.SEASON_AUDIO for c in store.get_evidence(store.get_file(s3[0]).id))
            assert _due(store, s3[0]) is False
            _fingerprint_seasons(store, s1, s2)
            assert _due(store, s3[0]) is True
            # Either way the show's first two seasons have all of it as their intro (``known_titles``).
            assert _publish(store, s3[0])[0] == (intro or (0, 26))
            found = [c for c in store.get_evidence(store.get_file(s3[0]).id) if c.source is Source.SEASON_AUDIO]
            assert [(round(c.start_ms / 1000), round(c.end_ms / 1000)) for c in found] == ([intro] if intro else [])
            assert _due(store, s3[0]) is False

    def test_it_doesnt_stay_once_the_other_seasons_say_otherwise(self, store, show):
        s1, s2, s3 = show(1), show(2), show(3)
        with Audio(points=_episode_points):
            _fingerprint_seasons(store, s1, s2)
            assert _publish(store, s3[0])[0] == (0, 31)
        for path in (*s1, *s2):
            Path(path).write_bytes(b"another release")
        show(3, 5)  # a new episode makes the season's answers due again
        with Audio(points=_logo_season(1, 2)):
            for path in (*s1, *s2):
                _publish(store, path)
            assert _publish(store, s3[0]) == (None, UNCONFIRMED_OPENING_REASON)

    def test_titles_that_end_within_20_s_stay_as_they_are(self, store, show):
        s1, s2, s3 = show(1), show(2), show(3)

        def points(path: str) -> np.ndarray:
            body = noise(zlib.crc32(os.path.basename(path).encode()), N_POINTS)
            Plant(TITLES, 0.0, 10.5).into(body, 0)
            Plant(REST, 15.0, 4.0).into(body, 0)
            return body

        with Audio(points=points):
            _fingerprint_seasons(store, s1, s2)
            _publish(store, s3[0])
        (answer,) = store.get_evidence(store.get_file(s3[0]).id)
        assert 10 <= answer.end_ms / 1000 <= 11

    @pytest.mark.parametrize("asked", ["redo", "re-detect"])
    def test_a_redo_and_a_re_detect_ask_the_other_seasons_again(self, store, show, monkeypatch, asked):
        s1, s2, s3 = show(1), show(2), show(3)
        with Audio(points=_episode_points):
            _fingerprint_seasons(store, s1, s2)
            assert _publish(store, s3[0])[0] == (0, 31)
            for path in (*s1, *s2):
                os.remove(path)
            if asked == "redo":  # of an answer an earlier version made
                monkeypatch.setattr(season_files, "SEASON_AUDIO_VERSION", season_files.SEASON_AUDIO_VERSION + 1)
                monkeypatch.setattr(
                    season_files, "SEASON_AUDIO_ANSWER_VERSION", season_files.SEASON_AUDIO_ANSWER_VERSION + 1
                )
            ctx = season_context(store, s3[0], redo_older=asked == "redo", force=asked == "re-detect")
            pipeline_detectors.run_detector(ctx, store.get_file(s3[0]), season_spec(), gpu=None, gpu_device_path=None,
                                   phase=lambda _t: None, cancel_check=None, pause_check=None)  # fmt: skip
        rec = store.get_file(s3[0])
        (answer,) = store.get_evidence(rec.id)
        assert round(answer.end_ms / 1000) == 14
        assert "+" in store.get_detector_run(rec.id, Source.SEASON_AUDIO)  # it waits for the other seasons

    def test_a_short_stretch_after_a_cold_open_isnt_taken_for_the_first_part(self, store, show):
        def after_cold_open(path: str) -> np.ndarray:
            body = noise(zlib.crc32(os.path.basename(path).encode()), N_POINTS)
            Plant(TITLES, 12.0, 14.0).into(body, 0)
            Plant(REST, 36.0 + int(re.search(r"E(\d\d)", path).group(1)), 6.0).into(body, 0)
            return body

        s1, s2, s3 = show(1), show(2), show(3)
        with Audio(points=after_cold_open):
            _fingerprint_seasons(store, s1, s2)
            assert _publish(store, s3[0])[0] == (12, 26)

    def test_a_lone_episode_matched_with_the_previous_season_only_gets_its_hint(self, store, show):
        s1, s2 = show(1), show(2)
        (new,) = show(3, 1)
        with Audio(points=_episode_points):
            _fingerprint_seasons(store, s1, s2)
            assert _publish(store, new)[0] is None
        (hint,) = store.get_evidence(store.get_file(new).id)
        assert hint.source is Source.SEASON_AUDIO_PREVIOUS and round(hint.end_ms / 1000) == 14

    def test_a_replaced_file_of_another_season_isnt_read_from_its_old_fingerprint(self, store, show):
        s1, s2, s3 = show(1, 1), show(2, 1), show(3)
        with Audio(points=_episode_points):
            _fingerprint_seasons(store, s1, s2)
            Path(s1[0]).write_bytes(b"another release")
            assert _publish(store, s3[0])[0] is None

    def test_other_seasons_that_cant_be_read_now_are_asked_again_by_the_next_episode(self, store, show, monkeypatch):
        s1, s2, s3 = show(1), show(2), show(3)
        with Audio(points=_episode_points):
            _fingerprint_seasons(store, s1, s2)
            ctx = season_context(store, s3[0])
            ctx.seasons = SeasonCache(ttl_s=3600.0)
            real, broken = season_files.other_season_files, [True]

            def reading(path, configs, unreadable, listings):
                if broken.pop() if broken else False:
                    unreadable.add(os.path.dirname(s1[0]))
                    return ()
                return real(path, configs, unreadable, listings)

            monkeypatch.setattr(season_members, "other_season_files", reading)
            assert season_members.SeasonView(ctx, s3[0]).other_seasons() == ()
            assert len(season_members.SeasonView(ctx, s3[1]).other_seasons()) == 2

    def test_a_show_in_one_folder_is_asked_for_the_other_seasons_of_each_episode(self, store, tmp_path):
        first, second = _touch(tmp_path / "media" / "tv" / "Show (2002)", "Show - S01E01.mkv", "Show - S02E01.mkv")
        ctx = season_context(store, first)
        ctx.seasons = SeasonCache(ttl_s=3600.0)
        assert season_members.SeasonView(ctx, first).other_seasons() == ((second,),)
        assert season_members.SeasonView(ctx, second).other_seasons() == ((first,),)


def _sped_up_points(path: str) -> np.ndarray:
    """:func:`_episode_points` played 4.3 % fast, which fingerprints like nothing a film-rate release plays."""
    number = int(re.search(r"E(\d\d)", path).group(1))
    body = noise(zlib.crc32(f"25 fps {os.path.basename(path)}".encode()), N_POINTS)
    Plant(31, 0.0, 14.0 * FILM_FPS / PAL_FPS).into(body, 0)
    Plant(32, (24.0 + number) * FILM_FPS / PAL_FPS, 6.0 * FILM_FPS / PAL_FPS).into(body, 0)
    return body


@pytest.mark.parametrize("sharing", [4, 3], ids=["the-season-shares-it", "two-others-share-it"])
def test_a_25_fps_release_in_a_film_rate_season_is_answered_in_its_own_time(store, show, sharing):
    s1, s2, s3 = show(1), show(2), show(3, 4 if sharing == 4 else 7)
    fast = {*s1, *s2, s3[0]}
    rates = {path: PAL_FPS if path in fast else FILM_FPS for path in (*s1, *s2, *s3)}

    def at_film_rate(path: str) -> np.ndarray:
        body = _episode_points(path)
        if path in s3[sharing:]:
            body[: pts(60.0)] = noise(zlib.crc32(os.path.basename(path).encode()), pts(60.0))
        return body

    def points(path: str) -> np.ndarray:
        return _sped_up_points(path) if path in fast else at_film_rate(path)

    with Audio(points=points, rates=rates, retimed=lambda path, _factor: at_film_rate(path)) as audio:
        _fingerprint_seasons(store, s1, s2)
        intro, reason = _publish(store, s3[0], probe=MediaProbe(DUR, (), frame_rate=PAL_FPS))
    assert audio.retimes and {path for path, _ in audio.retimes} == {s3[0]}
    assert (intro, reason) == ((0, 30), "single source (season_audio)")  # 31 s at the season's speed


def test_the_detector_hands_the_pipeline_a_signature_it_finds_current(store, show):
    """The waiting answer's stored signature is the one the due check builds, or every job would ask again."""
    s1 = show(1)
    show(2)
    with Audio(points=_episode_points):
        _publish(store, s1[0])
        ctx = season_context(store, s1[0])
        stored = store.get_detector_run(store.get_file(s1[0]).id, Source.SEASON_AUDIO)
        view = season_members.season_view(ctx, s1[0])
        # Nothing is listed late here: the part for it is there and empty.
        assert stored == f"{view.signature(s1[0])}+{view.other_seasons_signature()}~"
        assert pipeline_detectors._detector_due(ctx, store.get_file(s1[0]), season_spec()) is False


START, CARD = 31, 32


def _talked_over(path: str, *, start_s: float = 0.0, card_at_s: float = 15.0, card_s: float = 4.0) -> np.ndarray:
    """3 s of the titles, a presenter talking over them until the title card's own 4 s: Top Gear's early seasons."""
    body = noise(zlib.crc32(os.path.basename(path).encode()), N_POINTS)
    Plant(START, start_s, 3.0).into(body, 0)
    Plant(CARD, start_s + card_at_s, card_s).into(body, 0)
    return body


class TestOpeningPieces:
    """Stretches at the start of episodes that sound alike the same distance apart, whatever plays between them."""

    @staticmethod
    def _pieces(others: list[np.ndarray], own: np.ndarray | None = None):
        own = _talked_over("/tv/own.mkv") if own is None else own
        return [tuple(round(at) for at in piece[:3]) for piece in season_titles.opening_pieces(own, others)]

    @staticmethod
    def _episodes(count: int, **kwargs) -> list[np.ndarray]:
        return [_talked_over(f"/tv/{n}.mkv", **kwargs) for n in range(count)]

    def test_the_card_after_a_presenters_words_ends_them(self):
        assert self._pieces(self._episodes(2)) == [(0, 15, 19)]

    @pytest.mark.parametrize("later_s", [0.0, 20.0], ids=["both-cut-off", "the-others-cut-off"])
    def test_titles_longer_than_what_is_compared_run_to_their_end(self, later_s):
        """The Pacific: 155 s, where 75 s of each file are compared."""
        own, *others = (noise(n, N_POINTS) for n in range(4))
        for n, body in enumerate((own, *others)):
            Plant(START, later_s if n else 0.0, 150.0).into(body, 0)
        assert self._pieces(others, own) == [(0, 0, 150)]

    def test_another_copy_of_the_episode_tells_nothing(self):
        own = _talked_over("/tv/own.mkv")
        assert self._pieces([own.copy(), own.copy()], own) == []

    def test_two_other_episodes_must_end_alike(self):
        assert self._pieces([*self._episodes(1), noise(9, N_POINTS)]) == []

    @pytest.mark.parametrize(("moved_s", "found"), [(0.2, True), (2.9, True), (3.3, False)])
    def test_the_card_comes_about_as_long_after_the_start_in_every_episode(self, moved_s, found):
        assert bool(self._pieces(self._episodes(3, card_at_s=15.0 + moved_s))) is found

    @pytest.mark.parametrize(("own_start_s", "found"), [(1.6, True), (0.9, False)])
    def test_some_episodes_can_share_the_start_and_others_the_card(self, own_start_s, found):
        """Top Gear S01E07: talked over so soon that no episode shares both."""
        own = self._playing("own", start_s=own_start_s, card_at_s=15.0)
        starts = [self._playing(f"start-{n}", start_s=3.0) for n in range(2)]
        cards = [self._playing(f"card-{n}", card_at_s=16.0) for n in range(2)]
        assert self._pieces([*starts, *cards], own) == ([(0, 15, 19)] if found else [])

    def test_a_name_beside_other_words_doesnt_count_when_no_episode_shares_both_ends(self):
        """Betty S01E06: "previously on", after the rating card every episode opens on."""
        (piece,) = [season_titles.OpeningPiece(0.0, 11.6, 16.6, 2, start_shared_too=False)]
        assert season_titles.titles_by_name([piece], title_text.NameShown([], [12.5])) is None
        assert season_titles.titles_by_name([piece], title_text.NameShown([12.5], [])) is not None

    def test_a_card_after_a_start_no_other_episode_shares_is_no_answer(self):
        """The scene an episode opens on can end on the card of the titles."""
        own = self._playing("own", card_at_s=15.0)
        assert self._pieces([self._playing(f"card-{n}", card_at_s=15.0) for n in range(3)], own) == []

    @staticmethod
    def _playing(name: str, *, start_s: float = 0.0, card_at_s: float | None = None) -> np.ndarray:
        """An episode that plays this much of the titles' start, and their card there."""
        body = noise(zlib.crc32(name.encode()), N_POINTS)
        if start_s:
            Plant(START, 0.0, start_s).into(body, 0)
        if card_at_s is not None:
            Plant(CARD, card_at_s, 4.0).into(body, 0)
        return body

    @pytest.mark.parametrize(("start_s", "found"), [(28.0, True), (31.0, False)])
    def test_they_start_within_30_s(self, start_s, found):
        own = _talked_over("/tv/own.mkv", start_s=start_s)
        assert bool(self._pieces(self._episodes(3), own)) is found

    @pytest.mark.parametrize(("card_at_s", "found"), [(5.0, False), (22.0, True), (25.0, False)])
    def test_they_last_10_s_and_leave_no_gap_over_20_s(self, card_at_s, found):
        own = _talked_over("/tv/own.mkv", card_at_s=card_at_s)
        assert bool(self._pieces(self._episodes(3, card_at_s=card_at_s), own)) is found

    def test_another_cut_only_two_episodes_play_comes_before_what_the_season_shares(self):
        """Futurama S06E15, E19 and E20 play 28 s; the other 22 share 12 s of it."""

        def cut(n: int, length_s: float) -> np.ndarray:
            body = noise(900 + n, N_POINTS)
            Plant(TITLES, 0.0, length_s).into(body, 0)
            return body

        own, others = cut(0, 28.0), [cut(n, 28.0 if n < 3 else 12.0) for n in range(1, 9)]
        assert [round(p.end_s) for p in season_titles.opening_pieces(own, others)][:1] == [28]
        assert {round(p.end_s) for p in season_titles.opening_pieces(own, others)} == {12, 28}

    def test_silence_isnt_an_opening(self):
        silent = [e.copy() for e in self._episodes(3)]
        for body in silent:
            body[: pts(19.0)] = SIL
        assert self._pieces(silent[1:], silent[0]) == []


class TestTitlesByName:
    PIECES = [season_titles.OpeningPiece(1.0, 15.0, 19.0), season_titles.OpeningPiece(1.0, 1.0, 12.0)]

    @pytest.mark.parametrize(
        ("shown_at", "end_s"),
        [([17.5], 19.0), ([14.0], 19.0), ([21.0], 19.0), ([13.9], 12.0), ([5.0], 12.0), ([5.0, 17.5], 19.0),
         ([21.5], None), ([], None)],
        ids=["on-the-card", "a-second-early", "2-s-after", "after-the-first", "in-the-first", "both", "later", "never"],
    )  # fmt: skip
    def test_the_last_piece_that_shows_it_ends_them(self, shown_at, end_s):
        found = season_titles.titles_by_name(self.PIECES, title_text.NameShown(shown_at, []))
        assert (None if found is None else (found.start_s, found.end_s)) == (None if end_s is None else (1.0, end_s))

    @pytest.mark.parametrize(("shown_at", "end_s"), [(17.5, 19.0), (5.0, None)], ids=["after-a-gap", "in-the-first"])
    def test_other_words_beside_the_name_count_only_after_a_gap(self, shown_at, end_s):
        """Top Gear S07E01's card has BBC THREE's logo; 60 Days In S04E09 opens on "PREVIOUSLY ON 60 DAYS IN"."""
        found = season_titles.titles_by_name(self.PIECES, title_text.NameShown([], [shown_at]))
        assert (None if found is None else found.end_s) == end_s


LATER = 33


def _after_a_scene(path: str, *, at_s: float = 100.0, length_s: float = 9.0) -> np.ndarray:
    """Titles too short for the usual rules, which open the show's files but for season 1's first: a scene comes before
    them there (Top Gear S19E07)."""
    body = noise(zlib.crc32(os.path.basename(path).encode()), N_POINTS)
    Plant(LATER, at_s if "S01E01" in path else 0.0, length_s).into(body, 0)
    return body


class TestTitlesAfterAScene:
    """Stretches later in an episode that others play near their start."""

    @staticmethod
    def _found(*others: np.ndarray, own: np.ndarray | None = None):
        own = _after_a_scene("/tv/S01E01.mkv") if own is None else own
        return [tuple(round(at) for at in piece[1:4]) for piece in season_titles.titles_after_a_scene(own, others)]

    @staticmethod
    def _episodes(count: int, **kwargs) -> list[np.ndarray]:
        return [_after_a_scene(f"/tv/S02E{n}.mkv", **kwargs) for n in range(count)]

    def test_two_other_episodes_must_open_on_them(self):
        assert self._found(*self._episodes(2)) == [(100, 109, 2)]
        assert self._found(*self._episodes(1)) == []

    def test_they_start_where_two_of_the_others_do(self):
        """One plays 5 s more before them."""
        own = _after_a_scene("/tv/S01E01.mkv")
        longer = _after_a_scene("/tv/S02E9.mkv", length_s=1.0)
        longer[: pts(14.0)] = own[pts(95.0) : pts(95.0) + pts(14.0)]
        assert self._found(longer, *self._episodes(2), own=own) == [(100, 109, 3)]
        assert self._found(longer, *self._episodes(1), own=own) == [(100, 109, 2)]

    @pytest.mark.parametrize(("length_s", "found"), [(7.0, [(100, 107, 2)]), (5.0, [])])
    def test_they_last_6_s_or_more(self, length_s, found):
        assert self._found(*self._episodes(2, length_s=length_s)) == found

    @pytest.mark.parametrize(("at_s", "found"), [(1.0, []), (4.0, [(4, 13, 2)]), (150.0, [(150, 159, 2)])])
    def test_they_start_after_2_s(self, at_s, found):
        assert self._found(*self._episodes(2), own=_after_a_scene("/tv/S01E01.mkv", at_s=at_s)) == found

    @pytest.mark.parametrize(("theirs_s", "found"), [(60.0, [(100, 109, 2)]), (90.0, [])])
    def test_the_others_play_them_in_their_first_75_s(self, theirs_s, found):
        others = [noise(n, N_POINTS) for n in (7, 8)]
        for body in others:
            Plant(LATER, theirs_s, 9.0).into(body, 0)
        assert self._found(*others) == found

    def test_titles_the_others_play_on_past_that_run_to_their_end(self):
        assert self._found(
            *self._episodes(2, length_s=100.0), own=_after_a_scene("/tv/S01E01.mkv", length_s=100.0)
        ) == [(100, 200, 2)]

    def test_the_two_most_of_them_play_are_read(self):
        own, others = _after_a_scene("/tv/S01E01.mkv"), self._episodes(4)
        for plant, at_s, count in ((41, 50.0, 2), (42, 200.0, 3), (43, 300.0, 4)):
            Plant(plant, at_s, 9.0).into(own, 0)
            for body in others[:count]:
                Plant(plant, 10.0 + at_s / 10, 9.0).into(body, 0)
        assert self._found(*others, own=own) == [(100, 109, 4), (300, 309, 4)]

    def test_silence_isnt_one(self):
        own, *others = _after_a_scene("/tv/S01E01.mkv"), *self._episodes(2)
        own[pts(100.0) : pts(109.0)] = SIL
        for body in others:
            body[: pts(9.0)] = SIL
        assert self._found(*others, own=own) == []


class TestTitlesEndingAsTheSeasons:
    """An episode whose presenter talks over all but the first moments of the titles, card included."""

    @staticmethod
    def _titles(own: np.ndarray, siblings: list[np.ndarray], *others: np.ndarray):
        found = season_titles.season_titles(own, siblings, others)
        return found and (round(found.start_s), [sorted({round(end_s) for end_s in ends}) for ends in found.ends_s])

    @staticmethod
    def _siblings(count: int, **kwargs) -> list[np.ndarray]:
        return [_talked_over(f"/tv/{n}.mkv", **kwargs) for n in range(count)]

    def test_the_others_that_open_alike_tell_where_theirs_end(self):
        own = _start_only("/tv/own.mkv")
        assert self._titles(own, self._siblings(3)) == (0, [[19], [19], [19]])
        assert self._titles(own, self._siblings(2)) is None  # neither ends alike with two others
        assert self._titles(own, self._siblings(2), _talked_over("/tv/other season.mkv")) == (0, [[19], [19]])
        assert self._titles(own, self._siblings(1), *self._siblings(3)) is None  # one of its own season
        assert self._titles(noise(5, N_POINTS), self._siblings(3)) is None
        assert self._titles(own, self._siblings(3, start_s=3.0)) is None

    def test_a_sibling_is_compared_with_40_episodes_at_most(self):
        unlike = [noise(900 + n, N_POINTS) for n in range(39)]
        own, last = _start_only("/tv/own.mkv"), _talked_over("/tv/other season.mkv")
        assert self._titles(own, self._siblings(2), *unlike[:38], last) == (0, [[19], [19]])
        assert self._titles(own, self._siblings(2), *unlike, last) is None

    @pytest.mark.parametrize(("count", "found"), [(3, (48, [[67], [67], [67]])), (2, None)])
    def test_three_must_open_as_it_goes_on_after_a_scene(self, count, found):
        """Top Gear S03E01."""
        others = [_talked_over("/tv/other season.mkv")]
        assert self._titles(_start_only("/tv/own.mkv", at_s=48.0), self._siblings(count), *others) == found

    def test_the_place_most_of_them_agree_on_counts(self):
        own = _start_only("/tv/own.mkv", at_s=48.0)
        Plant(LOGO, 0.0, 3.0).into(own, 0)
        logo_first = self._siblings(2)
        for body in logo_first:
            Plant(LOGO, 0.0, 3.0).into(body, 0)
        assert self._titles(own, [*logo_first, *self._siblings(5)[2:]]) == (48, [[67], [67], [67]])

    @pytest.mark.parametrize(
        ("shown", "end_s"),
        [(([18.0, 18.5], []), 19.0), (([], [18.0]), 18.5), (([16.0], []), 16.5), (([15.5], []), None),
         (([22.0], []), 22.5), (([22.5], []), None), (([18.0, 40.0], []), 18.5), (([], []), None)],
        ids=["alone", "beside-others", "3-s-before", "earlier", "3-s-after", "later", "up-again-later", "never"],
    )  # fmt: skip
    def test_they_end_when_the_name_goes(self, shown, end_s):
        titles = season_titles.SeasonTitles(0.5, [[12.0, 19.0], [19.0], [30.0]])
        found = season_titles.titles_ending_as_the_seasons(titles, title_text.NameShown(*shown))
        assert found == (None if end_s is None else (0.5, end_s, 2))

    def test_two_of_the_others_must_end_there(self):
        titles = season_titles.SeasonTitles(0.0, [[19.0], [30.0]])
        assert season_titles.titles_ending_as_the_seasons(titles, title_text.NameShown([18.0], [])) is None


def _start_only(path: str, *, at_s: float = 0.0) -> np.ndarray:
    """All a presenter leaves of the titles :func:`_talked_over` has: their first 3 s."""
    body = noise(zlib.crc32(os.path.basename(path).encode()), N_POINTS)
    Plant(START, at_s, 3.0).into(body, 0)
    return body


def _first_part(path: str) -> np.ndarray:
    """A season of six: the first four episodes share the first 12 s of the titles, and the first and the last two the
    card at their end, with a little of what comes before."""
    body, number = (
        noise(zlib.crc32(os.path.basename(path).encode()), N_POINTS),
        int(re.search(r"E(\d+)", os.path.basename(path)).group(1)),
    )
    titles = np.zeros(N_POINTS, dtype=np.uint32)
    Plant(START, 0.0, 12.0).into(titles, 0)
    since, until = round((0.0 if number <= 4 else 6.0) / POINT_S), round(12.0 / POINT_S)
    body[since:until] = titles[since:until]
    if number in (1, 5, 6):
        Plant(CARD, 26.0, 4.0).into(body, 0)
    return body


def _talked_over_in(paths: set[str]):
    """:func:`_talked_over` in these episodes; the others share nothing."""

    def points(path: str) -> np.ndarray:
        return _talked_over(path) if path in paths else noise(zlib.crc32(os.path.basename(path).encode()), N_POINTS)

    return points


def _name_at(*seconds: float):
    """The show's name, alone on the screen at these seconds of every episode."""
    return lambda _path: [["SHOW"] if frame / 2 in seconds else [] for frame in range(60)]


class TestTitlesTheShowsNameConfirms:
    """Episodes whose presenter talks over the titles (:func:`_talked_over`): season audio finds no intro by its usual
    rules, and the frames of the card tell."""

    @pytest.mark.parametrize(("shown_at", "intro"), [(17.5, (0, 19)), (8.0, None), (24.0, None)])
    def test_they_are_published_when_the_name_is_on_the_card(self, store, show, shown_at, intro):
        episodes = show(3)
        with Audio(points=_talked_over, words=_name_at(shown_at)) as audio:
            assert _publish(store, episodes[0])[0] == intro
        ((path, end_s, _how),) = audio.read
        assert path == episodes[0] and end_s == pytest.approx(20.0, abs=0.3)

    @pytest.mark.parametrize(("shown_at", "intro"), [(28.0, (0, 30)), (40.0, None)], ids=["on-the-card", "never"])
    def test_titles_longer_than_the_part_the_season_shares_take_its_place(self, store, show, shown_at, intro):
        """Top Gear S13E07: half the season shares the first 12 s, too short to count, and two others the card at the
        end of the titles, with a little of what comes before."""
        episodes = show(1, episodes=6)
        with Audio(points=_first_part, words=_name_at(shown_at)) as audio:
            assert _publish(store, episodes[0])[0] == intro
            found = store.get_evidence(store.get_file(episodes[0]).id)
            assert [(round(c.end_ms / 1000), c.shows_name) for c in found] == [(30, True) if intro else (12, False)]
            assert [round(end_s) for _path, end_s, _how in audio.read] == [12, 31]
            if intro is None:
                audio.read.clear()
                rec = store.get_file(episodes[0])
                assert season.season_audio_needs_worker(rec, season_context(store, episodes[0])) is False
                season.detect_season_audio(rec, ctx=season_context(store, episodes[0]))
                assert audio.read == []

    def test_their_frames_are_read_a_day_later_when_only_the_first_part_could_be(self, store, show):
        episodes, now = show(1, episodes=6), [datetime(2026, 12, 23, tzinfo=UTC)]
        reads = iter([[], frames.DecodeTimeoutError("timed out")])

        def words(_path: str) -> list[list[str]]:
            read = next(reads)
            if isinstance(read, Exception):
                raise read
            return read

        with Audio(points=_first_part, words=words) as audio:
            assert _publish(store, episodes[0], now=lambda: now[0])[0] is None
            now[0] += timedelta(days=1)
            rec, ctx = store.get_file(episodes[0]), season_context(store, episodes[0], now=lambda: now[0])
            assert season.season_audio_due(rec, ctx) is True
            assert season.season_audio_needs_worker(rec, ctx) is True
            audio.words = _name_at(28.0)
            assert _publish(store, episodes[0], now=lambda: now[0])[0] == (0, 30)

    def test_titles_the_usual_rules_find_arent_read_for_it(self, store, show):
        whole = lambda path: _talked_over(path, card_at_s=3.0, card_s=25.0)  # noqa: E731
        with Audio(points=whole, words=_name_at(17.5)) as audio:
            assert _publish(store, show(3)[0]) == ((0, 28), "single source (season_audio)")
        assert audio.read == []

    @pytest.mark.parametrize(("frame", "intro"), [(16, (100, 109)), (40, None)], ids=["named", "not-named"])
    def test_titles_after_a_scene_are_published_when_the_name_is_on_screen(self, store, show, frame, intro):
        """Two of the season's seven other episodes play them, too few for the usual rules. Only their own frames are
        read, once."""
        episodes = show(1, episodes=8)

        def points(path: str) -> np.ndarray:
            return (
                _after_a_scene(path)
                if path in episodes[:3]
                else noise(zlib.crc32(os.path.basename(path).encode()), N_POINTS)
            )

        words = lambda _path: [["SHOW"] if n == frame else [] for n in range(60)]  # noqa: E731
        with Audio(points=points, words=words) as audio:
            assert _publish(store, episodes[0])[0] == intro
            ((path, end_s, how),) = audio.read
            assert path == episodes[0]
            assert (how["start_s"], end_s) == (pytest.approx(99.0, abs=0.3), pytest.approx(109.0, abs=0.3))
            audio.read.clear()
            assert (
                season.season_audio_needs_worker(store.get_file(episodes[0]), season_context(store, episodes[0]))
                is False
            )
            assert _publish(store, episodes[0])[0] == intro
            assert audio.read == []

    def test_a_second_stretch_is_read_when_the_first_doesnt_show_the_name(self, store, show):
        """A network's logo that more of the others open on comes before the titles."""
        episodes = show(1, episodes=9)

        def points(path: str) -> np.ndarray:
            body = noise(zlib.crc32(os.path.basename(path).encode()), N_POINTS)
            own = path == episodes[0]
            if path in episodes[:4]:
                Plant(LOGO, 50.0 if own else 0.0, 8.0).into(body, 0)
            if path in episodes[:3]:
                Plant(LATER, 100.0 if own else 40.0, 9.0).into(body, 0)
            return body

        with Audio(points=points, words=lambda _path: [["SHOW"]] if len(audio.read) == 2 else [[]]) as audio:
            assert _publish(store, episodes[0])[0] == (100, 109)
            assert [round(how["start_s"]) for _path, _end_s, how in audio.read] == [49, 99]

    def test_titles_talked_over_to_their_end_go_by_the_seasons_other_episodes(self, store, show):
        """Top Gear S01E02."""
        episodes = show(1, episodes=5)
        points = lambda path: _start_only(path) if path == episodes[0] else _talked_over(path)  # noqa: E731
        with Audio(points=points, words=_name_at(17.5, 18.0)) as audio:
            assert _publish(store, episodes[0])[0] == (0, 18)
            ((_path, end_s, how),) = audio.read
            assert (how["start_s"], end_s) == (0.0, pytest.approx(20.0, abs=0.3))  # to 3 s past where the others end

    def test_so_do_those_that_follow_a_scene(self, store, show):
        """Top Gear S03E01. Only the frames from the titles on are read."""
        episodes = show(1, episodes=5)
        points = lambda path: _start_only(path, at_s=48.0) if path == episodes[0] else _talked_over(path)  # noqa: E731
        with Audio(points=points, words=_name_at(18.0, 18.5)) as audio:
            assert _publish(store, episodes[0])[0] == (48, 66)
            ((_path, end_s, how),) = audio.read
            assert (how["start_s"], end_s) == (pytest.approx(47.0, abs=0.3), pytest.approx(68.0, abs=0.3))

    def test_reading_is_a_workers_job_done_once(self, store, show):
        episodes = show(3)
        with Audio(points=_talked_over, words=_name_at(17.5)) as audio:
            assert _publish(store, episodes[1])[0] == (0, 19)
            audio.read.clear()
            assert (
                season.season_audio_needs_worker(store.get_file(episodes[1]), season_context(store, episodes[1]))
                is False
            )
            assert _publish(store, episodes[1])[0] == (0, 19)
        assert audio.read == []

    def test_a_re_detect_reads_them_again(self, store, show):
        episodes = show(3)
        with Audio(points=_talked_over, words=_name_at(17.5)) as audio:
            assert _publish(store, episodes[1])[0] == (0, 19)
            audio.words = _name_at(40.0)
            assert season.season_audio_needs_worker(
                store.get_file(episodes[1]), season_context(store, episodes[1], force=True)
            )
            assert _publish(store, episodes[1], force=True)[0] is None

    def test_an_episode_needs_a_worker_until_its_frames_are_read(self, store, show):
        episodes = show(3)
        with Audio(points=_talked_over, words=_name_at(17.5)):
            _fingerprint_seasons(store, episodes)
            member = store.get_file(episodes[1])
            assert season.season_audio_needs_worker(member, season_context(store, episodes[1])) is True

    @pytest.mark.parametrize("force", [False, True])
    def test_frames_that_cant_be_read_are_read_again_a_day_later(self, store, show, force):
        episodes, now = show(3), [datetime(2026, 12, 23, tzinfo=UTC)]

        def unreadable(_path):
            raise frames.DecodeTimeoutError("timed out")

        with Audio(points=_talked_over, words=unreadable) as audio:
            assert _publish(store, episodes[0], now=lambda: now[0])[0] is None
            audio.words = _name_at(17.5)
            now[0] += timedelta(hours=23)
            assert _due(store, episodes[0], now=lambda: now[0]) is False
            now[0] += timedelta(hours=1)
            assert _due(store, episodes[0], now=lambda: now[0]) is True
            assert _publish(store, episodes[0], now=lambda: now[0])[0] == (0, 19)
            audio.words = unreadable
            assert _publish(store, episodes[0], now=lambda: now[0], force=force)[0] == (0, 19)  # what was read stands
            now[0] += timedelta(days=30)
            assert _due(store, episodes[0], now=lambda: now[0]) is False

    def test_a_season_however_far_off_is_compared(self, store, show):
        """Top Gear S09E03: a later broadcast's file, with that broadcast's titles."""
        own, between, far = show(1), [show(n, 1) for n in range(2, 11)], show(11)
        plays = {own[0], *far}
        with Audio(points=_talked_over_in(plays), words=_name_at(17.5)):
            _fingerprint_seasons(store, *between, far)
            assert _publish(store, own[0])[0] == (0, 19)

    def test_a_season_with_two_episodes_asks_the_shows_other_seasons(self, store, show):
        s1, s2 = show(1, episodes=2), show(2, episodes=4)
        with Audio(points=_talked_over, words=_name_at(17.5)) as audio:
            assert _publish(store, s1[0])[0] is None
            assert audio.read == [] and _due(store, s1[0]) is False
            _fingerprint_seasons(store, s2)
            assert _due(store, s1[0]) is True
            assert season.season_audio_needs_worker(store.get_file(s1[0]), season_context(store, s1[0])) is True
            assert _publish(store, s1[0])[0] == (0, 19)
            assert _due(store, s1[0]) is False

    def test_every_episode_of_the_other_seasons_is_compared(self, store, show):
        """Top Gear S05E02: no other episode of its season shares the card, and few of the next do."""
        s1, s2 = show(1, episodes=4), show(2, episodes=8)
        ninth = s2[7].replace("E08", "E09")
        assert season_files.sample([*s2, ninth]) == season_files.sample(s2)
        alike = {s1[0], s2[0], ninth}
        with Audio(points=_talked_over_in(alike), words=_name_at(17.5)):
            _fingerprint_seasons(store, s2)
            assert _publish(store, s1[0])[0] is None
            assert _due(store, s1[0]) is False
            assert ninth in show(2, episodes=9)
            _fingerprint_seasons(store, s2)
            assert _due(store, s1[0]) is True
            assert _publish(store, s1[0])[0] == (0, 19)
        (answer,) = store.get_evidence(store.get_file(s1[0]).id)
        assert (answer.origin, answer.confidence) == ("2/3", pytest.approx(2 / 3))

    def test_a_season_added_later_is_asked(self, store, show):
        s1 = show(1, episodes=2)
        with Audio(points=_talked_over, words=_name_at(17.5)):
            assert _publish(store, s1[0])[0] is None
            assert _due(store, s1[0]) is False
            _fingerprint_seasons(store, show(2, episodes=2))
            assert _publish(store, s1[0])[0] == (0, 19)
        (answer,) = store.get_evidence(store.get_file(s1[0]).id)
        assert (answer.origin, answer.confidence) == ("3/3", 1.0)

    @pytest.mark.parametrize(("shown_at", "intro"), [(17.5, (0, 19)), (40.0, None)], ids=["named", "not-named"])
    def test_an_episode_due_again_isnt_read_again(self, store, show, shown_at, intro):
        s1 = show(1)
        with Audio(points=_talked_over, words=_name_at(shown_at)) as audio:
            assert _publish(store, s1[0])[0] == intro
            assert len(audio.read) == 1
            _fingerprint_seasons(store, show(2))
            audio.read.clear()
            assert _due(store, s1[0]) is (intro is None)
            assert season.season_audio_needs_worker(store.get_file(s1[0]), season_context(store, s1[0])) is False
            assert _publish(store, s1[0])[0] == intro
            assert audio.read == [] and _due(store, s1[0]) is False

    def test_titles_named_before_stand_while_a_longer_cut_cant_be_read(self, store, show):
        """A re-detect after new episodes that share 29 s with this one, past the frames that were read."""
        s1 = show(1)
        longer = lambda path: _talked_over(path) if "S01E0" in path and path != s1[0] else _cut(path)  # noqa: E731

        def _cut(path: str) -> np.ndarray:
            body = _talked_over(path)
            Plant(TITLES, 24.0, 5.0).into(body, 0)
            return body

        def unreadable(_path):
            raise frames.DecodeTimeoutError("timed out")

        with Audio(points=longer, words=_name_at(17.5)) as audio:
            assert _publish(store, s1[0])[0] == (0, 19)
            _fingerprint_seasons(store, show(2))
            audio.words = unreadable
            assert season.season_audio_needs_worker(store.get_file(s1[0]), season_context(store, s1[0])) is True
            now = [datetime(2026, 12, 23, tzinfo=UTC)]
            assert _publish(store, s1[0], force=True, now=lambda: now[0])[0] == (0, 19)
            audio.words = _name_at(17.5, 27.0)
            now[0] += timedelta(days=1)
            assert _publish(store, s1[0], now=lambda: now[0])[0] == (0, 29)

    def test_a_season_of_two_with_no_other_season_is_never_read(self, store, show):
        episodes = show(1, episodes=2)
        with Audio(points=_talked_over, words=_name_at(17.5)) as audio:
            assert _publish(store, episodes[0])[0] is None
            rec = store.get_file(episodes[0])
            assert season.season_audio_needs_worker(rec, season_context(store, episodes[0])) is False
        assert audio.read == []
