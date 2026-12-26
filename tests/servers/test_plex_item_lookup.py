"""Looking one Plex item up: by path, by rating key, its bundle hash and external ids."""

# ruff: noqa: F811 - imported fixtures

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.servers import (
    Library,
    PlexServer,
    ServerType,
)
from media_preview_generator.servers.base import ItemLookupError
from tests.helpers.plex_wrapper import plex_server_under_test, plex_wrapper  # noqa: F401 - fixtures


class TestResolveItemToRemotePath:
    def test_returns_first_part_path(self, plex_wrapper):
        part = MagicMock()
        part.file = "/media/foo.mkv"
        media = MagicMock()
        media.parts = [part]
        item = MagicMock()
        item.media = [media]

        plex = MagicMock()
        plex.fetchItem.return_value = item
        plex_wrapper._plex = plex

        assert plex_wrapper.resolve_item_to_remote_path("42") == "/media/foo.mkv"
        plex.fetchItem.assert_called_once_with(42)

    def test_non_numeric_id_returns_none(self, plex_wrapper):
        plex_wrapper._plex = MagicMock()
        assert plex_wrapper.resolve_item_to_remote_path("abc") is None

    def test_lookup_failure_returns_none(self, plex_wrapper):
        plex = MagicMock()
        plex.fetchItem.side_effect = RuntimeError("not found")
        plex_wrapper._plex = plex

        assert plex_wrapper.resolve_item_to_remote_path("42") is None

    def test_no_media_parts_returns_none(self, plex_wrapper):
        item = MagicMock()
        item.media = []
        plex = MagicMock()
        plex.fetchItem.return_value = item
        plex_wrapper._plex = plex

        assert plex_wrapper.resolve_item_to_remote_path("42") is None

    def test_resolve_paths_returns_one_entry_per_version(self, plex_wrapper):
        """resolve_item_to_remote_paths must yield EVERY version's file (one per
        MediaPart) so a native webhook fans out to all versions, each tagged
        with the bare ratingKey, as a scan does (#268)."""

        def _part(f):
            p = MagicMock()
            p.file = f
            return p

        media1 = MagicMock()
        media1.parts = [_part("/data/Foo-1080p.mkv")]
        media2 = MagicMock()
        media2.parts = [_part("/data/Foo-2160p.mkv")]
        item = MagicMock()
        item.media = [media1, media2]
        plex = MagicMock()
        plex.fetchItem.return_value = item
        plex_wrapper._plex = plex

        result = plex_wrapper.resolve_item_to_remote_paths("/library/metadata/42")
        assert result == [("42", "/data/Foo-1080p.mkv"), ("42", "/data/Foo-2160p.mkv")]

    def test_resolve_paths_empty_on_lookup_failure(self, plex_wrapper):
        plex = MagicMock()
        plex.fetchItem.side_effect = RuntimeError("boom")
        plex_wrapper._plex = plex
        assert plex_wrapper.resolve_item_to_remote_paths("42") == []


class TestResolveOnePath:
    """Plex's per-server-view-path resolver hook (called by the base
    class wrapper for each candidate produced by
    ``expand_path_mapping_candidates``).

    Pins the ``file=<basename>`` filter. A ``section.all()`` walk would return the right id too, but it streams
    every item's metadata before filtering, 30-90 seconds on a large library.
    """

    def _section(self, *, key: str = "1", title: str = "Movies", metadata_type: str = "movie"):
        section = MagicMock()
        section.key = key
        section.title = title
        section.METADATA_TYPE = metadata_type
        return section

    def _item(self, *, rating_key: str, file_path: str):
        part = MagicMock()
        part.file = file_path
        media = MagicMock()
        media.parts = [part]
        item = MagicMock()
        item.media = [media]
        item.ratingKey = rating_key
        return item

    def test_uses_file_filter_not_section_all(self, plex_wrapper):
        """The resolver must hit
        ``/library/sections/{key}/all?type=<id>&file=<basename>``
        (Plex's indexed Path equality lookup, scoped to a media type)
        and must NOT call ``section.all()`` (the slow client-side
        walk). The ``type=`` parameter is REQUIRED — omitting it
        makes Plex return HTTP 500, so every webhook publish would be
        skipped as not in the library and retried until the last attempt.
        """
        section = self._section(key="1", metadata_type="movie")
        plex = MagicMock()
        plex.library.sections.return_value = [section]
        plex.fetchItems.return_value = [self._item(rating_key="100", file_path="/media/movies/Foo.mkv")]
        plex_wrapper._plex = plex

        result = plex_wrapper._resolve_one_path("/media/movies/Foo.mkv")

        assert result == "100"
        # The slow walk must not run.
        section.all.assert_not_called()
        # Fast path must use the URL-encoded file= filter against this section.
        plex.fetchItems.assert_called_once()
        ekey = plex.fetchItems.call_args.args[0]
        assert ekey.startswith("/library/sections/1/all?"), ekey
        assert "type=1" in ekey, (
            f"Plex's file= filter REQUIRES type=<media_type_id> (1=movie, 4=episode); "
            f"omitting type= returns HTTP 500 and silently bricks every reverse-lookup. "
            f"got {ekey!r}"
        )
        assert "file=Foo.mkv" in ekey, f"Expected file= filter on basename; got {ekey!r}"

    def test_url_encodes_basename_with_special_chars(self, plex_wrapper):
        """Filenames with spaces, parentheses, '+' etc. must be URL-encoded
        so Plex's query parser sees the basename literally.
        """
        section = self._section()
        plex = MagicMock()
        plex.library.sections.return_value = [section]
        plex.fetchItems.return_value = []
        plex_wrapper._plex = plex

        plex_wrapper._resolve_one_path("/media/Show (2024) S01E01.mkv")

        ekey = plex.fetchItems.call_args.args[0]
        assert "Show%20%282024%29%20S01E01.mkv" in ekey, f"Basename special chars must be percent-encoded; got {ekey!r}"

    def test_walks_every_section_until_match(self, plex_wrapper):
        """When section 1 has no match, section 2 is queried — the
        resolver isn't allowed to give up after a single section miss.
        """
        s1 = self._section(key="1", title="Movies")
        s2 = self._section(key="2", title="TV")
        plex = MagicMock()
        plex.library.sections.return_value = [s1, s2]
        # Section 1: query returns no match. Section 2: hit.
        plex.fetchItems.side_effect = [
            [],
            [self._item(rating_key="42", file_path="/media/tv/Show/S01E01.mkv")],
        ]
        plex_wrapper._plex = plex

        result = plex_wrapper._resolve_one_path("/media/tv/Show/S01E01.mkv")

        assert result == "42"
        assert plex.fetchItems.call_count == 2

    def test_target_tail_disambiguates_basename_collision(self, plex_wrapper):
        """Two items sharing a basename across libraries must NOT collide —
        the resolver verifies via the trailing two path components.
        ``/media/movies/Foo.mkv`` should match the movie, not the TV item
        also called ``Foo.mkv`` under a different parent dir.
        """
        section = self._section()
        plex = MagicMock()
        plex.library.sections.return_value = [section]
        plex.fetchItems.return_value = [
            self._item(rating_key="111", file_path="/media/tv/OtherShow/Foo.mkv"),
            self._item(rating_key="222", file_path="/media/movies/Foo.mkv"),
        ]
        plex_wrapper._plex = plex

        result = plex_wrapper._resolve_one_path("/media/movies/Foo.mkv")

        assert result == "222", "expected the movies-folder item, not the TV-folder collision"

    def test_every_item_holding_the_file_is_found(self, plex_wrapper):
        """A file in two libraries, or a double episode, is several Plex items: each has its own chapters (#420)."""
        plex = MagicMock()
        plex.library.sections.return_value = [self._section(key="1"), self._section(key="2")]
        plex.fetchItems.side_effect = [
            [
                self._item(rating_key="5", file_path="/media/tv/Show/S01E01-E02.mkv"),
                self._item(rating_key="6", file_path="/media/tv/Show/S01E01-E02.mkv"),
                self._item(rating_key="9", file_path="/media/tv/Other/S01E01-E02.mkv"),
            ],
            [self._item(rating_key="70", file_path="/media/tv/Show/S01E01-E02.mkv")],
        ]
        plex_wrapper._plex = plex

        file = "/media/tv/Show/S01E01-E02.mkv"
        assert list(plex_wrapper._items_at_path(file)) == [("5", file), ("6", file), ("70", file)]

    def test_a_movie_item_comes_before_the_photo_librarys_copy(self, plex_wrapper):
        file = "/media/home/a.mp4"
        plex = MagicMock()
        plex.library.sections.return_value = [
            self._section(key="1", metadata_type="photo"),
            self._section(key="2", metadata_type="movie"),
        ]
        keys = {"/library/sections/1/all?type=12": "10", "/library/sections/2/all?type=1": "20"}
        plex.fetchItems.side_effect = lambda ekey: [self._item(rating_key=keys[ekey.split("&")[0]], file_path=file)]
        plex_wrapper._plex = plex

        assert list(plex_wrapper._items_at_path(file)) == [("20", file), ("10", file)]

    def test_empty_path_returns_none_without_querying(self, plex_wrapper):
        plex = MagicMock()
        plex_wrapper._plex = plex

        assert plex_wrapper._resolve_one_path("") is None
        plex.library.sections.assert_not_called()

    def test_disabled_library_is_skipped_when_plex_library_ids_set(self, plex_wrapper):
        """When the saved libraries leave out one
        the user has disabled, the resolver must NOT walk the disabled
        sections.

        A movie with the same basename in an enabled HD library and a disabled 4K one: the disabled library's
        ratingKey would make ``server_owns_path`` (enabled libraries only) drop the publisher, so nothing is
        published for the movie the user wanted.
        """
        section_enabled = self._section(key="1", title="Movies HD", metadata_type="movie")
        section_disabled = self._section(key="2", title="Movies 4K", metadata_type="movie")
        plex = MagicMock()
        plex.library.sections.return_value = [section_disabled, section_enabled]
        plex.fetchItems.return_value = [self._item(rating_key="100", file_path="/media/movies/Foo.mkv")]
        plex_wrapper._plex = plex
        # User has only enabled the HD library (key=1).
        plex_wrapper.server_config.libraries = [Library(id="1", name="Movies HD", remote_paths=(), enabled=True)]

        plex_wrapper._resolve_one_path("/media/movies/Foo.mkv")

        # Disabled library (key=2) must NOT be queried — only the
        # enabled one (key=1).
        keys_queried = [
            call.args[0].split("/library/sections/")[1].split("/")[0] for call in plex.fetchItems.call_args_list
        ]
        assert "2" not in keys_queried, (
            f"Disabled library key=2 (Movies 4K) was queried; only enabled key=1 should be. "
            f"keys_queried={keys_queried!r}"
        )
        assert "1" in keys_queried, f"Enabled library key=1 should be queried; got {keys_queried!r}"

    def test_section_query_failure_falls_through_to_next_section(self, plex_wrapper):
        """A single section's HTTP failure must not prevent matching in
        the next section — best-effort per-section iteration.
        """
        s1 = self._section(key="1")
        s2 = self._section(key="2")
        plex = MagicMock()
        plex.library.sections.return_value = [s1, s2]
        plex.fetchItems.side_effect = [
            RuntimeError("section 1 transient 5xx"),
            [self._item(rating_key="9", file_path="/media/movies/Foo.mkv")],
        ]
        plex_wrapper._plex = plex

        result = plex_wrapper._resolve_one_path("/media/movies/Foo.mkv")

        assert result == "9"


class TestResolveScopedToLibraries:
    """Intro & Credits resolves in the libraries that hold the file, whatever their preview opt-in.

    Movies (section 1) has previews on; TV Shows (section 2) has previews off because Plex makes its own thumbnails,
    and Intro & Credits is on there. The preview path keeps searching only preview-enabled sections.
    """

    EPISODE = "/tv/Show/Season 01/Show S01E01.mkv"

    def _server(self, *, tv_previews: bool):
        from media_preview_generator.servers.base import Library, ServerConfig

        cfg = ServerConfig(
            id="plex-1",
            type=ServerType.PLEX,
            name="Plex",
            enabled=True,
            url="http://plex:32400",
            auth={"token": "t"},
            libraries=[
                Library("1", "Movies", ("/movies",), enabled=True),
                Library("2", "TV Shows", ("/tv",), enabled=tv_previews),
            ],
        )
        server = PlexServer(cfg)
        movies, tv = MagicMock(), MagicMock()
        movies.key, movies.title, movies.METADATA_TYPE = 1, "Movies", "movie"
        tv.key, tv.title, tv.METADATA_TYPE = 2, "TV Shows", "episode"
        episode = MagicMock(ratingKey=42)
        episode.media = [MagicMock(parts=[MagicMock(file=self.EPISODE)])]
        in_section = {"1": [], "2": [episode]}
        plex = MagicMock()
        plex.library.sections.return_value = [movies, tv]
        # Plex answers per section: only section 2's file= query holds the episode.
        plex.fetchItems.side_effect = lambda ekey: in_section[ekey.split("/library/sections/")[1].split("/")[0]]
        server._plex = plex
        return server, plex

    @pytest.mark.parametrize("tv_previews", [False, True], ids=["tv-previews-off", "tv-previews-on"])
    def test_markers_caller_finds_the_episode_in_its_library(self, tv_previews):
        server, plex = self._server(tv_previews=tv_previews)
        with patch(
            "media_preview_generator.servers.plex_client.retry_plex_call", side_effect=lambda f, *a, **k: f(*a, **k)
        ):
            assert server.resolve_remote_path_to_item_id(self.EPISODE, library_ids=["2"]) == "42"
        sections = [c.args[0].split("/library/sections/")[1].split("/")[0] for c in plex.fetchItems.call_args_list]
        assert sections == ["2"]

    @pytest.mark.parametrize(("tv_previews", "expected"), [(False, None), (True, "42")])
    def test_preview_caller_keeps_the_preview_library_filter(self, tv_previews, expected):
        server, plex = self._server(tv_previews=tv_previews)
        with patch(
            "media_preview_generator.servers.plex_client.retry_plex_call", side_effect=lambda f, *a, **k: f(*a, **k)
        ):
            assert server.resolve_remote_path_to_item_id(self.EPISODE) == expected
        sections = [c.args[0].split("/library/sections/")[1].split("/")[0] for c in plex.fetchItems.call_args_list]
        assert sections == (["1"] if not tv_previews else ["1", "2"])


class TestGetBundleMetadata:
    """get_bundle_metadata is the canary's path to Plex's bundle hash.

    The /tree URL must never double-prefix ``/library/metadata/``. A caller that passes the full path
    (``/library/metadata/557676``) would otherwise ask for ``/library/metadata//library/metadata/557676/tree``,
    whose 404 reads as "no MediaPart with bundle hash yet" and skips the file as not indexed.

    So both input shapes, the bare ratingKey and the URL form, are asserted to give the exact same URL.
    """

    def _xml_with_part(self, hash_value: str, file_path: str):
        from xml.etree import ElementTree as ET

        root = ET.fromstring(
            f"<MediaContainer><MetadataItem><MediaItem>"
            f'<MediaPart hash="{hash_value}" file="{file_path}" />'
            f"</MediaItem></MetadataItem></MediaContainer>"
        )
        return root

    def test_bare_rating_key_builds_correct_url(self, plex_wrapper):
        plex = MagicMock()
        plex.query.return_value = self._xml_with_part("abc123", "/data/foo.mkv")
        plex_wrapper._plex = plex

        result = plex_wrapper.get_bundle_metadata("557676")

        # Exact URL — must NOT have any duplicated prefix.
        plex.query.assert_called_once_with("/library/metadata/557676/tree")
        assert result == [("abc123", "/data/foo.mkv")]

    def test_full_path_form_does_not_double_the_prefix(self, plex_wrapper):
        """``/library/metadata/<id>`` as the item id gives the same single-prefix /tree URL as the bare ratingKey."""
        plex = MagicMock()
        plex.query.return_value = self._xml_with_part("abc123", "/data/foo.mkv")
        plex_wrapper._plex = plex

        result = plex_wrapper.get_bundle_metadata("/library/metadata/557676")

        plex.query.assert_called_once_with("/library/metadata/557676/tree")
        # No "/library/metadata//library/metadata/..." anywhere.
        called_url = plex.query.call_args.args[0]
        assert "//library/metadata" not in called_url, (
            f"URL doubled the prefix: {called_url!r} — webhooks would 404 silently"
        )
        assert called_url.count("/library/metadata/") == 1
        assert result == [("abc123", "/data/foo.mkv")]

    def test_extracts_every_mediapart_with_hash(self, plex_wrapper):
        """Multi-part items (e.g. multi-disc movies) report several MediaParts."""
        from xml.etree import ElementTree as ET

        plex = MagicMock()
        plex.query.return_value = ET.fromstring(
            "<MediaContainer><MetadataItem><MediaItem>"
            '<MediaPart hash="hash1" file="/data/disc1.mkv" />'
            '<MediaPart hash="hash2" file="/data/disc2.mkv" />'
            "</MediaItem></MetadataItem></MediaContainer>"
        )
        plex_wrapper._plex = plex

        result = plex_wrapper.get_bundle_metadata("12345")

        assert ("hash1", "/data/disc1.mkv") in result
        assert ("hash2", "/data/disc2.mkv") in result

    def test_skips_mediaparts_with_empty_hash(self, plex_wrapper):
        """A MediaPart without a hash attribute means deep analysis hasn't
        completed for that part. These should be filtered, not crash."""
        from xml.etree import ElementTree as ET

        plex = MagicMock()
        plex.query.return_value = ET.fromstring(
            "<MediaContainer><MetadataItem><MediaItem>"
            '<MediaPart file="/data/no-hash.mkv" />'
            '<MediaPart hash="hash2" file="/data/has-hash.mkv" />'
            "</MediaItem></MetadataItem></MediaContainer>"
        )
        plex_wrapper._plex = plex

        result = plex_wrapper.get_bundle_metadata("12345")

        assert result == [("hash2", "/data/has-hash.mkv")]

    def test_query_failure_returns_empty_list(self, plex_wrapper):
        """When the /tree query raises (404, network, anything), return []
        so the publisher routes the file to the slow-backoff retry queue
        instead of crashing the dispatcher."""
        plex = MagicMock()
        plex.query.side_effect = Exception("(404) not_found")
        plex_wrapper._plex = plex

        assert plex_wrapper.get_bundle_metadata("12345") == []

    def test_empty_item_id_returns_empty_without_query(self, plex_wrapper):
        """Empty/None item_id must NOT issue a malformed query."""
        plex = MagicMock()
        plex_wrapper._plex = plex

        assert plex_wrapper.get_bundle_metadata("") == []
        assert plex_wrapper.get_bundle_metadata(None) == []  # type: ignore[arg-type]
        plex.query.assert_not_called()


class TestGetExternalIds:
    def _xml(self, text):
        import xml.etree.ElementTree as ET

        return ET.fromstring(text)

    def test_episode_uses_show_guids_and_indexes(self, plex_server_under_test):
        episode = self._xml(
            '<MediaContainer><Video type="episode" parentIndex="1" index="3" grandparentRatingKey="99">'
            '<Guid id="imdb://tt5555555"/></Video></MediaContainer>'
        )
        show = self._xml(
            '<MediaContainer><Directory type="show"><Guid id="imdb://tt2861424"/><Guid id="tmdb://60625"/>'
            '<Guid id="tvdb://275274"/></Directory></MediaContainer>'
        )
        conn = plex_server_under_test.connect.return_value
        conn.query.side_effect = [episode, show]
        ids = plex_server_under_test.get_external_ids("/library/metadata/123")
        assert ids == {
            "kind": "episode",
            "tmdb": "60625",
            "imdb": "tt2861424",
            "tvdb": "275274",
            "season": 1,
            "episode": 3,
            "episode_tvdb": None,
            "episode_order": None,
        }
        assert [c.args[0] for c in conn.query.call_args_list] == [
            "/library/metadata/123?includeGuids=1",
            "/library/metadata/99?includeGuids=1",
        ]

    def test_movie(self, plex_server_under_test):
        movie = self._xml(
            '<MediaContainer><Video type="movie" title="Toy Story" originalTitle="Toy Story Original" year="1995">'
            '<Guid id="tmdb://862"/>'
            '<Guid id="imdb://tt0114709"/></Video></MediaContainer>'
        )
        plex_server_under_test.connect.return_value.query.return_value = movie
        # The movie's own title and year come with its ids (the Intro & Credits job log names it by them).
        assert plex_server_under_test.get_external_ids("862") == {
            "kind": "movie",
            "tmdb": "862",
            "imdb": "tt0114709",
            "tvdb": None,
            "season": None,
            "episode": None,
            "title": "Toy Story",
            "year": "1995",
            "original_title": "Toy Story Original",
        }

    def test_query_failure_returns_none(self, plex_server_under_test):
        plex_server_under_test.connect.return_value.query.side_effect = RuntimeError("down")
        assert plex_server_under_test.get_external_ids("1") is None

    def test_grandparent_query_failure_keeps_season_episode_but_no_ids(self, plex_server_under_test):
        """Verified on a real Plex: a show-guid lookup

        failure must NEVER fall back to the episode's own (wrong, episode-scoped)
        guids — that leaks an episode id into the series-id slot, which sends
        another show's markers to this file. kind/season/episode are still
        reported; tmdb/imdb/tvdb stay None."""
        episode = self._xml(
            '<MediaContainer><Video type="episode" parentIndex="1" index="3" grandparentRatingKey="99">'
            '<Guid id="imdb://tt5555555"/></Video></MediaContainer>'
        )
        conn = plex_server_under_test.connect.return_value
        conn.query.side_effect = [episode, RuntimeError("show down")]
        ids = plex_server_under_test.get_external_ids("123")
        assert ids == {
            "kind": "episode",
            "tmdb": None,
            "imdb": None,
            "tvdb": None,
            "season": 1,
            "episode": 3,
            "episode_tvdb": None,
            "episode_order": "?",
        }

    def test_grandparent_lookup_empty_keeps_season_episode_but_no_ids(self, plex_server_under_test):
        """An empty show container (no children

        at all) must NOT fall back to the episode's own guids either — same
        leak as above, just via a different failure shape (empty vs. raising)."""
        episode = self._xml(
            '<MediaContainer><Video type="episode" parentIndex="1" index="3" grandparentRatingKey="99">'
            '<Guid id="imdb://tt5555555"/></Video></MediaContainer>'
        )
        empty_show = self._xml("<MediaContainer></MediaContainer>")
        conn = plex_server_under_test.connect.return_value
        conn.query.side_effect = [episode, empty_show]
        ids = plex_server_under_test.get_external_ids("123")
        assert ids == {
            "kind": "episode",
            "tmdb": None,
            "imdb": None,
            "tvdb": None,
            "season": 1,
            "episode": 3,
            "episode_tvdb": None,
            "episode_order": "?",
        }

    def test_episode_without_grandparent_key_keeps_season_episode_but_no_ids(self, plex_server_under_test):
        """No grandparentRatingKey at all (e.g. a

        loose episode file Plex hasn't fully indexed into a show) must not
        fall back to the episode's own guids, and must not issue a second
        query at all."""
        episode = self._xml(
            '<MediaContainer><Video type="episode" parentIndex="1" index="3">'
            '<Guid id="imdb://tt5555555"/></Video></MediaContainer>'
        )
        conn = plex_server_under_test.connect.return_value
        conn.query.return_value = episode
        ids = plex_server_under_test.get_external_ids("1")
        assert ids == {
            "kind": "episode",
            "tmdb": None,
            "imdb": None,
            "tvdb": None,
            "season": 1,
            "episode": 3,
            "episode_tvdb": None,
            "episode_order": None,
        }
        conn.query.assert_called_once()

    def test_unknown_type_maps_to_unknown_kind_with_no_ids(self, plex_server_under_test):
        """An unrecognised type (e.g. the show

        item itself) reports NO ids at all, not just kind="unknown" with the
        node's own guids still leaking through."""
        node = self._xml('<MediaContainer><Directory type="show"><Guid id="tmdb://1"/></Directory></MediaContainer>')
        conn = plex_server_under_test.connect.return_value
        conn.query.return_value = node
        ids = plex_server_under_test.get_external_ids("5")
        assert ids == {"kind": "unknown", "tmdb": None, "imdb": None, "tvdb": None, "season": None, "episode": None}
        conn.query.assert_called_once()  # no further lookup for an unrecognised kind

    def test_movie_never_reports_tvdb_even_if_present(self, plex_server_under_test):
        """Movies never report a tvdb id — different id space."""
        movie = self._xml(
            '<MediaContainer><Video type="movie"><Guid id="tmdb://862"/><Guid id="tvdb://999"/>'
            "</Video></MediaContainer>"
        )
        plex_server_under_test.connect.return_value.query.return_value = movie
        ids = plex_server_under_test.get_external_ids("1")
        assert ids["tvdb"] is None
        assert ids["tmdb"] == "862"

    def test_empty_item_id_returns_none_without_query(self, plex_server_under_test):
        assert plex_server_under_test.get_external_ids("") is None
        assert plex_server_under_test.get_external_ids(None) is None
        plex_server_under_test.connect.return_value.put.assert_not_called()

    def test_missing_parent_and_index_become_none(self, plex_server_under_test):
        episode = self._xml('<MediaContainer><Video type="episode" grandparentRatingKey="99"></Video></MediaContainer>')
        show = self._xml('<MediaContainer><Directory type="show"><Guid id="tvdb://1"/></Directory></MediaContainer>')
        conn = plex_server_under_test.connect.return_value
        conn.query.side_effect = [episode, show]
        ids = plex_server_under_test.get_external_ids("1")
        assert ids["season"] is None
        assert ids["episode"] is None


class TestEmptyTreeAnswer:
    def test_an_empty_answer_is_a_failed_lookup(self, plex_server_under_test):
        """plexapi gives None for a 200 with no body."""
        plex_server_under_test.connect.return_value.query.return_value = None

        assert plex_server_under_test.get_bundle_parts("7") == []


class TestSingularPathIsTheFirstOfThePlural:
    def test_the_api_path_form_of_an_item_id_is_accepted(self, plex_server_under_test):
        conn = plex_server_under_test.connect.return_value
        part = MagicMock(file="/m/a.mkv")
        conn.fetchItem.return_value = MagicMock(media=[MagicMock(parts=[part])])

        assert plex_server_under_test.resolve_item_to_remote_path("/library/metadata/7") == "/m/a.mkv"
        conn.fetchItem.assert_called_once_with(7)


def _plex_holding(server, files_by_key, *, sections=("1",)):
    """Answer the reverse lookup's ``file=`` query of each section with these items."""
    conn = server.connect.return_value
    conn.library.sections.return_value = [MagicMock(key=key, METADATA_TYPE="episode") for key in sections]
    conn.fetchItems.return_value = [
        MagicMock(ratingKey=key, media=[MagicMock(parts=[MagicMock(file=file)])]) for key, file in files_by_key
    ]
    return conn


class TestPathLookupPicksTheRightFile:
    OTHER = "/tv/Show B/Season 01/S01E01.mkv"
    MINE = "/tv/Show A/Season 01/S01E01.mkv"

    def test_the_exact_file_wins_over_an_earlier_one_with_the_same_folder_and_name(self, plex_server_under_test):
        _plex_holding(plex_server_under_test, [("1", self.OTHER), ("2", self.MINE)])

        assert plex_server_under_test._resolve_one_path(self.MINE) == "2"

    def test_two_different_files_with_the_same_tail_resolve_to_nothing(self, plex_server_under_test):
        _plex_holding(
            plex_server_under_test,
            [("1", "/tv/Show A/Season 01/S01E01.mkv"), ("2", "/tv4k/Show A/Season 01/S01E01.mkv")],
        )

        assert plex_server_under_test._resolve_one_path("/mnt/elsewhere/Show A/Season 01/S01E01.mkv") is None

    def test_another_shows_file_is_not_taken_for_one_plex_has_not_scanned_yet(self, plex_server_under_test):
        """Plex answers the file name query with the only ``Season 01/S01E01.mkv`` it knows."""
        _plex_holding(plex_server_under_test, [("1", self.OTHER)])

        assert plex_server_under_test._resolve_one_path(self.MINE) is None

    def test_an_unmapped_season_file_still_resolves_by_its_show_folder(self, plex_server_under_test):
        _plex_holding(plex_server_under_test, [("2", self.MINE)])

        assert plex_server_under_test._resolve_one_path("/mnt/elsewhere/Show A/Season 01/S01E01.mkv") == "2"

    def test_a_mapped_exact_file_wins_before_the_unmapped_tail(self, plex_server_under_test):
        """The unmapped app path is tried first; the exact Plex path is one mapping away."""
        _plex_holding(plex_server_under_test, [("1", self.OTHER), ("2", self.MINE)])
        plex_server_under_test.server_config.path_mappings = [{"remote_prefix": "/tv", "local_prefix": "/data/tv"}]

        assert plex_server_under_test.resolve_remote_path_to_item_id("/data/tv/Show A/Season 01/S01E01.mkv") == "2"

    def test_a_folder_name_is_matched_whole(self, plex_server_under_test):
        _plex_holding(plex_server_under_test, [("1", "/movies/Other Film/Film.mkv")])

        assert plex_server_under_test._resolve_one_path("/data/Film/Film.mkv") is None

    def test_one_file_held_by_two_items_still_resolves_by_its_tail(self, plex_server_under_test):
        """A double episode: two items, one file."""
        _plex_holding(plex_server_under_test, [("5", self.MINE), ("6", self.MINE)])

        found = list(plex_server_under_test._items_at_path("/mnt/Show A/Season 01/S01E01.mkv"))

        assert found == [("5", self.MINE), ("6", self.MINE)]

    def test_a_tail_match_is_not_trusted_while_a_library_could_not_be_read(self, plex_server_under_test):
        conn = _plex_holding(plex_server_under_test, [], sections=("1", "2"))
        only = MagicMock(ratingKey="1", media=[MagicMock(parts=[MagicMock(file=self.OTHER)])])
        conn.fetchItems.side_effect = [[only], RuntimeError("busy")]

        with pytest.raises(ItemLookupError, match="busy"):
            plex_server_under_test._resolve_one_path(self.MINE)


@pytest.mark.parametrize(
    ("value", "key"),
    [
        ("557676", "557676"),
        (" /library/metadata/557676 ", "557676"),
        (7, "7"),
        ("", None),
        (None, None),
        ("abc", None),
        ("١٢", None),
        ("/library/metadata/", None),
    ],
)
def test_bare_rating_key(value, key):
    from media_preview_generator.rating_key import bare_rating_key

    assert bare_rating_key(value) == key
