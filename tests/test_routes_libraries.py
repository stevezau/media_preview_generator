"""The libraries API, how a library is typed, and the media search."""

# ruff: noqa: F811 - imported fixtures

from unittest.mock import MagicMock, patch

import pytest

from tests.helpers.routes_app import (
    _api_headers,
    client,  # noqa: F401 - fixtures
)

SHARED_FLASK_APP = True


MODULE_APP_ENV = {"CONFIG_DIR": "{config_dir}", "WEB_AUTH_TOKEN": "test-token-12345678", "WEB_PORT": "8099"}


MODULE_APP_SETTINGS = {"setup_complete": True}


MODULE_APP_AUTH_TOKEN = "test-token-12345678"


# The api blueprint is exempt from CSRF; tests of the forms turn it on themselves.
MODULE_APP_CONFIG = {"WTF_CSRF_ENABLED": False}


# ---------------------------------------------------------------------------
# Libraries API
# ---------------------------------------------------------------------------


class TestLibrariesAPI:
    """Test /api/libraries endpoint."""

    @patch("requests.get")
    def test_the_flat_plex_settings_of_a_removed_server_list_nothing(self, mock_get, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().apply_changes(
            updates={"plex_url": "http://plex:32400", "plex_token": "test-token", "media_servers": []}
        )

        resp = client.get("/api/libraries", headers=_api_headers())

        assert (resp.status_code, resp.get_json()) == (200, {"libraries": []})
        mock_get.assert_not_called()

    @pytest.mark.parametrize("query", ["url=http://plex:32400", "token=t", "url=&token=", "server_id=a&token=t"])
    def test_an_address_or_token_in_the_query_is_refused(self, client, query):
        """They were once read; ignoring them would answer with other servers' libraries."""
        resp = client.get(f"/api/libraries?{query}", headers=_api_headers())

        assert resp.status_code == 400
        assert "server_id" in resp.get_json()["error"]

    def test_get_libraries_filters_out_disabled_libraries(self, client):
        """/api/libraries hides libraries turned off in Edit server: the job picker must not offer one that the
        scan's enumerator (``_shared``) then skips on ``lib.enabled``.
        """
        from media_preview_generator.servers.base import Library
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.set(
            "media_servers",
            [
                {
                    "id": "plex-test",
                    "type": "plex",
                    "name": "Test Plex",
                    "enabled": True,
                    "url": "http://plex:32400",
                    "auth": {"token": "tok"},
                    "libraries": [
                        {"id": "1", "name": "Movies", "enabled": True, "kind": "movie"},
                        {"id": "2", "name": "TV", "enabled": False, "kind": "episode"},
                        {"id": "3", "name": "Audiobooks", "enabled": False, "kind": "track"},
                    ],
                }
            ],
        )

        fake_server = MagicMock()
        fake_server.list_libraries.return_value = [
            Library(id="1", name="Movies", enabled=True, kind="movie", remote_paths=()),
            Library(id="2", name="TV", enabled=False, kind="episode", remote_paths=()),
            Library(id="3", name="Audiobooks", enabled=False, kind="track", remote_paths=()),
            # Made on the server after the last refresh: a scan leaves it out, so the picker does too.
            Library(id="4", name="New", enabled=True, kind="movie", remote_paths=()),
        ]
        fake_registry = MagicMock()
        fake_registry.get.return_value = fake_server

        with patch(
            "media_preview_generator.servers.ServerRegistry.from_settings",
            return_value=fake_registry,
        ):
            resp = client.get("/api/libraries", headers=_api_headers())

        assert resp.status_code == 200
        data = resp.get_json()
        ids = [lib["id"] for lib in data["libraries"]]
        # By id, not by count: a disabled library must not reach the picker whatever the order or names.
        assert "1" in ids, f"enabled library 'Movies' (id=1) must be in response; got {ids!r}"
        assert "2" not in ids, f"disabled library 'TV' (id=2) must be filtered; got {ids!r}"
        assert "3" not in ids, f"disabled library 'Audiobooks' (id=3) must be filtered; got {ids!r}"
        assert "4" not in ids, f"a library not in the saved list must be filtered; got {ids!r}"

    def test_get_libraries_no_config(self, client):
        """Libraries endpoint with no Plex AND no other media servers returns
        empty (multi-server world: 'no config' = no media servers configured,
        which is a clean empty list, not an error).
        """
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.set("media_servers", [])
        resp = client.get("/api/libraries", headers=_api_headers())
        assert resp.status_code == 200
        body = resp.get_json()
        assert "libraries" in body
        assert body["libraries"] == []


# ---------------------------------------------------------------------------
# Fetch Libraries Via HTTP (unit)
# ---------------------------------------------------------------------------


class TestFetchLibrariesViaHTTP:
    """Test _fetch_libraries_via_http helper."""

    @patch("requests.get")
    def test_fetch_libraries_lists_every_type_previews_are_made_for(self, mock_get):
        from media_preview_generator.web.plex_libraries import _fetch_libraries_via_http

        mock_response = MagicMock()
        mock_response.json.return_value = {
            "MediaContainer": {
                "Directory": [
                    {"key": "1", "title": "Movies", "type": "movie", "totalSize": 50},
                    {"key": "2", "title": "TV", "type": "show", "totalSize": 20},
                    {"key": "3", "title": "Phone", "type": "photo"},
                    {"key": "4", "title": "Music", "type": "artist"},
                ]
            }
        }
        mock_response.raise_for_status = MagicMock()
        mock_get.return_value = mock_response
        result = _fetch_libraries_via_http("http://plex:32400", "token")
        assert [lib["name"] for lib in result] == ["Movies", "TV", "Phone"]
        assert (result[2]["type"], result[2]["display_type"]) == ("photo", "photo")
        assert result[0]["name"] == "Movies"
        assert result[0]["type"] == "movie"
        assert result[1]["name"] == "TV"
        assert result[1]["type"] == "show"
        assert "count" not in result[0]
        assert mock_get.call_args.kwargs["verify"] is True

    @patch("requests.get")
    def test_fetch_libraries_can_disable_ssl_verification(self, mock_get):
        from media_preview_generator.web.plex_libraries import _fetch_libraries_via_http

        mock_response = MagicMock()
        mock_response.json.return_value = {"MediaContainer": {"Directory": []}}
        mock_response.raise_for_status = MagicMock()
        mock_get.return_value = mock_response

        _fetch_libraries_via_http(
            "https://plex.example:32400",
            "token",
            verify_ssl=False,
        )
        assert mock_get.call_args.kwargs["verify"] is False


# ---------------------------------------------------------------------------
# Library type classification (pure function)
# ---------------------------------------------------------------------------


class TestClassifyLibraryType:
    """Test classify_library_type() library-type derivation."""

    def test_movie_section_returns_movie(self):
        from media_preview_generator.web.plex_libraries import classify_library_type

        assert classify_library_type("movie", "tv.plex.agents.movie") == "movie"

    def test_movie_with_none_agent_returns_other_videos(self):
        from media_preview_generator.web.plex_libraries import classify_library_type

        assert classify_library_type("movie", "com.plexapp.agents.none") == "other_videos"

    def test_show_section_returns_show(self):
        from media_preview_generator.web.plex_libraries import classify_library_type

        assert classify_library_type("show", "tv.plex.agents.series") == "show"

    def test_show_with_sportarr_agent_returns_sports(self):
        from media_preview_generator.web.plex_libraries import classify_library_type

        assert classify_library_type("show", "dev.sportarr.agents.sports") == "sports"

    def test_show_with_sportscanner_agent_returns_sports(self):
        from media_preview_generator.web.plex_libraries import classify_library_type

        assert classify_library_type("show", "com.plexapp.agents.sportscanner") == "sports"

    def test_show_sports_pattern_is_case_insensitive(self):
        from media_preview_generator.web.plex_libraries import classify_library_type

        assert classify_library_type("show", "SportArr.Main") == "sports"

    def test_show_with_none_agent_falls_through_to_show(self):
        from media_preview_generator.web.plex_libraries import classify_library_type

        # agent=None should not crash and should fall through to plain "show"
        assert classify_library_type("show", None) == "show"

    def test_unknown_section_type_passes_through(self):
        from media_preview_generator.web.plex_libraries import classify_library_type

        assert classify_library_type("photo", "agent.photos") == "photo"


class TestMediaSearch:
    """/api/media/search — the Manual Generation typeahead backend.

    Fans ``search_suggestions`` across enabled servers, translates each hit's
    server-side paths to local container paths, and collapses identical hits
    that several servers report. Matrix: path mapping, multi-server dedup,
    server scope, disabled-server skipping, short-query guard.
    """

    @staticmethod
    def _cfg(server_id, name, *, enabled=True, mappings=None):
        from media_preview_generator.servers.base import ServerConfig, ServerType

        return ServerConfig(
            id=server_id,
            type=ServerType.PLEX,
            name=name,
            enabled=enabled,
            url=f"http://{name}:32400",
            auth={"token": "t"},
            path_mappings=mappings or [],
        )

    class _FakeServer:
        def __init__(self, server_id, suggestions, call_log):
            self._id = server_id
            self._suggestions = suggestions
            self._call_log = call_log

        def search_suggestions(self, query, limit=20):
            self._call_log.append(self._id)
            return self._suggestions

    @classmethod
    def _registry(cls, entries, call_log):
        """Build a fake ServerRegistry. ``entries`` = [(cfg, suggestions)]."""
        configs = [cfg for cfg, _ in entries]
        servers = {cfg.id: cls._FakeServer(cfg.id, sugg, call_log) for cfg, sugg in entries}

        class _FakeRegistry:
            def configs(self):
                return configs

            def get(self, server_id):
                return servers.get(server_id)

        return _FakeRegistry()

    def _patch_registry(self, registry):
        return patch(
            "media_preview_generator.servers.ServerRegistry.from_settings",
            return_value=registry,
        )

    def test_short_query_returns_400(self, client):
        resp = client.get("/api/media/search?q=a", headers=_api_headers())
        assert resp.status_code == 400
        assert resp.get_json()["results"] == []

    def test_maps_remote_paths_to_local(self, client):
        from media_preview_generator.servers.base import MediaSuggestion

        cfg = self._cfg(
            "plex-1",
            "Plex",
            mappings=[{"remote_prefix": "/remote", "local_prefix": "/local"}],
        )
        sugg = [
            MediaSuggestion(
                kind="show",
                title="Ben 10",
                year=2005,
                remote_paths=("/remote/TV/Ben 10", "/remote2/TV/Ben 10"),
                child_count=52,
            )
        ]
        call_log = []
        with self._patch_registry(self._registry([(cfg, sugg)], call_log)):
            resp = client.get("/api/media/search?q=ben 10", headers=_api_headers())

        assert resp.status_code == 200
        results = resp.get_json()["results"]
        assert len(results) == 1
        row = results[0]
        assert row["kind"] == "show"
        assert row["child_count"] == 52
        # First path mapped /remote→/local; second has no mapping so passes through.
        assert row["paths"] == ["/local/TV/Ben 10", "/remote2/TV/Ben 10"]
        assert [s["id"] for s in row["servers"]] == ["plex-1"]

    def test_dedups_identical_hits_across_servers(self, client):
        from media_preview_generator.servers.base import MediaSuggestion

        # Two servers expose the same disk, so both report the same local path.
        sugg = [
            MediaSuggestion(kind="movie", title="Inception", year=2010, remote_paths=("/data/Movies/Inception.mkv",))
        ]
        entries = [
            (self._cfg("plex-1", "PlexA"), list(sugg)),
            (self._cfg("plex-2", "PlexB"), list(sugg)),
        ]
        call_log = []
        with self._patch_registry(self._registry(entries, call_log)):
            resp = client.get("/api/media/search?q=inception", headers=_api_headers())

        results = resp.get_json()["results"]
        assert len(results) == 1, "identical hits from two servers must collapse to one row"
        assert sorted(s["id"] for s in results[0]["servers"]) == ["plex-1", "plex-2"]
        assert sorted(call_log) == ["plex-1", "plex-2"]

    def test_merges_same_show_despite_different_folder_granularity(self, client):
        """The real 3-vendor case (verified live): Plex returns a show with all
        disk folders in one row, while Jellyfin emits a separate row per folder.
        Keying on identity (not paths) must merge them into ONE row whose paths
        are the UNION, with the episode count back-filled from whichever vendor
        reported it.
        """
        from media_preview_generator.servers.base import MediaSuggestion

        plex_sugg = [
            MediaSuggestion(
                kind="show",
                title="Ben 10: Ultimate Alien",
                year=2010,
                remote_paths=("/disk/TV/Ben 10", "/disk2/TV/Ben 10", "/disk3/TV/Ben 10"),
                child_count=52,
            )
        ]
        # Jellyfin: three separate Series rows, one folder each, no child_count.
        jelly_sugg = [
            MediaSuggestion(kind="show", title="Ben 10: Ultimate Alien", year=2010, remote_paths=("/disk/TV/Ben 10",)),
            MediaSuggestion(kind="show", title="Ben 10: Ultimate Alien", year=2010, remote_paths=("/disk2/TV/Ben 10",)),
            MediaSuggestion(kind="show", title="Ben 10: Ultimate Alien", year=2010, remote_paths=("/disk3/TV/Ben 10",)),
        ]
        entries = [
            (self._cfg("plex-1", "Plex"), plex_sugg),
            (self._cfg("jelly-1", "Jelly"), jelly_sugg),
        ]
        call_log = []
        with self._patch_registry(self._registry(entries, call_log)):
            resp = client.get("/api/media/search?q=ben 10", headers=_api_headers())

        results = resp.get_json()["results"]
        shows = [r for r in results if r["kind"] == "show"]
        assert len(shows) == 1, f"one merged show row expected, got {len(shows)}: {shows}"
        row = shows[0]
        assert row["paths"] == ["/disk/TV/Ben 10", "/disk2/TV/Ben 10", "/disk3/TV/Ben 10"]
        assert sorted(s["id"] for s in row["servers"]) == ["jelly-1", "plex-1"]
        assert row["child_count"] == 52, "episode count must back-fill from Plex when Jellyfin omits it"

    def test_merges_same_show_when_one_vendor_omits_year(self, client):
        """Emby/Jellyfin frequently report ``year=None`` while Plex reports it.
        The merge must NOT key on year, or the same show splits into one row per
        vendor. Compatible-year merge collapses them and back-fills the year.
        """
        from media_preview_generator.servers.base import MediaSuggestion

        entries = [
            (
                self._cfg("plex-1", "Plex"),
                [
                    MediaSuggestion(
                        kind="show", title="Ben 10", year=2010, remote_paths=("/data/TV/Ben 10",), child_count=52
                    )
                ],
            ),
            (
                self._cfg("jelly-1", "Jelly"),
                [MediaSuggestion(kind="show", title="Ben 10", year=None, remote_paths=("/data/TV/Ben 10b",))],
            ),
        ]
        with self._patch_registry(self._registry(entries, [])):
            resp = client.get("/api/media/search?q=ben 10", headers=_api_headers())
        shows = [r for r in resp.get_json()["results"] if r["kind"] == "show"]
        assert len(shows) == 1, f"year=None must not split the row, got {shows}"
        assert shows[0]["year"] == 2010, "known year must back-fill the None side"
        assert sorted(s["id"] for s in shows[0]["servers"]) == ["jelly-1", "plex-1"]

    def test_keeps_distinct_items_with_same_title_different_known_years(self, client):
        """A remake (e.g. 1994 vs 2019) shares a title but is a different movie —
        when BOTH years are known and differ, the rows must stay separate.
        """
        from media_preview_generator.servers.base import MediaSuggestion

        entries = [
            (
                self._cfg("plex-1", "Plex"),
                [
                    MediaSuggestion(
                        kind="movie", title="The Lion King", year=1994, remote_paths=("/data/M/LK1994.mkv",)
                    ),
                    MediaSuggestion(
                        kind="movie", title="The Lion King", year=2019, remote_paths=("/data/M/LK2019.mkv",)
                    ),
                ],
            ),
        ]
        with self._patch_registry(self._registry(entries, [])):
            resp = client.get("/api/media/search?q=lion king", headers=_api_headers())
        movies = [r for r in resp.get_json()["results"] if r["kind"] == "movie"]
        assert {m["year"] for m in movies} == {1994, 2019}, f"distinct-year remakes must not merge, got {movies}"

    def test_each_clip_keeps_its_own_row_when_titles_repeat(self, client):
        """Every phone has an ``IMG_0001``. A clip merges only with the same file on another server."""
        from media_preview_generator.servers.base import MediaSuggestion

        def clip(path: str) -> MediaSuggestion:
            return MediaSuggestion(kind="clip", title="IMG_0001", year=2024, remote_paths=(path,))

        mum, dad = clip("/data/Photos/Mum/IMG_0001.MOV"), clip("/data/Photos/Dad/IMG_0001.MOV")
        film = MediaSuggestion(kind="movie", title="IMG_0001", year=2024, remote_paths=("/data/M/IMG_0001.mkv",))
        episode = MediaSuggestion(kind="episode", title="Img S01E01", remote_paths=("/data/TV/i.mkv",))
        entries = [
            (self._cfg("plex-1", "PlexA"), [episode, mum, dad, film]),
            (self._cfg("plex-2", "PlexB"), [mum]),
        ]
        with self._patch_registry(self._registry(entries, [])):
            resp = client.get("/api/media/search?q=IMG_0001", headers=_api_headers())

        rows = [(r["kind"], r["paths"], [s["id"] for s in r["servers"]]) for r in resp.get_json()["results"]]
        assert rows == [
            ("movie", list(film.remote_paths), ["plex-1"]),
            ("clip", list(mum.remote_paths), ["plex-1", "plex-2"]),
            ("clip", list(dad.remote_paths), ["plex-1"]),
            ("episode", list(episode.remote_paths), ["plex-1"]),
        ]

    def test_unions_all_local_candidates_from_path_mapping(self, client):
        """When a remote prefix maps to several local mounts, every candidate
        must reach the job — not just the first — or some episodes silently
        won't process on multi-mount setups.
        """
        from media_preview_generator.servers.base import MediaSuggestion

        cfg = self._cfg(
            "plex-1",
            "Plex",
            mappings=[
                {"remote_prefix": "/remote", "local_prefix": "/mnt/a"},
                {"remote_prefix": "/remote", "local_prefix": "/mnt/b"},
            ],
        )
        sugg = [MediaSuggestion(kind="show", title="Ben 10", year=2010, remote_paths=("/remote/TV/Ben 10",))]
        with self._patch_registry(self._registry([(cfg, sugg)], [])):
            resp = client.get("/api/media/search?q=ben 10", headers=_api_headers())
        row = resp.get_json()["results"][0]
        assert row["paths"] == ["/mnt/a/TV/Ben 10", "/mnt/b/TV/Ben 10"], (
            f"both mapped mounts must be kept, got {row['paths']}"
        )

    def test_plain_query_suppresses_episodes_whose_show_is_present(self, client):
        """Emby floods a plain show-name query with every episode (verified
        live). When the show itself is a result, those episode rows are noise —
        drop them. But an explicit S##E## query keeps the episode.
        """
        from media_preview_generator.servers.base import MediaSuggestion

        sugg = [
            MediaSuggestion(
                kind="show",
                title="Ben 10: Ultimate Alien",
                year=2010,
                remote_paths=("/data/TV/Ben 10",),
                child_count=52,
            ),
            MediaSuggestion(
                kind="episode", title="Ben 10: Ultimate Alien S01E01", remote_paths=("/data/TV/Ben 10/S01/E01.mkv",)
            ),
            MediaSuggestion(
                kind="episode", title="Ben 10: Ultimate Alien S01E02", remote_paths=("/data/TV/Ben 10/S01/E02.mkv",)
            ),
        ]
        cfg = self._cfg("emby-1", "Emby")

        # Plain query: only the show survives.
        with self._patch_registry(self._registry([(cfg, list(sugg))], [])):
            resp = client.get("/api/media/search?q=ben 10", headers=_api_headers())
        kinds = [r["kind"] for r in resp.get_json()["results"]]
        assert kinds == ["show"], f"episodes of a shown show must be suppressed, got {kinds}"

        # Explicit S##E##: the episode is what the user asked for, keep it.
        with self._patch_registry(self._registry([(cfg, list(sugg))], [])):
            resp = client.get("/api/media/search?q=ben 10 s01e01", headers=_api_headers())
        kinds = [r["kind"] for r in resp.get_json()["results"]]
        assert "episode" in kinds, f"explicit S##E## must keep the episode, got {kinds}"

    def test_server_scope_limits_search_to_one_server(self, client):
        from media_preview_generator.servers.base import MediaSuggestion

        entries = [
            (self._cfg("plex-1", "PlexA"), [MediaSuggestion(kind="movie", title="A", remote_paths=("/data/a.mkv",))]),
            (self._cfg("plex-2", "PlexB"), [MediaSuggestion(kind="movie", title="B", remote_paths=("/data/b.mkv",))]),
        ]
        call_log = []
        with self._patch_registry(self._registry(entries, call_log)):
            resp = client.get("/api/media/search?q=movie&server_id=plex-2", headers=_api_headers())

        results = resp.get_json()["results"]
        assert call_log == ["plex-2"], "scope must restrict the fan-out to the chosen server only"
        assert [s["id"] for row in results for s in row["servers"]] == ["plex-2"]

    def test_disabled_servers_are_skipped(self, client):
        from media_preview_generator.servers.base import MediaSuggestion

        entries = [
            (self._cfg("plex-1", "PlexA"), [MediaSuggestion(kind="movie", title="A", remote_paths=("/data/a.mkv",))]),
            (
                self._cfg("plex-2", "PlexB", enabled=False),
                [MediaSuggestion(kind="movie", title="B", remote_paths=("/data/b.mkv",))],
            ),
        ]
        call_log = []
        with self._patch_registry(self._registry(entries, call_log)):
            resp = client.get("/api/media/search?q=movie", headers=_api_headers())

        assert call_log == ["plex-1"], "disabled server must not be searched"
        results = resp.get_json()["results"]
        assert all(s["id"] != "plex-2" for row in results for s in row["servers"])

    def test_sorted_shows_then_movies_then_episodes(self, client):
        from media_preview_generator.servers.base import MediaSuggestion

        sugg = [
            MediaSuggestion(kind="episode", title="Ep", remote_paths=("/data/ep.mkv",)),
            MediaSuggestion(kind="show", title="Show", remote_paths=("/data/show",)),
            MediaSuggestion(kind="movie", title="Movie", remote_paths=("/data/movie.mkv",)),
        ]
        call_log = []
        with self._patch_registry(self._registry([(self._cfg("plex-1", "Plex"), sugg)], call_log)):
            resp = client.get("/api/media/search?q=anything", headers=_api_headers())

        kinds = [r["kind"] for r in resp.get_json()["results"]]
        assert kinds == ["show", "movie", "episode"]

    def test_one_failing_server_does_not_hide_the_others(self, client):
        from media_preview_generator.servers.base import MediaSuggestion

        sugg = [MediaSuggestion(kind="movie", title="Inception", year=2010, remote_paths=("/data/Inception.mkv",))]
        registry = self._registry([(self._cfg("plex-1", "Down"), []), (self._cfg("plex-2", "Up"), sugg)], [])
        registry.get("plex-1").search_suggestions = MagicMock(side_effect=ConnectionError("refused"))

        with self._patch_registry(registry):
            resp = client.get("/api/media/search?q=inception", headers=_api_headers())

        assert resp.status_code == 200
        assert [r["title"] for r in resp.get_json()["results"]] == ["Inception"]

    def test_the_merged_results_are_capped(self, client):
        """Each server is asked for at most 25, so only several servers together can go over."""
        from media_preview_generator.servers.base import MediaSuggestion

        def movies(prefix):
            return [
                MediaSuggestion(
                    kind="movie", title=f"{prefix} {i}", year=2000, remote_paths=(f"/data/{prefix}{i}.mkv",)
                )
                for i in range(20)
            ]

        entries = [(self._cfg("plex-1", "A"), movies("Alpha")), (self._cfg("plex-2", "B"), movies("Beta"))]
        with self._patch_registry(self._registry(entries, [])):
            resp = client.get("/api/media/search?q=alpha", headers=_api_headers())

        assert len(resp.get_json()["results"]) == 25
