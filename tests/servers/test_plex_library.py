"""Listing Plex libraries and their items, and searching them."""

# ruff: noqa: F811 - imported fixtures

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock, patch
from xml.etree import ElementTree

import pytest
import requests

from media_preview_generator.servers import (
    MediaItem,
    PlexServer,
    ServerType,
)
from tests.conftest import plex_server_config
from tests.helpers.plex_wrapper import plex_server_under_test, plex_wrapper  # noqa: F401 - fixtures


class TestListLibraries:
    def test_returns_library_objects_with_enabled_filter_by_id(self, mock_config):
        mock_config.plex_library_ids = ["1"]
        wrapper = PlexServer(plex_server_config(mock_config))

        section_movies = MagicMock()
        section_movies.key = 1
        section_movies.title = "Movies"
        section_movies.locations = ["/media/movies"]
        section_movies.METADATA_TYPE = "movie"
        section_movies.agent = "com.plexapp.agents.none"

        section_tv = MagicMock()
        section_tv.key = 2
        section_tv.title = "TV Shows"
        section_tv.locations = ["/media/tv"]
        section_tv.METADATA_TYPE = "episode"
        section_tv.agent = "com.example.agents.sportarr"

        plex = MagicMock()
        plex.library.sections.return_value = [section_movies, section_tv]
        wrapper._plex = plex

        libs = wrapper.list_libraries()

        assert len(libs) == 2
        by_name = {lib.name: lib for lib in libs}
        assert by_name["TV Shows"].agent == "com.example.agents.sportarr"
        assert by_name["Movies"].enabled is True
        assert by_name["TV Shows"].enabled is False
        assert by_name["Movies"].remote_paths == ("/media/movies",)
        assert by_name["Movies"].kind == "movie"
        assert by_name["Movies"].agent == "com.plexapp.agents.none"

    def test_no_filter_means_all_enabled(self, mock_config):
        wrapper = PlexServer(plex_server_config(mock_config))

        section = MagicMock()
        section.key = 99
        section.title = "Anime"
        section.locations = ["/a"]
        section.METADATA_TYPE = "episode"

        plex = MagicMock()
        plex.library.sections.return_value = [section]
        wrapper._plex = plex

        libs = wrapper.list_libraries()
        assert libs[0].enabled is True

    def test_explicit_per_library_disabled_via_server_config(self, mock_config):
        """Modern multi-server path: per-library ``enabled=False`` from
        ``ServerConfig.libraries`` must be respected, even when ALL libraries
        are unticked.

        The synthesised ``plex_library_ids`` list alone can't say this: empty means "no filter, enable everything",
        so a Plex-pinned scan would walk every library the user had unticked.
        """
        from media_preview_generator.servers.base import Library as LibCfg
        from media_preview_generator.servers.base import ServerConfig, ServerType

        sc = ServerConfig(
            id="plex-x",
            type=ServerType.PLEX,
            name="Plex X",
            enabled=True,
            url="http://plex:32400",
            auth={"token": "tok"},
            libraries=[
                LibCfg(id="1", name="Movies", enabled=False, remote_paths=()),
                LibCfg(id="2", name="TV Shows", enabled=True, remote_paths=()),
            ],
        )
        wrapper = PlexServer(sc)

        section_movies = MagicMock()
        section_movies.key = 1
        section_movies.title = "Movies"
        section_movies.locations = []
        section_movies.METADATA_TYPE = "movie"
        section_tv = MagicMock()
        section_tv.key = 2
        section_tv.title = "TV Shows"
        section_tv.locations = []
        section_tv.METADATA_TYPE = "episode"
        section_anime = MagicMock()
        section_anime.key = 99
        section_anime.title = "Anime"
        section_anime.locations = []
        section_anime.METADATA_TYPE = "episode"

        plex = MagicMock()
        plex.library.sections.return_value = [section_movies, section_tv, section_anime]
        wrapper._plex = plex

        libs = wrapper.list_libraries()
        by_name = {lib.name: lib.enabled for lib in libs}
        assert by_name["Movies"] is False, "Unticked library must stay disabled"
        assert by_name["TV Shows"] is True, "Ticked library must stay enabled"
        # Library not in the snapshot at all → treat as disabled (user hasn't
        # consciously opted in). Important for the case where the vendor adds
        # a new library MPG hasn't seen yet.
        assert by_name["Anime"] is False

    @pytest.mark.parametrize(
        ("saved_kind", "kind", "enabled"),
        [("photo", "photo", True), (None, "photo", False), (None, "movie", True), (None, "episode", True)],
        ids=["photo-switched-on", "photo-saved-without-its-kind", "films-without-a-kind", "tv-without-a-kind"],
    )
    def test_a_switch_saved_without_the_kind_says_nothing_about_a_photo_library(self, saved_kind, kind, enabled):
        """Settings step 26 couldn't tell such an entry was a Photo library, so it left it on."""
        from media_preview_generator.servers.base import Library as LibCfg
        from media_preview_generator.servers.base import ServerConfig, ServerType

        saved = LibCfg(id="5", name="5", remote_paths=(), enabled=True, kind=saved_kind)
        wrapper = PlexServer(
            ServerConfig(
                id="p", type=ServerType.PLEX, name="P", enabled=True, url="http://x", auth={}, libraries=[saved]
            )
        )
        section = MagicMock(key=5, title="Phone", locations=["/p"], METADATA_TYPE=kind)
        wrapper._plex = MagicMock()
        wrapper._plex.library.sections.return_value = [section]

        (library,) = wrapper.list_libraries()

        assert (library.enabled, library.kind) == (enabled, kind)

    def test_all_libraries_unticked_means_all_disabled(self, mock_config):
        """If every per-library tick is False, no library is enabled — full stop.

        The all-unticked case must not fall through to the legacy "no filter means all enabled" branch.
        """
        from media_preview_generator.servers.base import Library as LibCfg
        from media_preview_generator.servers.base import ServerConfig, ServerType

        sc = ServerConfig(
            id="plex-x",
            type=ServerType.PLEX,
            name="Plex X",
            enabled=True,
            url="http://plex:32400",
            auth={"token": "tok"},
            libraries=[
                LibCfg(id="1", name="Movies", enabled=False, remote_paths=()),
                LibCfg(id="2", name="TV Shows", enabled=False, remote_paths=()),
            ],
        )
        wrapper = PlexServer(sc)

        section_movies = MagicMock()
        section_movies.key = 1
        section_movies.title = "Movies"
        section_movies.locations = []
        section_movies.METADATA_TYPE = "movie"
        section_tv = MagicMock()
        section_tv.key = 2
        section_tv.title = "TV Shows"
        section_tv.locations = []
        section_tv.METADATA_TYPE = "episode"

        plex = MagicMock()
        plex.library.sections.return_value = [section_movies, section_tv]
        wrapper._plex = plex

        libs = wrapper.list_libraries()
        assert all(not lib.enabled for lib in libs), (
            f"Every library must be disabled when all are unticked; got: {[(lib.name, lib.enabled) for lib in libs]}"
        )

    def test_a_failure_is_not_a_plex_without_libraries(self, plex_wrapper):
        plex = MagicMock()
        plex_wrapper._plex = plex

        plex.library.sections.return_value = []
        assert plex_wrapper.list_libraries() == []

        plex.library.sections.side_effect = RuntimeError("boom")
        with pytest.raises(RuntimeError, match="boom"):
            plex_wrapper.list_libraries()


def _video(attrs: str, *files: str) -> str:
    parts = "".join(f'<Media><Part file="{file}"/></Media>' for file in files)
    return f"<Video {attrs}>{parts}</Video>"


def _listing_wrapper(mock_config, metadata_type: str, videos: list[str], *, key: int = 2):
    """A PlexServer whose one library lists ``videos`` (XML), and the plexapi server its requests go through."""
    wrapper = PlexServer(plex_server_config(mock_config))
    section = MagicMock()
    section.key = key
    section.title = "Library"
    section.METADATA_TYPE = metadata_type

    def query(_key, *, headers):
        start, size = int(headers["X-Plex-Container-Start"]), int(headers["X-Plex-Container-Size"])
        page = "".join(videos[start : start + size])
        return ElementTree.fromstring(f'<MediaContainer totalSize="{len(videos)}">{page}</MediaContainer>')

    plex = MagicMock()
    plex.library.sections.return_value = [section]
    plex.query.side_effect = query
    wrapper._plex = plex
    return wrapper, plex


def _asked(plex) -> list[tuple[str, str]]:
    """Each page asked for: its request and where it starts."""
    return [(c.args[0], c.kwargs["headers"]["X-Plex-Container-Start"]) for c in plex.query.call_args_list]


class TestListItems:
    MOVIE = 'ratingKey="54321" key="/library/metadata/54321" type="movie" title="Test Movie"'
    EPISODE = 'ratingKey="12345" type="episode" title="Pilot" grandparentTitle="Test Show" grandparentRatingKey="99"'

    def test_a_movie_is_listed_with_what_a_scan_reads(self, mock_config):
        video = _video(f'{self.MOVIE} year="2024" addedAt="1700000000"', "/data/movies/Test Movie.mkv")
        wrapper, _plex = _listing_wrapper(mock_config, "movie", [video], key=1)

        assert list(wrapper.list_items("1")) == [
            MediaItem(
                id="54321",  # the bare ratingKey: PlexBundleAdapter puts it after /library/metadata/
                library_id="1",
                title="Test Movie",
                remote_path="/data/movies/Test Movie.mkv",
                added_at=datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC),
                media_type="movie",
                year=2024,
            )
        ]

    def test_an_episode_is_listed_with_its_show_and_number(self, mock_config):
        video = _video(f'{self.EPISODE} parentIndex="1" index="1" originalTitle="Pilote"', "/tv/Test Show/S01E01.mkv")
        wrapper, _plex = _listing_wrapper(mock_config, "episode", [video])

        assert list(wrapper.list_items("2")) == [
            MediaItem(
                id="12345",
                library_id="2",
                title="Test Show S01E01",
                remote_path="/tv/Test Show/S01E01.mkv",
                media_type="episode",
                series_id="99",
                season_number=1,
            )
        ]

    @pytest.mark.parametrize(
        ("numbers", "title"),
        [
            ('parentIndex="0" index="3"', "Test Show S00E03"),
            ('parentIndex="2024" index="112"', "Test Show S2024E112"),
            ('parentIndex="33"', "Test Show Pilot"),
            ('parentIndex="-1" index="soon"', "Test Show Pilot"),
            ("", "Test Show Pilot"),
        ],
    )
    def test_an_episode_without_a_number_is_named_by_its_own_title(self, mock_config, numbers, title):
        wrapper, _plex = _listing_wrapper(mock_config, "episode", [_video(f"{self.EPISODE} {numbers}", "/tv/a.mkv")])

        assert [item.title for item in wrapper.list_items("2")] == [title]

    @pytest.mark.parametrize(
        ("attrs", "expected"),
        [
            ('originalTitle="PREZIDENTKA"', "PREZIDENTKA"),
            ('originalTitle="test movie"', None),
            ('originalTitle=""', None),
            ("", None),
        ],
    )
    def test_a_movies_original_title_is_listed(self, mock_config, attrs, expected):
        video = _video(f"{self.MOVIE} {attrs}", "/data/movies/Test Movie.mkv")
        wrapper, _plex = _listing_wrapper(mock_config, "movie", [video])

        (item,) = wrapper.list_items("2")

        assert item.original_title == expected

    @pytest.mark.parametrize("added", ["", "soon", "99999999999999999999"])
    def test_a_date_that_cant_be_read_is_unknown(self, mock_config, added):
        video = _video(f'{self.MOVIE} addedAt="{added}"', "/data/movies/Test Movie.mkv")
        wrapper, _plex = _listing_wrapper(mock_config, "movie", [video])

        assert [item.added_at for item in wrapper.list_items("2")] == [None]

    @pytest.mark.parametrize(("metadata_type", "attrs"), [("movie", MOVIE), ("episode", EPISODE)])
    def test_every_version_and_part_is_listed(self, mock_config, metadata_type, attrs):
        """#268: each file of an item gets its own preview, not only the first."""
        video = (
            f'<Video {attrs}><Media><Part file="/m/1080p.mkv"/></Media>'
            '<Media><Part file="/m/2160p-cd1.mkv"/><Part file="/m/2160p-cd2.mkv"/></Media><Media><Part/></Media></Video>'
        )
        wrapper, _plex = _listing_wrapper(mock_config, metadata_type, [video])

        items = list(wrapper.list_items("2"))

        assert [item.remote_path for item in items] == ["/m/1080p.mkv", "/m/2160p-cd1.mkv", "/m/2160p-cd2.mkv"]
        assert len({item.id for item in items}) == 1


class TestListItemsPaging:
    """A whole library is never held in memory: Plex is asked one page at a time.

    A 121k-episode library listed in one call peaked at ~2 GB per job (three jobs per
    nightly run), and the freed memory stayed with the worker for good.
    """

    @staticmethod
    def _wrapper(mock_config, metadata_type: str, names: str):
        videos = [_video(f'ratingKey="{i}" title="{n}"', f"/data/{n}.mkv") for i, n in enumerate(names, start=1)]
        return _listing_wrapper(mock_config, metadata_type, videos)

    @pytest.mark.parametrize(("metadata_type", "type_id"), [("episode", 4), ("movie", 1)])
    @pytest.mark.parametrize(
        ("sort_by", "sort"),
        [("newest", "&sort=addedAt:desc,id:asc"), ("oldest", "&sort=addedAt:asc,id:asc"), (None, ""), ("random", "")],
    )
    def test_requests_one_page_at_a_time(self, mock_config, monkeypatch, metadata_type, type_id, sort_by, sort):
        monkeypatch.setattr("media_preview_generator.servers.plex_library._LIST_ITEMS_PAGE_SIZE", 2)
        wrapper, plex = self._wrapper(mock_config, metadata_type, "abcde")

        items = list(wrapper.list_items("2", sort_by=sort_by))

        assert [i.remote_path for i in items] == [f"/data/{n}.mkv" for n in "abcde"]
        # No includeGuids: it doubles the time Plex takes, and a scan reads no ids.
        assert _asked(plex) == [(f"/library/sections/2/all?type={type_id}{sort}", start) for start in ("0", "2", "4")]

    @pytest.mark.parametrize(
        ("pages", "total", "starts"),
        [
            (["ab", "cd"], ' totalSize="4"', ["0", "2"]),
            (["ab", "cd", ""], "", ["0", "2", "4"]),
            (["a", "bc", "d"], ' totalSize="4"', ["0", "1", "3"]),
            (["ab", ""], ' totalSize="9"', ["0", "2"]),
        ],
        ids=["full-last-page", "no-total", "short-first-page", "total-never-reached"],
    )
    def test_the_listing_ends_at_the_servers_total(self, mock_config, monkeypatch, pages, total, starts):
        monkeypatch.setattr("media_preview_generator.servers.plex_library._LIST_ITEMS_PAGE_SIZE", 2)
        wrapper, plex = self._wrapper(mock_config, "episode", "")
        listed = [
            "".join(_video(f'ratingKey="{name}" title="{name}"', f"/data/{name}.mkv") for name in page)
            for page in pages
        ]
        plex.query.side_effect = [
            ElementTree.fromstring(f"<MediaContainer{total}>{page}</MediaContainer>") for page in listed
        ]

        assert [i.remote_path for i in wrapper.list_items("2")] == [f"/data/{n}.mkv" for n in "".join(pages)]
        assert [start for _key, start in _asked(plex)] == starts

    def test_hands_on_items_before_fetching_the_next_page(self, mock_config, monkeypatch):
        monkeypatch.setattr("media_preview_generator.servers.plex_library._LIST_ITEMS_PAGE_SIZE", 2)
        wrapper, plex = self._wrapper(mock_config, "episode", "abcde")

        first = next(wrapper.list_items("2"))

        assert first.remote_path == "/data/a.mkv"
        assert plex.query.call_count == 1

    def test_a_later_page_that_fails_is_raised_after_the_items_already_listed(self, mock_config, monkeypatch):
        monkeypatch.setattr("media_preview_generator.servers.plex_library._LIST_ITEMS_PAGE_SIZE", 2)
        monkeypatch.setattr("media_preview_generator.servers.plex_client.time.sleep", lambda *_: None)
        wrapper, plex = self._wrapper(mock_config, "episode", "abc")
        first_page = plex.query.side_effect

        def query(key, *, headers):
            if headers["X-Plex-Container-Start"] != "0":
                raise requests.exceptions.ConnectionError("Plex went away")
            return first_page(key, headers=headers)

        plex.query.side_effect = query

        items = []
        with pytest.raises(requests.exceptions.ConnectionError, match="Plex went away"):
            for item in wrapper.list_items("2"):
                items.append(item)

        assert [i.remote_path for i in items] == ["/data/a.mkv", "/data/b.mkv"]

    def test_a_library_the_server_no_longer_has_is_not_an_empty_one(self, mock_config):
        wrapper, _plex = self._wrapper(mock_config, "movie", "a")

        with pytest.raises(LookupError, match="no longer exists"):
            list(wrapper.list_items("99"))

    def test_a_cancel_ends_the_wait_for_a_page_to_be_tried_again(self, mock_config, monkeypatch):
        sleeps: list[float] = []
        monkeypatch.setattr("media_preview_generator.servers.plex_client.time.sleep", sleeps.append)
        wrapper, plex = self._wrapper(mock_config, "movie", "a")
        plex.query.side_effect = requests.exceptions.ConnectionError("Plex went away")

        with pytest.raises(requests.exceptions.ConnectionError):
            list(wrapper.list_items("2", cancel_check=lambda: True))

        assert plex.query.call_count == 1
        assert sleeps == []

    def test_raises_when_the_libraries_cant_be_read(self, mock_config, monkeypatch):
        monkeypatch.setattr("media_preview_generator.servers.plex_client.time.sleep", lambda *_: None)
        wrapper = PlexServer(plex_server_config(mock_config))
        plex = MagicMock()
        plex.library.sections.side_effect = requests.exceptions.ConnectionError("Plex went away")
        wrapper._plex = plex

        with pytest.raises(requests.exceptions.ConnectionError):
            list(wrapper.list_items("2"))


class TestEpisodeIdentity:
    _EPISODE = (
        '<MediaContainer><Video type="episode" parentIndex="2" index="3" grandparentRatingKey="99" '
        'librarySectionID="7"><Guid id="imdb://tt5555555"/><Guid id="tvdb://9001"/></Video></MediaContainer>'
    )

    def _show(self, ordering=None):
        attr = f' showOrdering="{ordering}"' if ordering is not None else ""
        return (
            f'<MediaContainer><Directory type="show"{attr}><Guid id="tmdb://60625"/>'
            '<Guid id="tvdb://275274"/></Directory></MediaContainer>'
        )

    @staticmethod
    def _prefs(value):
        return f'<MediaContainer><Setting id="showOrdering" value="{value}"/></MediaContainer>'

    @pytest.mark.parametrize("ordering", ["aired", "dvd", "absolute", "tmdbAiring"])
    def test_episode_reports_its_own_tvdb_guid_and_show_ordering(self, plex_server_under_test, ordering):
        import xml.etree.ElementTree as ET

        conn = plex_server_under_test.connect.return_value
        conn.query.side_effect = [ET.fromstring(self._EPISODE), ET.fromstring(self._show(ordering))]
        out = plex_server_under_test.get_external_ids("1")
        assert (out["episode_tvdb"], out["episode_order"], out["tvdb"]) == ("9001", ordering, "275274")
        assert "multi_episode" not in out
        assert conn.query.call_count == 2

    def test_missing_ordering_and_no_episode_guid_stay_none_when_prefs_have_none(self, plex_server_under_test):
        import xml.etree.ElementTree as ET

        conn = plex_server_under_test.connect.return_value
        episode = '<MediaContainer><Video type="episode" parentIndex="2" index="3" grandparentRatingKey="99"/></MediaContainer>'
        conn.query.side_effect = [ET.fromstring(episode), ET.fromstring(self._show())]
        out = plex_server_under_test.get_external_ids("1")
        assert (out["episode_tvdb"], out["episode_order"]) == (None, None)
        assert conn.query.call_count == 2

    def test_missing_show_ordering_reads_the_library_default_once(self, plex_server_under_test):
        import xml.etree.ElementTree as ET

        conn = plex_server_under_test.connect.return_value

        def answer(path):
            if path.startswith("/library/sections/7/prefs"):
                return ET.fromstring(self._prefs("dvd"))
            if path.startswith("/library/metadata/99"):
                return ET.fromstring(self._show())
            return ET.fromstring(self._EPISODE)

        conn.query.side_effect = answer
        assert plex_server_under_test.get_external_ids("1")["episode_order"] == "dvd"
        assert plex_server_under_test.get_external_ids("2")["episode_order"] == "dvd"
        prefs = [c.args[0] for c in conn.query.call_args_list if "/prefs" in c.args[0]]
        assert prefs == ["/library/sections/7/prefs"]

    def test_the_library_default_is_used_when_the_setting_has_no_value(self, plex_server_under_test):
        import xml.etree.ElementTree as ET

        conn = plex_server_under_test.connect.return_value

        def answer(path):
            if "/prefs" in path:
                return ET.fromstring(
                    '<MediaContainer><Setting id="showOrdering" default="tmdbAiring"/></MediaContainer>'
                )
            if path.startswith("/library/metadata/99"):
                return ET.fromstring(self._show())
            return ET.fromstring(self._EPISODE)

        conn.query.side_effect = answer
        assert plex_server_under_test.get_external_ids("1")["episode_order"] == "tmdbAiring"

    def test_unreadable_library_prefs_leave_the_order_unknown(self, plex_server_under_test):
        import xml.etree.ElementTree as ET

        from media_preview_generator.markers.external_ids import ORDER_UNKNOWN

        conn = plex_server_under_test.connect.return_value

        def answer(path):
            if "/prefs" in path:
                raise RuntimeError("down")
            if path.startswith("/library/metadata/99"):
                return ET.fromstring(self._show())
            return ET.fromstring(self._EPISODE)

        conn.query.side_effect = answer
        out = plex_server_under_test.get_external_ids("1")
        assert out["episode_order"] == ORDER_UNKNOWN
        assert out["episode_tvdb"] == "9001"

    def test_a_failed_prefs_read_is_asked_again_and_a_good_one_is_kept(self, plex_server_under_test):
        import xml.etree.ElementTree as ET

        from media_preview_generator.markers.external_ids import ORDER_UNKNOWN

        conn = plex_server_under_test.connect.return_value
        results = [RuntimeError("down"), ET.fromstring(self._prefs("dvd"))]

        def answer(path):
            item = results.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        conn.query.side_effect = answer
        assert plex_server_under_test._section_show_ordering("7") == ORDER_UNKNOWN
        assert plex_server_under_test._section_show_ordering("7") == "dvd"
        assert plex_server_under_test._section_show_ordering("7") == "dvd"
        assert conn.query.call_count == 2

    def test_a_library_without_the_setting_is_cached_as_the_default(self, plex_server_under_test):
        import xml.etree.ElementTree as ET

        conn = plex_server_under_test.connect.return_value
        conn.query.return_value = ET.fromstring("<MediaContainer/>")
        assert plex_server_under_test._section_show_ordering("7") is None
        assert plex_server_under_test._section_show_ordering("7") is None
        assert conn.query.call_count == 1


class TestPhotoLibraries:
    """Videos in a Plex photo library are listed as clips (type 12), albums included."""

    @staticmethod
    def _key(sort: str, since: int = 0) -> str:
        return f"/library/sections/5/all?type=12&addedAt>>={since}&sort={sort},id:asc"

    def test_the_listing_key_filters_on_added_date_and_breaks_ties_on_the_id(self):
        from media_preview_generator.servers.plex_library import photo_videos_key

        assert photo_videos_key(5, sort="addedAt:desc") == self._key("addedAt:desc")
        assert photo_videos_key("5", sort="addedAt:asc", added_since=1700000000) == self._key("addedAt:asc", 1700000000)

    @staticmethod
    def _wrapper(mock_config, names: str):
        videos = [
            _video(f'ratingKey="{i}" type="clip" title="{n}" year="2024" addedAt="{i}"', f"/photos/{n}.mp4")
            for i, n in enumerate(names, start=1)
        ]
        return _listing_wrapper(mock_config, "photo", videos, key=5)

    @pytest.mark.parametrize(
        ("sort_by", "sort"), [("newest", "addedAt:desc"), ("oldest", "addedAt:asc"), (None, "addedAt:asc")]
    )
    def test_listing_pages_through_the_clip_key(self, mock_config, monkeypatch, sort_by, sort):
        monkeypatch.setattr("media_preview_generator.servers.plex_library._LIST_ITEMS_PAGE_SIZE", 2)
        wrapper, plex = self._wrapper(mock_config, "abc")

        items = list(wrapper.list_items("5", sort_by=sort_by))

        assert [i.remote_path for i in items] == [f"/photos/{n}.mp4" for n in "abc"]
        assert _asked(plex) == [(self._key(sort), start) for start in ("0", "2")]

    def test_a_listed_clip_carries_its_id_and_kind(self, mock_config):
        wrapper, _plex = self._wrapper(mock_config, "a")

        assert list(wrapper.list_items("5")) == [
            MediaItem(
                id="1",
                library_id="5",
                title="a",
                remote_path="/photos/a.mp4",
                added_at=datetime(1970, 1, 1, 0, 0, 1, tzinfo=UTC),
                media_type="photo",
                year=2024,
            )
        ]

    def test_a_music_library_is_still_skipped(self, mock_config):
        wrapper, plex = _listing_wrapper(mock_config, "track", [_video('ratingKey="1" title="a"', "/music/a.flac")])

        assert list(wrapper.list_items("2")) == []
        plex.query.assert_not_called()

    @pytest.mark.parametrize(
        ("metadata_type", "type_id"), [("photo", 12), ("movie", 1), ("episode", 4), ("track", None)]
    )
    def test_the_path_lookup_asks_for_the_librarys_video_type(self, mock_config, metadata_type, type_id):
        wrapper = PlexServer(plex_server_config(mock_config))
        section = MagicMock()
        section.key = 5
        section.METADATA_TYPE = metadata_type
        plex = MagicMock()
        plex.library.sections.return_value = [section]
        plex.fetchItems.return_value = []
        wrapper._plex = plex

        wrapper._resolve_one_path("/photos/a.mp4")

        keys = [c.args[0] for c in plex.fetchItems.call_args_list]
        assert keys == ([] if type_id is None else [f"/library/sections/5/all?type={type_id}&file=a.mp4"])

    @pytest.mark.parametrize(
        ("metadata_type", "enabled"), [("photo", False), ("movie", True), ("episode", True), ("track", True)]
    )
    def test_with_no_saved_choice_only_photo_libraries_start_off(self, mock_config, metadata_type, enabled):
        wrapper = PlexServer(plex_server_config(mock_config))
        section = MagicMock()
        section.key = 5
        section.title = "Library"
        section.locations = []
        section.METADATA_TYPE = metadata_type
        wrapper._plex = MagicMock()
        wrapper._plex.library.sections.return_value = [section]

        (lib,) = wrapper.list_libraries()

        assert (lib.kind, lib.enabled) == (metadata_type, enabled)

    @pytest.mark.parametrize("saved", [True, False])
    def test_a_saved_choice_wins_for_a_photo_library(self, saved):
        from media_preview_generator.servers.base import Library, ServerConfig

        cfg = ServerConfig(
            id="plex-1",
            type=ServerType.PLEX,
            name="Plex",
            enabled=True,
            url="http://plex:32400",
            auth={"token": "t"},
            libraries=[Library("5", "Phone", (), enabled=saved, kind="photo")],
        )
        wrapper = PlexServer(cfg)
        section = MagicMock()
        section.key = 5
        section.title = "Phone"
        section.locations = []
        section.METADATA_TYPE = "photo"
        wrapper._plex = MagicMock()
        wrapper._plex.library.sections.return_value = [section]

        (lib,) = wrapper.list_libraries()

        assert lib.enabled is saved


class TestSearchForUnderscoredTitle:
    """Phones name videos ``IMG_5858``, and Plex finds that title only when the underscore is kept."""

    @staticmethod
    def _plex(titles: list[str]) -> MagicMock:
        def video(title: str) -> MagicMock:
            path = f"/photos/{title}.MOV"
            part = MagicMock(file=path)
            return MagicMock(
                title=title,
                type="clip",
                METADATA_TYPE="clip",
                ratingKey=16,
                librarySectionID=1,
                year=2024,
                locations=[path],
                media=[MagicMock(parts=[part])],
            )

        def search(query: str, limit: int) -> list[MagicMock]:
            return [video(title) for title in titles if title.lower().startswith(query.lower())]

        return MagicMock(search=MagicMock(side_effect=search))

    @pytest.mark.parametrize(
        ("typed", "title", "asked"),
        [
            ("IMG_5858", "IMG_5858", ["IMG_5858"]),
            ("Beach_Day", "Beach Day", ["Beach_Day", "beach day"]),
            ("Beach Day", "Beach Day", ["beach day"]),
        ],
    )
    def test_finds_it(self, plex_wrapper, typed, title, asked):
        fake_plex = self._plex([title])
        with patch.object(PlexServer, "connect", return_value=fake_plex):
            found = plex_wrapper.search_suggestions(typed, limit=10)

        assert [(hit.title, hit.kind) for hit in found] == [(title, "clip")]
        assert [call.kwargs["query"] for call in fake_plex.search.call_args_list] == asked


class TestEmptyLibrarySelection:
    def test_set_vendor_extraction_changes_nothing_when_no_library_is_selected(self, plex_wrapper):
        section = MagicMock(type="movie", key="1")
        with patch.object(plex_wrapper, "connect") as connect:
            connect.return_value.library.sections.return_value = [section]
            results = plex_wrapper.set_vendor_extraction(scan_extraction=False, library_ids=[])

        assert results == {}
        section.editAdvanced.assert_not_called()


class _UnreadableHit:
    """A search hit whose lazy reload fails as its ``field`` is read."""

    type = "movie"
    title = "Heat"
    librarySectionID = 1
    year = 1995
    ratingKey = 1
    locations = ["/m/Heat/Heat.mkv"]

    def __init__(self, field):
        self._field = field

    def __getattribute__(self, name):
        if name == object.__getattribute__(self, "_field"):
            raise RuntimeError("reload failed")
        return object.__getattribute__(self, name)


class TestSearchSkipsOnlyTheHitItCantRead:
    GOOD = MagicMock(
        type="movie", title="Heat", librarySectionID=1, year=1995, ratingKey=2, locations=["/m/Heat 2/Heat.mkv"]
    )

    @pytest.mark.parametrize("field", ["locations", "librarySectionID"])
    def test_the_other_hit_is_still_returned(self, plex_server_under_test, field):
        plex_server_under_test.connect.return_value.search.return_value = [_UnreadableHit(field), self.GOOD]

        results = plex_server_under_test.search_suggestions("heat")

        assert len(results) == 1
        assert "/m/Heat 2/Heat.mkv" in str(results[0])

    def test_a_search_plex_refuses_raises(self, plex_server_under_test):
        """The caller turns it into a message; an empty list would read as 'no such file'."""
        plex_server_under_test.connect.return_value.search.side_effect = RuntimeError("refused")

        with pytest.raises(RuntimeError, match="refused"):
            plex_server_under_test.search_suggestions("heat")


class TestListItemsWhenPlexCannotBeAsked:
    def test_a_library_list_that_cannot_be_read_is_raised_not_listed_as_empty(self, plex_server_under_test):
        plex_server_under_test.connect.return_value.library.sections.side_effect = RuntimeError("busy")

        with pytest.raises(RuntimeError, match="busy"):
            list(plex_server_under_test.list_items("2"))
