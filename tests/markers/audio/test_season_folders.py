"""A season kept on several disks of one library: the season group is the same show's season folders under
every folder of each enabled server's library that holds the file. The same show is told by the ids its folder name
carries ({tvdb-…}), or, with none in common, by its name. A TV library spanning several disks splits many seasons across
them: an episode alone on one disk needs the other disks' episodes to match against."""

from __future__ import annotations

import errno
import os

import pytest

from media_preview_generator.markers.audio import season, season_files, season_members
from media_preview_generator.markers.models import Source
from media_preview_generator.markers.pipeline_context import DetectorUnavailableError
from media_preview_generator.markers.season_cache import SeasonCache
from media_preview_generator.servers.base import Library, ServerType
from tests.markers.audio.helpers import SEASON_RAW, Audio, fake_points, planted_ms, season_spec
from tests.markers.audio.store_helpers import record
from tests.markers.fakes import FakeRegistry, ready_publisher, server_config
from tests.markers.pipeline_helpers import _ctx, _run, settle_folder

SHOW = "Lioness (2023) {tvdb-1}"


def _library(*folders: str, sid: str = "plex-1", stype: ServerType = ServerType.PLEX, **kwargs):
    return server_config(sid, stype, libraries=[Library("1", "TV Shows", tuple(folders))], **kwargs)


def _episodes(root, season_no: int, *episodes: int, show: str = SHOW, season_folder: str | None = None) -> list[str]:
    folder = root / show / (season_folder or f"Season {season_no:02d}")
    folder.mkdir(parents=True, exist_ok=True)
    paths = []
    for e in episodes:
        path = folder / f"{show.split(' {')[0]} - S{season_no:02d}E{e:02d}.mkv"
        path.write_bytes(b"x" * (100 + e))
        paths.append(str(path))
    return paths


@pytest.fixture
def disks(tmp_path):
    """Two disks of one "TV Shows" library, under the tmp "media" folder."""
    roots = [tmp_path / "media" / f"disk{n}" / "TV Shows" for n in (1, 2)]
    for root in roots:
        root.mkdir(parents=True)
    return roots


def _unreadable(monkeypatch, folder, code: int = errno.ESTALE) -> None:
    """Make listing ``folder``, or anything under it, fail with ``code``, as a disk that can't be read does."""

    def failing(real):
        def call(path):
            if str(path) == str(folder) or str(path).startswith(f"{folder}{os.sep}"):
                raise OSError(code, os.strerror(code))
            return real(path)

        return call

    monkeypatch.setattr(season.os, "listdir", failing(season.os.listdir))
    monkeypatch.setattr(season.os, "scandir", failing(season.os.scandir))


class TestSeasonFolders:
    def test_the_same_season_folder_on_another_disk_of_the_library_is_listed_after_the_files_own(self, disks):
        (e8,) = _episodes(disks[0], 2, 8)
        others = _episodes(disks[1], 2, 1, 2)
        folders = season_files.season_folders(e8, [_library(str(disks[0]), str(disks[1]))])
        assert folders == (os.path.dirname(e8), os.path.dirname(others[0]))

    @pytest.mark.parametrize("asked", [0, 1], ids=["from-disk1", "from-disk2"])
    def test_either_disk_lists_both(self, disks, asked):
        paths = [_episodes(disks[0], 1, 1)[0], _episodes(disks[1], 1, 2)[0]]
        folders = season_files.season_folders(paths[asked], [_library(str(disks[0]), str(disks[1]))])
        assert folders == (os.path.dirname(paths[asked]), os.path.dirname(paths[1 - asked]))

    @pytest.mark.parametrize(
        ("show", "other_show", "same"),
        [
            (SHOW, "Lioness {tvdb-1}", True),  # the same tvdb id under another name
            (SHOW, "Lioness (2023) [tvdbid-1]", True),  # Emby's tag style
            (SHOW, "Special Ops Lioness (2023) {tvdb-1} {tmdb-9}", True),  # tvdb names the show
            (SHOW, "Lioness (2023) {tvdb-2}", False),  # same name, another show's id
            (SHOW, "Lioness (2023) {tmdb-5}", False),  # another key: tvdb for one, tmdb for the other
            (SHOW, "LIONESS  (2023)", False),  # an id for one, a name for the other
            ("Lioness (2023)", "LIONESS  (2023)", True),  # no ids at all: the names, case and spacing aside
            ("Lioness (2023)", "Lioness (2024)", False),
        ],
    )
    def test_the_same_show_is_told_by_its_id_else_by_its_name(self, disks, show, other_show, same):
        (e1,) = _episodes(disks[0], 1, 1, show=show)
        (e2,) = _episodes(disks[1], 1, 2, show=other_show)
        configs = [_library(str(disks[0]), str(disks[1]))]
        both = (os.path.dirname(e1), os.path.dirname(e2))
        assert season_files.season_folders(e1, configs) == (both if same else both[:1])
        assert season_files.season_folders(e2, configs) == (both[::-1] if same else both[1:])

    @pytest.mark.parametrize("name", ["Season 2", "S02", "Season 002", "Staffel 2"])
    def test_a_season_folder_named_another_way_is_the_same_season(self, disks, name):
        (e1,) = _episodes(disks[0], 2, 1)
        (e2,) = _episodes(disks[1], 2, 2, season_folder=name)
        _episodes(disks[1], 3, 1)  # another season of the show on that disk
        folders = season_files.season_folders(e1, [_library(str(disks[0]), str(disks[1]))])
        assert folders == (os.path.dirname(e1), os.path.dirname(e2))

    def test_a_second_folder_of_the_season_on_the_files_own_disk_counts_too(self, disks):
        (e1,) = _episodes(disks[0], 1, 1)
        (e2,) = _episodes(disks[0], 1, 2, season_folder="Season 1")
        assert season_files.season_folders(e1, [_library(str(disks[0]))]) == (os.path.dirname(e1), os.path.dirname(e2))

    def test_a_show_kept_without_season_folders_takes_the_same_show_folder_elsewhere(self, disks):
        e1, e2 = str(disks[0] / SHOW / "Lioness - S01E01.mkv"), str(disks[1] / SHOW / "Lioness - S01E02.mkv")
        for path in (e1, e2):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open(path, "wb").close()
        folders = season_files.season_folders(e1, [_library(str(disks[0]), str(disks[1]))])
        assert folders == (os.path.dirname(e1), os.path.dirname(e2))

    def test_shows_below_a_category_folder_are_looked_for_at_the_same_place(self, disks):
        (e1,) = _episodes(disks[0] / "Drama", 1, 1)
        (e2,) = _episodes(disks[1] / "Drama", 1, 2)
        _episodes(disks[1], 1, 3)  # the same show directly in the library folder is another place
        folders = season_files.season_folders(e1, [_library(str(disks[0]), str(disks[1]))])
        assert folders == (os.path.dirname(e1), os.path.dirname(e2))

    def test_another_season_or_no_folder_there_adds_nothing(self, disks):
        (e1,) = _episodes(disks[0], 2, 1)
        _episodes(disks[1], 1, 1)  # the show is on disk 2, but only its first season
        assert season_files.season_folders(e1, [_library(str(disks[0]), str(disks[1]))]) == (os.path.dirname(e1),)

    def test_a_file_under_no_library_or_a_disabled_server_keeps_its_own_folder(self, disks, tmp_path):
        (e1,) = _episodes(disks[0], 1, 1)
        _episodes(disks[1], 1, 2)
        own = (os.path.dirname(e1),)
        assert season_files.season_folders(e1, []) == own
        assert season_files.season_folders(e1, [_library(str(tmp_path / "elsewhere"), str(disks[1]))]) == own
        assert season_files.season_folders(e1, [_library(str(disks[0]), str(disks[1]), enabled=False)]) == own

    def test_only_the_libraries_holding_the_file_count_and_theirs_add_up(self, disks, tmp_path):
        third = tmp_path / "media" / "disk3" / "TV Shows"
        (e1,) = _episodes(disks[0], 1, 1)
        (e2,) = _episodes(disks[1], 1, 2)
        (e3,) = _episodes(third, 1, 3)
        configs = [
            _library(str(disks[0]), str(disks[1])),
            _library(str(disks[0]), str(third), sid="jf-1", stype=ServerType.JELLYFIN),
            _library(str(disks[1]), str(third), sid="emby-1", stype=ServerType.EMBY),  # doesn't hold e1
        ]
        assert season_files.season_folders(e1, configs) == tuple(os.path.dirname(p) for p in (e1, e2, e3))

    def test_every_disk_finds_the_same_folders_when_libraries_hold_different_disks(self, disks, tmp_path):
        # Plex holds disks 1 and 2, Jellyfin disks 1 and 3: asked from disk 2 or 3 alone, the other would be missed, and
        # each episode's signature would name another group (so each run would ask for the others again).
        third = tmp_path / "media" / "disk3" / "TV Shows"
        paths = [_episodes(disk, 1, n)[0] for n, disk in enumerate((disks[0], disks[1], third), 1)]
        configs = [
            _library(str(disks[0]), str(disks[1])),
            _library(str(disks[0]), str(third), sid="jf-1", stype=ServerType.JELLYFIN),
        ]
        wanted = {os.path.dirname(p) for p in paths}
        for path in paths:
            folders = season_files.season_folders(path, configs)
            assert folders[0] == os.path.dirname(path) and set(folders) == wanted

    @pytest.mark.parametrize(
        ("code", "passing"),
        [
            (errno.ESTALE, True),
            (errno.EIO, True),
            (errno.ENOTCONN, True),
            (errno.ETIMEDOUT, True),
            (errno.EHOSTDOWN, True),
            (errno.EACCES, False),  # no permission lasts: the folder holds nothing of the season, logged
            (errno.ENOTDIR, False),
        ],
    )
    def test_only_a_folder_that_cant_be_read_for_now_is_reported(
        self, disks, monkeypatch, loguru_caplog, code, passing
    ):
        (e1,) = _episodes(disks[0], 1, 1)
        _episodes(disks[1], 1, 2)
        _unreadable(monkeypatch, disks[1], code)
        unreadable: set[str] = set()
        configs = [_library(str(disks[0]), str(disks[1]))]
        for _ in range(2):
            assert season_files.season_folders(e1, configs, unreadable) == (os.path.dirname(e1),)
        assert unreadable == ({str(disks[1])} if passing else set())
        warned = [r for r in loguru_caplog.records if "can't list" in r.getMessage()]
        assert len(warned) == (1 if code == errno.EACCES else 0)  # once, however often it is asked

    def test_a_missing_library_folder_is_not_unreadable(self, disks, tmp_path):
        (e1,) = _episodes(disks[0], 1, 1)
        unreadable: set[str] = set()
        folders = season_files.season_folders(e1, [_library(str(disks[0]), str(tmp_path / "gone"))], unreadable)
        assert folders == (os.path.dirname(e1),) and unreadable == set()

    def test_path_mappings_give_the_library_folders_on_this_side(self, disks):
        (e1,) = _episodes(disks[0], 1, 1)
        (e2,) = _episodes(disks[1], 1, 2)
        mappings = [
            {"remote_prefix": "/tv", "local_prefix": str(disks[0])},
            {"remote_prefix": "/tv", "local_prefix": str(disks[1])},
        ]
        cfg = server_config("plex-1", ServerType.PLEX, libraries=[Library("1", "TV Shows", ("/tv",))])
        cfg.path_mappings = mappings
        assert season_files.season_folders(e1, [cfg]) == (os.path.dirname(e1), os.path.dirname(e2))

    def test_a_library_folder_inside_or_around_the_one_holding_the_file_is_not_another_disk(self, tmp_path):
        tv = tmp_path / "media" / "tv"
        anime = tv / "Anime"
        (e1,) = _episodes(anime, 1, 1, show="Show {tvdb-1}")
        (_same_name,) = _episodes(tv, 1, 2, show="Show {tvdb-1}")  # tv/Show {tvdb-1}/Season 01: another place
        (_nested,) = _episodes(anime / "Anime", 1, 3, show="Show {tvdb-1}")
        folders = season_files.season_folders(e1, [_library(str(tv), str(anime))])
        assert folders == (os.path.dirname(e1),)

    def test_a_path_that_isnt_normal_keeps_its_own_folder(self, disks):
        (e1,) = _episodes(disks[0], 1, 1)
        _episodes(disks[1], 1, 2)
        odd = e1.replace(f"{os.sep}{SHOW}{os.sep}", f"{os.sep}{SHOW}{os.sep}..{os.sep}{SHOW}{os.sep}")
        assert ".." in odd.split(os.sep)
        assert season_files.season_folders(odd, [_library(str(disks[0]), str(disks[1]))]) == (os.path.dirname(odd),)

    def test_a_file_directly_in_a_library_folder_keeps_its_own(self, disks):
        e1 = str(disks[0] / "Loose - S01E01.mkv")
        open(e1, "wb").close()
        open(disks[1] / "Other - S01E01.mkv", "wb").close()
        assert season_files.season_folders(e1, [_library(str(disks[0]), str(disks[1]))]) == (str(disks[0]),)

    def test_a_disk_that_links_to_one_already_listed_is_not_listed_twice(self, disks, tmp_path):
        (e1,) = _episodes(disks[0], 1, 1)
        link = tmp_path / "media" / "disk1-link"
        link.symlink_to(disks[0])
        assert season_files.season_folders(e1, [_library(str(disks[0]), str(link))]) == (os.path.dirname(e1),)

    def test_the_root_folder_is_never_a_disk(self, disks):
        (e1,) = _episodes(disks[0], 1, 1)
        assert season_files.season_folders(e1, [_library("/", str(disks[0]))]) == (os.path.dirname(e1),)

    def test_a_same_named_file_in_place_of_a_folder_is_left_out(self, disks):
        (e1,) = _episodes(disks[0], 1, 1)
        (disks[1] / SHOW).write_bytes(b"not a folder")
        assert season_files.season_folders(e1, [_library(str(disks[0]), str(disks[1]))]) == (os.path.dirname(e1),)

    @pytest.mark.parametrize("flat", [False, True])
    def test_a_file_carrying_the_shows_id_beside_its_folder_is_not_a_folder_of_it(self, disks, flat):
        folder = disks[0] / SHOW
        folder.mkdir()
        e1 = str(folder / "Lioness - S01E01.mkv") if flat else _episodes(disks[0], 1, 1)[0]
        open(e1, "ab").close()
        (disks[1] / "Lioness {tvdb-1}.nfo").write_bytes(b"<tvshow/>")
        (disks[1] / "Lioness (2023) [tvdbid=1].jpg").write_bytes(b"\xff\xd8")
        unreadable: set[str] = set()
        folders = season_files.season_folders(e1, [_library(str(disks[0]), str(disks[1]))], unreadable)
        assert folders == (os.path.dirname(e1),) and unreadable == set()


class TestListedThroughTheJobsCache:
    """A job lists the library folders holding shows once for all its seasons, and again once one changes."""

    def _counting(self, monkeypatch, folders):
        listed = []
        real_listdir = os.listdir

        def counting(folder):
            if str(folder) in folders:
                listed.append(str(folder))
            return real_listdir(folder)

        monkeypatch.setattr(season.os, "listdir", counting)
        return listed

    def test_the_library_folders_are_listed_once_for_every_season_of_the_job(self, disks, monkeypatch):
        paths = [_episodes(disks[0], n, 1)[0] for n in (1, 2, 3)] + [_episodes(disks[1], n, 2)[0] for n in (1, 2, 3)]
        paths.append(_episodes(disks[1], 1, 1, show="Other (2020) {tvdb-2}")[0])
        configs = [_library(str(disks[0]), str(disks[1]))]
        expected = [
            (season_files.season_folders(p, configs), season_files.previous_season_files(p, configs)) for p in paths
        ]
        for disk in disks:
            settle_folder(disk)
        listed = self._counting(monkeypatch, {str(d) for d in disks})
        cache = SeasonCache(ttl_s=60.0)
        got = [
            (
                season_files.season_folders(p, configs, None, cache),
                season_files.previous_season_files(p, configs, None, cache),
            )
            for p in paths
        ]
        assert got == expected
        assert sorted(listed) == sorted(str(d) for d in disks)

    def test_a_show_new_on_another_disk_is_found_by_the_next_season_with_no_time_passed(self, disks):
        (e1,) = _episodes(disks[0], 1, 1)
        configs = [_library(str(disks[0]), str(disks[1]))]
        cache = SeasonCache(ttl_s=60.0, clock=lambda: 0.0)
        for disk in disks:
            settle_folder(disk)
        assert season_files.season_folders(e1, configs, None, cache) == (os.path.dirname(e1),)
        (e2,) = _episodes(disks[1], 1, 2)
        assert season_files.season_folders(e1, configs, None, cache) == (os.path.dirname(e1), os.path.dirname(e2))

    def test_a_folder_that_cant_be_read_for_now_is_reported_every_time(self, disks, monkeypatch):
        (e1,) = _episodes(disks[0], 1, 1)
        (e2,) = _episodes(disks[1], 1, 2)
        configs = [_library(str(disks[0]), str(disks[1]))]
        cache = SeasonCache(ttl_s=60.0, clock=lambda: 0.0)
        for disk in disks:
            settle_folder(disk)
        with monkeypatch.context() as broken:
            _unreadable(broken, disks[1])
            for _ in range(2):
                unreadable: set[str] = set()
                assert season_files.season_folders(e1, configs, unreadable, cache) == (os.path.dirname(e1),)
                assert unreadable == {str(disks[1])}
        unreadable = set()
        assert season_files.season_folders(e1, configs, unreadable, cache) == (os.path.dirname(e1), os.path.dirname(e2))
        assert unreadable == set()

    def test_a_disk_that_goes_stale_after_its_listing_keeps_that_listing_for_the_jobs_time(self, disks, monkeypatch):
        # As if the season were checked just before the disk went stale: the show isn't there, so nothing waits on it.
        (e1,) = _episodes(disks[0], 1, 1)
        configs = [_library(str(disks[0]), str(disks[1]))]
        now = [0.0]
        cache = SeasonCache(ttl_s=60.0, clock=lambda: now[0])
        for disk in disks:
            settle_folder(disk)
        assert season_files.season_folders(e1, configs, set(), cache) == (os.path.dirname(e1),)
        _unreadable(monkeypatch, disks[1])
        unreadable: set[str] = set()
        assert season_files.season_folders(e1, configs, unreadable, cache) == (os.path.dirname(e1),)
        assert unreadable == set()
        now[0] = 60.0
        assert season_files.season_folders(e1, configs, unreadable, cache) == (os.path.dirname(e1),)
        assert unreadable == {str(disks[1])}


class TestNameThatIsntUtf8:
    """A name in another encoding (an old Latin-1 one) can't be bound to a markers.db query."""

    def _season(self, disks) -> tuple[list[str], str]:
        episodes = _episodes(disks[0], 1, 1, 2)
        latin1 = os.path.join(os.path.dirname(episodes[0]), os.fsdecode(b"Lioness - S01E03 - Caf\xe9.mkv"))
        with open(latin1, "wb") as fh:
            fh.write(b"x" * 103)
        return episodes, latin1

    def test_the_other_episodes_of_its_season_are_still_decided(self, disks, store):
        (e1, e2), _latin1 = self._season(disks)
        registry = FakeRegistry({"plex-1": _library(str(disks[0]))})
        ctx = _ctx(store, registry, detectors=(season_spec(),), settings_raw=SEASON_RAW)
        with Audio(points=fake_points) as audio:
            _run(ctx, e1, {"plex-1": ready_publisher()}, stage="process")
        assert sorted(audio.computed) == [e1, e2]
        (cand,) = [c for c in store.get_evidence(store.get_file(e1).id) if c.source is Source.SEASON_AUDIO]
        assert cand.origin == "1/1"

    def test_its_own_run_fails_with_the_reason(self, disks, store):
        _others, latin1 = self._season(disks)
        registry = FakeRegistry({"plex-1": _library(str(disks[0]))})
        ctx = _ctx(store, registry, detectors=(season_spec(),), settings_raw=SEASON_RAW)
        out, probe = _run(ctx, latin1, {"plex-1": ready_publisher()})
        assert (out.outcome_key, out.message) == (
            "failed",
            "Couldn't read the file: its name isn't valid UTF-8. Rename the file, then run the job again",
        )
        probe.assert_not_called()


class TestSeasonGroupAcrossDisks:
    def test_the_previous_season_is_read_from_every_disk_by_episode_number(self, disks):
        (s2e1,) = _episodes(disks[0], 2, 1)
        near = _episodes(disks[0], 1, 3, 6)
        far = _episodes(disks[1], 1, 1, 2, 4, 5)
        configs = [_library(str(disks[0]), str(disks[1]))]
        assert season_files.previous_season_files(s2e1, configs) == (far[0], far[1], near[0], far[2])
        assert season_files.previous_season_files(s2e1) == tuple(near)  # without the library: its own show folder only
        odd = s2e1.replace(f"{os.sep}{SHOW}{os.sep}", f"{os.sep}{SHOW}{os.sep}..{os.sep}{SHOW}{os.sep}")
        assert season_files.previous_season_files(odd, configs) == ()  # a path not in normal form reads nothing else


class TestSeasonAudioAcrossDisks:
    """The Lioness shape: E08 alone on disk 1, E01-E07 on disk 2."""

    @pytest.fixture
    def lioness(self, disks, store):
        (e8,) = _episodes(disks[0], 2, 8)
        others = _episodes(disks[1], 2, *range(1, 8))
        registry = FakeRegistry({"plex-1": _library(str(disks[0]), str(disks[1]))})
        ctx = _ctx(store, registry, detectors=(season_spec(),), settings_raw=SEASON_RAW)
        return e8, others, ctx

    def test_the_episode_alone_on_its_disk_matches_the_other_disks_episodes(self, lioness, store):
        e8, others, ctx = lioness
        with Audio(points=fake_points) as audio:
            _run(ctx, e8, {"plex-1": ready_publisher()}, stage="process")
        assert sorted(audio.computed) == sorted([e8, *others])
        (cand,) = [c for c in store.get_evidence(store.get_file(e8).id) if c.source is Source.SEASON_AUDIO]
        start, end = planted_ms(e8)
        assert abs(cand.start_ms - start) <= 500 and abs(cand.end_ms - end) <= 500
        assert (cand.origin, cand.confidence) == ("7/7", 1.0)
        # The previous season is asked only for an episode alone in its group.
        assert not [c for c in store.get_evidence(store.get_file(e8).id) if c.source is Source.SEASON_AUDIO_PREVIOUS]

    def test_an_episode_on_the_other_disk_counts_the_lone_one_too(self, lioness, store):
        e8, others, ctx = lioness
        with Audio(points=fake_points):
            _run(ctx, others[0], {"plex-1": ready_publisher()}, stage="process")
        (cand,) = [c for c in store.get_evidence(store.get_file(others[0]).id) if c.source is Source.SEASON_AUDIO]
        assert cand.origin == "7/7"
        assert store.get_file(e8) is not None and store.get_fingerprint(store.get_file(e8).id, "intro") is not None

    def test_compared_counts_a_fingerprinted_episode_on_the_other_disk(self, lioness, store):
        e8, others, ctx = lioness
        with Audio(points=fake_points):
            _run(ctx, others[0], {"plex-1": ready_publisher()}, stage="process")
        rec = record(store, e8)
        assert season.season_audio_compared(rec, ctx) is True


class TestUnreadableDisk:
    def test_a_season_disk_that_cant_be_read_holds_season_audio_until_it_can(self, disks, store, monkeypatch):
        (e8,) = _episodes(disks[0], 2, 8)
        _episodes(disks[1], 2, *range(1, 8))
        registry = FakeRegistry({"plex-1": _library(str(disks[0]), str(disks[1]))})
        ctx = _ctx(store, registry, detectors=(season_spec(),), settings_raw=SEASON_RAW)
        with Audio(points=fake_points):
            _run(ctx, e8, {"plex-1": ready_publisher()}, stage="process")
            rec = store.get_file(e8)
            answer = store.get_detector_run(rec.id, Source.SEASON_AUDIO)
            (e9,) = _episodes(disks[0], 2, 9)  # the season changed: e8's answer is out of date
            assert season.season_audio_due(rec, ctx) is True
            with monkeypatch.context() as broken:
                _unreadable(broken, disks[1])
                assert season.season_audio_due(rec, ctx) is False
                assert season.season_audio_needs_worker(rec, ctx) is False
                assert season.season_audio_compared(rec, ctx) is False
                with pytest.raises(DetectorUnavailableError, match="can't be read") as unreadable:
                    season.detect_season_audio(rec, ctx=ctx)
                assert unreadable.value.this_file is False  # the siblings' disk, not this file: not a failed read
                assert store.get_detector_run(rec.id, Source.SEASON_AUDIO) == answer
            assert season.season_audio_due(rec, ctx) is True
            assert e9 in season_files.season_group(e8, season_files.season_videos(e8, ctx.registry.configs())).episodes

    @pytest.mark.parametrize("stored", [None, 41_000])
    def test_a_season_disk_that_cant_be_read_keeps_the_episodes_chapter_limit(self, disks, store, monkeypatch, stored):
        (e8,) = _episodes(disks[0], 2, 8)
        _episodes(disks[1], 2, *range(1, 8))
        registry = FakeRegistry({"plex-1": _library(str(disks[0]), str(disks[1]))})
        ctx = _ctx(store, registry, detectors=(season_spec(),), settings_raw=SEASON_RAW)
        rec = record(store, e8)
        if stored is not None:
            store.set_intro_chapter_limit(rec.id, stored)
        _unreadable(monkeypatch, disks[1])
        assert season_members.season_intro_chapter_limit(ctx, e8) == stored

    def test_the_wait_is_logged_once_however_often_it_is_asked(self, disks, store, monkeypatch, loguru_caplog):
        (e8,) = _episodes(disks[0], 2, 8)
        _episodes(disks[1], 2, *range(1, 8))
        registry = FakeRegistry({"plex-1": _library(str(disks[0]), str(disks[1]))})
        ctx = _ctx(store, registry, detectors=(season_spec(),), settings_raw=SEASON_RAW)
        rec = record(store, e8)
        _unreadable(monkeypatch, disks[1])
        for _ in range(3):
            assert season.season_audio_due(rec, ctx) is False
        assert sum("waits for" in r.getMessage() for r in loguru_caplog.records) == 1
