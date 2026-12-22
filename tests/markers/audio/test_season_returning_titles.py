"""An opening whose titles stop for clips of the episode and then go on (Top Gear: 0-17 s, clips, 27-32 s): season
audio finds the first part, under 20 s, which alone reads like a logo. The whole of it counts once at least two other
seasons of the show open on both parts."""

from __future__ import annotations

import os
import re
import zlib
from pathlib import Path

import numpy as np
import pytest

from media_preview_generator.markers import pipeline
from media_preview_generator.markers.audio import season
from media_preview_generator.markers.audio.matcher import IntroSegment
from media_preview_generator.markers.decide import UNCONFIRMED_OPENING_REASON, DecisionStatus
from media_preview_generator.markers.models import FileIdentity, MarkerType, Source
from media_preview_generator.markers.season_cache import SeasonCache
from media_preview_generator.servers.base import Library, ServerType
from tests.markers.audio.helpers import N_POINTS, SEASON_RAW, SIL, Audio, Plant, near, noise, pts, season_spec
from tests.markers.fakes import ready_publisher, server_config
from tests.markers.pipeline_helpers import _ctx, _registry, _run

TITLES, REST, LOGO = 21, 22, 23
OPENING = IntroSegment(0.0, 14.0, 4)


def _files(*plants: Plant, episodes: int = 5):
    files = [f"/tv/Show/Season 01/Show - S01E{e:02d}.mkv" for e in range(1, episodes + 1)]
    points = {}
    for i, path in enumerate(files):
        points[path] = noise(500 + i, pts(200.0))
        for plant in plants:
            plant.into(points[path], i)
    return files, points


def _whole(*plants: Plant, episodes: int = 5):
    files, points = _files(*plants, episodes=episodes)
    return season.opening_with_return(files[0], OPENING, files, points)


class TestOpeningWithReturn:
    def test_titles_that_go_on_after_clips_are_one_opening(self):
        # The clips last another time in each episode, as they do in Top Gear.
        whole = _whole(Plant(TITLES, 0.0, 14.0), Plant(REST, (25.0, 27.0, 23.0, 26.0, 24.0), 6.0))
        assert near(whole, 0.0, 31.0)
        assert whole.support == 4

    @pytest.mark.parametrize(("own_gap_s", "their_gap_s", "found"), [(19, 19, True), (22, 10, False), (10, 22, False)])
    def test_the_titles_go_on_within_20_s_in_both_episodes(self, own_gap_s, their_gap_s, found):
        rest = Plant(REST, (14.0 + own_gap_s, *[14.0 + their_gap_s] * 4), 7.0)
        assert (_whole(Plant(TITLES, 0.0, 14.0), rest) is not None) is found

    @pytest.mark.parametrize(("length_s", "found"), [(6.0, True), (4.0, False)])
    def test_the_rest_of_the_titles_lasts_5_s_or_more(self, length_s, found):
        assert (_whole(Plant(TITLES, 0.0, 14.0), Plant(REST, 25.0, length_s)) is not None) is found

    @pytest.mark.parametrize(("episodes", "with_rest", "found"), [(5, 2, True), (6, 2, False), (6, 3, True), (3, 1, False), (2, 1, False)])  # fmt: skip
    def test_two_episodes_and_half_of_those_with_the_titles_share_the_rest(self, episodes, with_rest, found):
        rest = Plant(REST, tuple(25.0 if i <= with_rest else None for i in range(episodes)), 6.0)
        assert (_whole(Plant(TITLES, 0.0, 14.0), rest, episodes=episodes) is not None) is found

    def test_an_episode_without_the_titles_has_no_say(self):
        titles = Plant(TITLES, (0.0, 0.0, 0.0, None, None, None, None), 14.0)
        rest = Plant(REST, (25.0,) * 7, 6.0)
        whole = _whole(titles, rest, episodes=7)
        assert near(whole, 0.0, 31.0) and whole.support == 2

    @pytest.mark.parametrize(("rest_s", "found"), [(6.5, True), (5.3, False)])
    def test_both_parts_together_last_20_s(self, rest_s, found):
        rest = Plant(REST, (14.3, 24.0, 25.0, 26.0, 27.0), rest_s)
        assert (_whole(Plant(TITLES, 0.0, 14.0), rest) is not None) is found

    def test_silence_after_the_titles_is_no_part_of_them(self):
        files, points = _files(Plant(TITLES, 0.0, 14.0))
        for path in files:
            points[path][pts(20.0) : pts(30.0)] = SIL
        assert season.opening_with_return(files[0], OPENING, files, points) is None

    def test_an_opening_that_ends_there_stays_as_it_is(self):
        assert _whole(Plant(TITLES, 0.0, 14.0)) is None


class TestOpensAlike:
    @staticmethod
    def _alike(at: float = 0.0, length_s: float = 14.0, rest_at: float | None = 25.0) -> bool:
        own, other = noise(1, pts(200.0)), noise(2, pts(200.0))
        Plant(TITLES, 0.0, 14.0).into(own, 0)
        Plant(REST, 27.0, 6.0).into(own, 0)
        titles = noise(TITLES, pts(14.0))[: pts(length_s)]
        other[pts(at) : pts(at) + len(titles)] = titles
        if rest_at is not None:
            Plant(REST, at + rest_at, 6.0).into(other, 0)
        return season.opens_alike(own, OPENING, other)

    @pytest.mark.parametrize(("at", "alike"), [(0.0, True), (6.0, True), (9.5, True), (11.0, False), (60.0, False)])
    def test_the_other_file_holds_the_titles_in_its_first_10_s(self, at, alike):
        assert self._alike(at) is alike

    @pytest.mark.parametrize(("length_s", "alike"), [(14.0, True), (9.0, True), (8.2, False)])
    def test_most_of_the_first_part_is_there(self, length_s, alike):
        assert self._alike(length_s=length_s) is alike

    @pytest.mark.parametrize(("rest_at", "alike"), [(33.0, True), (36.0, False), (None, False)])
    def test_the_rest_of_the_titles_follows_within_20_s(self, rest_at, alike):
        assert self._alike(rest_at=rest_at) is alike


def _touch(folder: Path, *names: str) -> list[str]:
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        (folder / name).write_bytes(b"x")
    return [str(folder / name) for name in names]


class TestOtherSeasonFiles:
    def test_three_files_spread_over_each_other_season_the_nearest_season_first(self, tmp_path):
        show = tmp_path / "Show"
        seasons = {n: _touch(show / f"Season {n:02d}", *(f"Show - S{n:02d}E{e:02d}.mkv" for e in range(1, 9))) for n in (1, 2, 3, 5)}  # fmt: skip
        found = season.other_season_files(seasons[3][0], ())
        assert found == tuple((seasons[n][2], seasons[n][4], seasons[n][6]) for n in (2, 1, 5))

    def test_a_short_season_gives_what_it_has(self, tmp_path):
        (own,) = _touch(tmp_path / "Show" / "Season 01", "Show - S01E01.mkv")
        (other,) = _touch(tmp_path / "Show" / "Season 02", "Show - S02E01.mkv")
        assert season.other_season_files(own, ()) == ((other,),)

    def test_specials_are_neither_asked_for_nor_counted(self, tmp_path):
        (own,) = _touch(tmp_path / "Show" / "Season 01", "Show - S01E01.mkv", )  # fmt: skip
        (special,) = _touch(tmp_path / "Show" / "Specials", "Show - S00E01.mkv")
        assert season.other_season_files(own, ()) == ()
        assert season.other_season_files(special, ()) == ()

    def test_a_show_kept_in_one_folder_is_split_by_the_names(self, tmp_path):
        own, second, third, _special, _bare = _touch(
            tmp_path / "Show", "Show - S01E01.mkv", "Show - S02E01.mkv", "Show - S03E01.mkv", "Show - S00E01.mkv", "Show - 101.mkv"
        )  # fmt: skip
        assert season.other_season_files(own, ()) == ((second,), (third,))

    def test_a_season_split_over_disks_is_one_season(self, tmp_path):
        disks = [tmp_path / f"disk{n}" / "TV" for n in (1, 2)]
        (own,) = _touch(disks[0] / "Show {tvdb-1}" / "Season 01", "Show - S01E01.mkv")
        (here,) = _touch(disks[0] / "Show {tvdb-1}" / "Season 02", "Show - S02E01.mkv")
        (there,) = _touch(disks[1] / "Show {tvdb-1}" / "Season 02", "Show - S02E02.mkv")
        config = server_config("plex-1", ServerType.PLEX, libraries=[Library("1", "TV", tuple(map(str, disks)))])
        assert season.other_season_files(own, [config]) == ((here, there),)

    def test_a_file_whose_name_carries_no_season_has_no_other_seasons(self, tmp_path):
        (own,) = _touch(tmp_path / "Show" / "Season 01", "Show - Pilot.mkv")
        _touch(tmp_path / "Show" / "Season 02", "Show - S02E01.mkv")
        assert season.other_season_files(own, ()) == ()


def _episode_points(path: str) -> np.ndarray:
    """Titles at 0-14 s, clips of another length in each episode, and the rest of the titles for 6 s."""
    number = int(re.search(r"E(\d\d)", path).group(1))
    body = noise(zlib.crc32(os.path.basename(path).encode()), N_POINTS)
    Plant(TITLES, 0.0, 14.0).into(body, 0)
    Plant(REST, 24.0 + number, 6.0).into(body, 0)
    return body


def _logo_season(*seasons: int):
    """Every season as :func:`_episode_points`, but these open with another sound than the titles."""

    def points(path: str) -> np.ndarray:
        body = _episode_points(path)
        if int(re.search(r"S(\d\d)E", path).group(1)) in seasons:
            Plant(LOGO, 0.0, 14.0).into(body, 0)
        return body

    return points


def _one_logo_in_every_season(path: str) -> np.ndarray:
    """A network's logo at 0-14 s of every season, and after the cold open a stretch only the season's episodes share."""
    number, episode = (int(n) for n in re.search(r"S(\d\d)E(\d\d)", path).groups())
    body = noise(zlib.crc32(os.path.basename(path).encode()), N_POINTS)
    Plant(LOGO, 0.0, 14.0).into(body, 0)
    Plant(100 + number, 24.0 + episode, 6.0).into(body, 0)
    return body


@pytest.fixture
def show(tmp_path):
    def make(season_no: int, episodes: int = 4) -> list[str]:
        folder = tmp_path / "media" / "tv" / "Show (2002) {tvdb-1}" / f"Season {season_no:02d}"
        folder.mkdir(parents=True, exist_ok=True)
        paths = [folder / f"Show (2002) - S{season_no:02d}E{e:02d}.mkv" for e in range(1, episodes + 1)]
        for e, path in enumerate(paths, 1):
            if not path.exists():
                path.write_bytes(b"x" * (100 + e))
        return [str(path) for path in paths]

    return make


def _context(store, path, **kwargs):
    return _ctx(store, _registry(path, ServerType.PLEX), detectors=(season_spec(),), settings_raw=SEASON_RAW, **kwargs)


def _publish(store, path, **kwargs):
    """One episode's whole run, and its intro as (start s, end s), None when none is published."""
    publisher = ready_publisher()
    _run(_context(store, path, **kwargs), path, {"plex-1": publisher}, stage="process")
    rec = store.get_file(path)
    decision = store.get_decisions(rec.id)[MarkerType.INTRO]
    if decision.status is not DecisionStatus.DECIDED:
        return None, decision.reason
    (marker,) = store.get_markers(rec.id)[MarkerType.INTRO]
    return (round(marker.start_ms / 1000), round(marker.end_ms / 1000)), decision.reason


def _due(store, path, **kwargs) -> bool:
    return season.season_audio_due(store.get_file(path), _context(store, path, **kwargs))


def _fingerprint(store, *seasons: list[str]) -> None:
    """Each season's first episode run, which fingerprints the whole season."""
    for paths in seasons:
        _publish(store, paths[0])


class TestTheDetector:
    def test_the_whole_opening_is_published_with_no_online_answer_once_two_other_seasons_open_alike(self, store, show):
        s1, s2, s3 = show(1), show(2), show(3)
        with Audio(points=_episode_points):
            _fingerprint(store, s1, s2)
            assert _publish(store, s3[0]) == ((0, 31), "single source (season_audio)")

    @pytest.mark.parametrize("others_alike", [0, 1])
    def test_fewer_other_seasons_leave_it_unconfirmed(self, store, show, others_alike):
        s1, s2, s3 = show(1), show(2), show(3)
        with Audio(points=_logo_season(*(1, 2)[others_alike:])):
            _fingerprint(store, s1, s2)
            assert _publish(store, s3[0]) == (None, UNCONFIRMED_OPENING_REASON)

    def test_a_logo_that_opens_every_season_doesnt_make_what_follows_it_an_intro(self, store, show):
        s1, s2, s3 = show(1), show(2), show(3)
        with Audio(points=_one_logo_in_every_season):
            _fingerprint(store, s1, s2)
            assert _publish(store, s3[0]) == (None, UNCONFIRMED_OPENING_REASON)

    def test_an_episode_checked_before_the_other_seasons_gets_it_the_next_time(self, store, show):
        s1, s2, s3 = show(1), show(2), show(3)
        with Audio(points=_episode_points):
            assert _publish(store, s1[0]) == (None, UNCONFIRMED_OPENING_REASON)
            assert _due(store, s1[0]) is False  # nothing changed
            _fingerprint(store, s2)
            assert _publish(store, s1[0]) == (None, UNCONFIRMED_OPENING_REASON)  # one other season only
            assert _due(store, s1[0]) is False
            _fingerprint(store, s3)
            assert _due(store, s1[0]) is True
            assert season.season_audio_needs_worker(store.get_file(s1[0]), _context(store, s1[0])) is False
            assert _publish(store, s1[0])[0] == (0, 31)
            assert _due(store, s1[0]) is False

    def test_an_answer_that_waits_for_no_other_season_isnt_asked_again_when_one_arrives(self, store, show):
        def later_intro(path: str) -> np.ndarray:
            body = noise(zlib.crc32(os.path.basename(path).encode()), N_POINTS)
            Plant(TITLES, 60.0, 40.0).into(body, 0)
            return body

        s1, s2 = show(1), show(2)
        with Audio(points=later_intro):
            assert _publish(store, s1[0])[0] == (60, 100)
            _fingerprint(store, s2)
            assert _due(store, s1[0]) is False

    def test_a_waiting_answer_of_an_earlier_version_is_held_until_a_redo(self, store, show, monkeypatch):
        s1, s2, s3 = show(1), show(2), show(3)
        with Audio(points=_episode_points):
            _publish(store, s1[0])
            _fingerprint(store, s2, s3)
            monkeypatch.setattr(season, "SEASON_AUDIO_VERSION", season.SEASON_AUDIO_VERSION + 1)
            assert _due(store, s1[0]) is False
            assert _due(store, s1[0], redo_older=True) is True

    def test_it_stays_once_the_other_seasons_are_gone(self, store, show):
        s1, s2, s3 = show(1), show(2), show(3)
        with Audio(points=_episode_points):
            _fingerprint(store, s1, s2)
            assert _publish(store, s3[0])[0] == (0, 31)
            for path in (*s1, *s2):
                os.remove(path)
            *_, new = show(3, 5)  # a new episode makes the season's answers due again
            assert _due(store, s3[0]) is True
            assert _publish(store, s3[0])[0] == (0, 31)
            assert _publish(store, new) == (None, UNCONFIRMED_OPENING_REASON)  # it never had the other seasons

    @pytest.mark.parametrize("asked", ["redo", "re-detect"])
    def test_a_redo_and_a_re_detect_ask_the_other_seasons_again(self, store, show, monkeypatch, asked):
        s1, s2, s3 = show(1), show(2), show(3)
        with Audio(points=_episode_points):
            _fingerprint(store, s1, s2)
            assert _publish(store, s3[0])[0] == (0, 31)
            for path in (*s1, *s2):
                os.remove(path)
            if asked == "redo":  # of an answer an earlier version made
                monkeypatch.setattr(season, "SEASON_AUDIO_VERSION", season.SEASON_AUDIO_VERSION + 1)
                monkeypatch.setattr(season, "SEASON_AUDIO_ANSWER_VERSION", season.SEASON_AUDIO_ANSWER_VERSION + 1)
            ctx = _context(store, s3[0], redo_older=asked == "redo", force=asked == "re-detect")
            pipeline._run_detector(ctx, store.get_file(s3[0]), season_spec(), gpu=None, gpu_device_path=None,
                                   phase=lambda _t: None, cancel_check=None, pause_check=None)  # fmt: skip
        (answer,) = store.get_evidence(store.get_file(s3[0]).id)
        assert round(answer.end_ms / 1000) == 14

    def test_a_short_stretch_after_a_cold_open_isnt_taken_for_the_first_part(self, store, show):
        def after_cold_open(path: str) -> np.ndarray:
            body = noise(zlib.crc32(os.path.basename(path).encode()), N_POINTS)
            Plant(TITLES, 6.0, 14.0).into(body, 0)
            Plant(REST, 30.0 + int(re.search(r"E(\d\d)", path).group(1)), 6.0).into(body, 0)
            return body

        s1, s2, s3 = show(1), show(2), show(3)
        with Audio(points=after_cold_open):
            _fingerprint(store, s1, s2)
            assert _publish(store, s3[0])[0] == (6, 20)

    def test_a_lone_episode_matched_with_the_previous_season_only_gets_its_hint(self, store, show):
        s1, s2 = show(1), show(2)
        (new,) = show(3, 1)
        with Audio(points=_episode_points):
            _fingerprint(store, s1, s2)
            assert _publish(store, new)[0] is None
        (hint,) = store.get_evidence(store.get_file(new).id)
        assert hint.source is Source.SEASON_AUDIO_PREVIOUS and round(hint.end_ms / 1000) == 14

    def test_a_replaced_file_of_another_season_isnt_read_from_its_old_fingerprint(self, store, show):
        s1, s2, s3 = show(1, 1), show(2, 1), show(3)
        with Audio(points=_episode_points):
            _fingerprint(store, s1, s2)
            Path(s1[0]).write_bytes(b"another release")
            assert _publish(store, s3[0])[0] is None

    def test_other_seasons_that_cant_be_read_now_are_asked_again_by_the_next_episode(self, store, show, monkeypatch):
        s1, s2, s3 = show(1), show(2), show(3)
        with Audio(points=_episode_points):
            _fingerprint(store, s1, s2)
            ctx = _context(store, s3[0])
            ctx.seasons = SeasonCache(ttl_s=3600.0)
            real, broken = season.other_season_files, [True]

            def reading(path, configs, unreadable, listings):
                if broken.pop() if broken else False:
                    unreadable.add(os.path.dirname(s1[0]))
                    return ()
                return real(path, configs, unreadable, listings)

            monkeypatch.setattr(season, "other_season_files", reading)
            assert season._SeasonView(ctx, s3[0]).other_seasons() == ()
            assert len(season._SeasonView(ctx, s3[1]).other_seasons()) == 2

    def test_a_show_in_one_folder_is_asked_for_the_other_seasons_of_each_episode(self, store, tmp_path):
        first, second = _touch(tmp_path / "media" / "tv" / "Show (2002)", "Show - S01E01.mkv", "Show - S02E01.mkv")
        ctx = _context(store, first)
        ctx.seasons = SeasonCache(ttl_s=3600.0)
        assert season._SeasonView(ctx, first).other_seasons() == ((second,),)
        assert season._SeasonView(ctx, second).other_seasons() == ((first,),)


class TestAtTheSeasonsSpeed:
    def test_the_parts_are_matched_at_the_seasons_speed_and_answered_in_the_files_own_time(self, store, show, monkeypatch):  # fmt: skip
        """A 25 fps release in a film-rate season: its own seconds are 0.96 of the ones it is matched in."""
        s1, s2, s3 = show(1), show(2), show(3)
        factor = 0.96
        with Audio(points=_episode_points):
            _fingerprint(store, s1, s2)
            ctx = _context(store, s3[0])
            rec = store.upsert_file(FileIdentity(s3[0], os.stat(s3[0]).st_size, os.stat(s3[0]).st_mtime_ns),
                                    duration_ms=1_000_000, season_key=os.path.dirname(s3[0]), is_movie=False)  # fmt: skip
            matched = {path: _episode_points(path) for path in s3}
            clock = season.SeasonClock(24.0, {s3[0]: factor})
            matching = season._Matching(s3, matched, clock, Source.SEASON_AUDIO)
            asked, first_parts, whole_of = [], [], season.opening_with_return
            monkeypatch.setattr(
                season, "opening_with_return", lambda *args: first_parts.append(args[1]) or whole_of(*args)
            )
            monkeypatch.setattr(season, "opens_alike", lambda points, opening, other: asked.append(opening) or True)
            own = IntroSegment(0.0, 14.0 * factor, 3)
            segment, waits_for = season._whole_opening(ctx, rec, season._season_view(ctx, s3[0]), matching, matched[s3[0]], own)  # fmt: skip
        assert waits_for is None
        assert first_parts[0].end_s == pytest.approx(14.0)
        assert near(segment, 0.0, 31.0 * factor)
        assert asked == [own, own]  # the other seasons are compared as this file plays


def test_the_detector_hands_the_pipeline_a_signature_it_finds_current(store, show):
    """The waiting answer's stored signature is the one the due check builds, or every job would ask again."""
    s1 = show(1)
    show(2)
    with Audio(points=_episode_points):
        _publish(store, s1[0])
        ctx = _context(store, s1[0])
        stored = store.get_detector_run(store.get_file(s1[0]).id, Source.SEASON_AUDIO)
        view = season._season_view(ctx, s1[0])
        assert stored == f"{view.signature(s1[0])}+{view.other_seasons_signature()}"
        assert pipeline._detector_due(ctx, store.get_file(s1[0]), season_spec()) is False
