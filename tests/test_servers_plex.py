"""Tests for the :class:`media_preview_generator.servers.plex.PlexServer` wrapper.

The wrapper is a thin façade over the existing ``plex_client`` helpers, so
these tests verify the *interface translation*: that the abstract methods
delegate correctly and convert results to the new dataclass types.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from unittest.mock import MagicMock, call, patch

import pytest
import requests

from media_preview_generator.servers import (
    ConnectionResult,
    Library,
    MediaItem,
    PlexServer,
    ServerConfig,
    ServerType,
    WebhookEvent,
    plex_scheduled_jobs,
)
from tests.conftest import tls_error


@pytest.fixture
def plex_wrapper(mock_config):
    """Construct a :class:`PlexServer` from the standard ``mock_config``."""
    return PlexServer(mock_config, server_id="plex-test", name="Test Plex")


@pytest.fixture
def plex_server_under_test(mock_config):
    """A :class:`PlexServer` whose ``_connect`` is a ``MagicMock``.

    ``retry_plex_call`` is patched to call straight through so tests can
    drive ``conn.query`` directly without exercising the real retry/backoff
    loop (which only matters for ``ParseError``/connection-error handling,
    already covered elsewhere).
    """
    server = PlexServer(mock_config, server_id="plex-test", name="Test Plex")
    server._connect = MagicMock()
    with patch("media_preview_generator.plex_client.retry_plex_call", side_effect=lambda f, *a, **k: f(*a, **k)):
        yield server


class TestConstruction:
    def test_construction_does_not_connect(self, mock_config):
        # Constructing a wrapper should be cheap; no plexapi import call yet.
        with patch("media_preview_generator.plex_client.plex_server") as connect:
            PlexServer(mock_config)
            connect.assert_not_called()

    def test_connect_is_thread_safe_under_concurrent_cold_hits(self, mock_config):
        """N parallel workers cold-hitting ``_connect`` MUST establish
        exactly ONE underlying ``plexapi.PlexServer`` — task #50.

        Pre-fix the lazy ``if self._plex is None: self._plex = …``
        guard had no lock, so 4 workers seeing ``None`` simultaneously
        all opened a fresh connection (each with a TLS handshake) and
        N-1 immediately leaked to GC. Visible on the live container
        as N "Connecting to Plex…" log lines firing within
        milliseconds of each other on multi-file webhook batches.

        Pin: across 16 concurrent ``_connect`` calls, the underlying
        ``plex_client.plex_server`` builder runs exactly once.
        """
        import threading

        wrapper = PlexServer(mock_config)
        sentinel = object()
        call_count = {"n": 0}
        # Block until every thread has reached _connect, so the test
        # actually exercises the race window. Without the barrier the
        # threads serialize naturally and the lock is never contended.
        ready = threading.Event()
        results: list[object] = []
        results_lock = threading.Lock()

        def slow_build(_config):
            # Simulate the real ~300ms TLS+probe cost so all threads
            # are guaranteed to be inside ``_connect`` together.
            ready.wait(timeout=2)
            call_count["n"] += 1
            return sentinel

        with patch("media_preview_generator.plex_client.plex_server", side_effect=slow_build):
            threads = [threading.Thread(target=lambda: results.append(wrapper._connect())) for _ in range(16)]
            for t in threads:
                t.start()
            ready.set()
            for t in threads:
                t.join(timeout=5)

        with results_lock:
            assert call_count["n"] == 1, (
                f"Expected exactly 1 underlying connection across 16 concurrent cold-hits; "
                f"got {call_count['n']}. The lazy-init lock regressed."
            )
            assert all(r is sentinel for r in results), (
                f"All {len(results)} threads MUST receive the same connection instance"
            )


class TestTestConnection:
    def test_success_carries_identity(self, plex_wrapper):
        with patch("media_preview_generator.servers.plex.requests.get") as get:
            response = MagicMock()
            response.json.return_value = {
                "MediaContainer": {
                    "machineIdentifier": "abc123",
                    "friendlyName": "Home Plex",
                    "version": "1.40.0",
                }
            }
            response.raise_for_status.return_value = None
            get.return_value = response

            result = plex_wrapper.test_connection()

        assert isinstance(result, ConnectionResult)
        assert result.ok is True
        assert result.server_id == "abc123"
        assert result.server_name == "Home Plex"
        assert result.version == "1.40.0"

    def test_missing_credentials_short_circuits(self, mock_config):
        mock_config.plex_url = ""
        mock_config.plex_token = ""
        wrapper = PlexServer(mock_config)

        # Patch requests.get to prove the short-circuit avoided a wasted call.
        with patch("media_preview_generator.servers.plex.requests.get") as get:
            result = wrapper.test_connection()

        # Production format: "Plex URL and token are required".
        assert result.ok is False
        get.assert_not_called()
        assert re.search(r"\brequired\b", result.message, re.IGNORECASE), (
            f"missing-creds error must contain 'required' as a word, got {result.message!r}"
        )
        assert re.search(r"\bURL\b", result.message), f"missing-creds error must mention 'URL', got {result.message!r}"
        assert re.search(r"\btoken\b", result.message, re.IGNORECASE), (
            f"missing-creds error must mention 'token', got {result.message!r}"
        )

    def test_timeout_returns_failure(self, plex_wrapper):
        with patch("media_preview_generator.servers.plex.requests.get") as get:
            get.side_effect = requests.exceptions.Timeout()

            result = plex_wrapper.test_connection()

        # Production format: "Connection to <url> timed out after <N>s".
        assert result.ok is False
        assert get.call_count == 1, "timeout path must have hit the network"
        assert re.search(r"\btimed out\b", result.message, re.IGNORECASE), (
            f"timeout message must contain 'timed out' as a phrase, got {result.message!r}"
        )

    def test_unauthorized_returns_specific_message(self, plex_wrapper):
        with patch("media_preview_generator.servers.plex.requests.get") as get:
            err_response = MagicMock(status_code=401)
            err = requests.exceptions.HTTPError(response=err_response)
            response = MagicMock()
            response.raise_for_status.side_effect = err
            get.return_value = response

            result = plex_wrapper.test_connection()

        # Production format: "Plex rejected the authentication token (401)".
        assert result.ok is False
        assert get.call_count == 1, "401 path must have hit the network"
        assert re.search(r"\b401\b", result.message), f"expected '401' as a standalone token in {result.message!r}"
        assert "rejected" in result.message.lower(), f"401 must say the token was rejected, got {result.message!r}"

    def test_ssl_error_returns_specific_message(self, plex_wrapper):
        with patch("media_preview_generator.servers.plex.requests.get") as get:
            get.side_effect = tls_error("certificate verify failed", verify_message="self-signed certificate")

            result = plex_wrapper.test_connection()

        # Production format: "Couldn't verify the SSL certificate: <handshake reason>. ...".
        assert result.ok is False
        assert get.call_count == 1, "SSL error path must have hit the network"
        assert re.search(r"\bSSL\b", result.message), f"SSL error must surface 'SSL' as a word, got {result.message!r}"
        # The underlying exception text MUST be surfaced so the user can
        # see why verification failed (cert/hostname/etc).
        assert "self-signed certificate" in result.message, (
            f"underlying SSL error must be surfaced for diagnosis, got {result.message!r}"
        )


class TestListLibraries:
    def test_returns_library_objects_with_enabled_filter_by_id(self, mock_config):
        mock_config.plex_libraries = []
        mock_config.plex_library_ids = ["1"]
        wrapper = PlexServer(mock_config)

        section_movies = MagicMock()
        section_movies.key = 1
        section_movies.title = "Movies"
        section_movies.locations = ["/media/movies"]
        section_movies.METADATA_TYPE = "movie"

        section_tv = MagicMock()
        section_tv.key = 2
        section_tv.title = "TV Shows"
        section_tv.locations = ["/media/tv"]
        section_tv.METADATA_TYPE = "episode"

        plex = MagicMock()
        plex.library.sections.return_value = [section_movies, section_tv]
        wrapper._plex = plex

        libs = wrapper.list_libraries()

        assert len(libs) == 2
        by_name = {lib.name: lib for lib in libs}
        assert by_name["Movies"].enabled is True
        assert by_name["TV Shows"].enabled is False
        assert by_name["Movies"].remote_paths == ("/media/movies",)
        assert by_name["Movies"].kind == "movie"

    def test_returns_library_objects_with_enabled_filter_by_title(self, mock_config):
        mock_config.plex_libraries = ["movies"]
        mock_config.plex_library_ids = None
        wrapper = PlexServer(mock_config)

        section_movies = MagicMock()
        section_movies.key = 1
        section_movies.title = "Movies"
        section_movies.locations = ["/m"]
        section_movies.METADATA_TYPE = "movie"

        section_tv = MagicMock()
        section_tv.key = 2
        section_tv.title = "TV Shows"
        section_tv.locations = ["/tv"]
        section_tv.METADATA_TYPE = "episode"

        plex = MagicMock()
        plex.library.sections.return_value = [section_movies, section_tv]
        wrapper._plex = plex

        libs = wrapper.list_libraries()
        by_name = {lib.name: lib for lib in libs}
        assert by_name["Movies"].enabled is True
        assert by_name["TV Shows"].enabled is False

    def test_no_filter_means_all_enabled(self, mock_config):
        mock_config.plex_libraries = []
        mock_config.plex_library_ids = None
        wrapper = PlexServer(mock_config)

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

        Regression: previously the synthesised ``plex_library_ids`` list was
        the only signal — empty meant "no filter, enable everything", so
        unticking the user's only library silently re-enabled it. The
        Plex-pinned scan would then walk every library the user thought
        they had disabled.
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

    def test_all_libraries_unticked_means_all_disabled(self, mock_config):
        """If every per-library tick is False, no library is enabled — full stop.

        Sister-regression to the explicit-disabled test: this one ensures the
        all-unticked case doesn't fall through to the legacy "no filter →
        all enabled" branch.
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


class TestListItems:
    def test_yields_movies(self, mock_config, mock_plex_movie):
        wrapper = PlexServer(mock_config)
        section = MagicMock()
        section.key = 1
        section.title = "Movies"
        section.METADATA_TYPE = "movie"
        section.search.return_value = [mock_plex_movie]

        plex = MagicMock()
        plex.library.sections.return_value = [section]
        wrapper._plex = plex

        items = list(wrapper.list_items("1"))
        assert len(items) == 1
        assert isinstance(items[0], MediaItem)
        assert items[0].title == "Test Movie"
        assert items[0].library_id == "1"
        assert items[0].remote_path.endswith(".mkv")
        # Regression: id must be the bare ratingKey, not the full
        # "/library/metadata/<id>" URL — passing the URL doubles the
        # prefix in PlexBundleAdapter and reports skipped_not_indexed.
        assert items[0].id == "54321"

    @pytest.mark.parametrize(
        ("attrs", "expected"),
        [
            (' originalTitle="PREZIDENTKA"', "PREZIDENTKA"),
            (' originalTitle="test movie"', None),
            (' originalTitle=""', None),
            ("", None),
        ],
    )
    def test_a_movies_original_title_is_listed_without_reloading_it(self, mock_config, attrs, expected):
        from xml.etree import ElementTree

        from plexapi.video import Movie

        plex_server = MagicMock()
        movie = Movie(
            plex_server,
            ElementTree.fromstring(
                f'<Video ratingKey="54321" key="/library/metadata/54321" type="movie" title="Test Movie" year="2024" addedAt="1700000000"{attrs}>'
                '<Media><Part file="/data/movies/Test Movie.mkv" hash="abc"/></Media></Video>'
            ),
            initpath="/library/sections/1/all",
        )
        wrapper = PlexServer(mock_config)
        section = MagicMock()
        section.key = 1
        section.title = "Movies"
        section.METADATA_TYPE = "movie"
        section.search.return_value = [movie]
        plex = MagicMock()
        plex.library.sections.return_value = [section]
        wrapper._plex = plex

        (item,) = list(wrapper.list_items("1"))

        assert item.original_title == expected
        plex_server.query.assert_not_called()

    def test_an_episode_row_has_no_original_title(self, mock_config, mock_plex_episode):
        mock_plex_episode.originalTitle = "Pilote"
        wrapper = PlexServer(mock_config)
        section = MagicMock()
        section.key = 2
        section.title = "TV Shows"
        section.METADATA_TYPE = "episode"
        section.search.return_value = [mock_plex_episode]
        plex = MagicMock()
        plex.library.sections.return_value = [section]
        wrapper._plex = plex

        (item,) = list(wrapper.list_items("2"))

        assert item.original_title is None

    def test_yields_episodes_with_formatted_title(self, mock_config, mock_plex_episode):
        wrapper = PlexServer(mock_config)
        section = MagicMock()
        section.key = 2
        section.title = "TV Shows"
        section.METADATA_TYPE = "episode"
        section.search.return_value = [mock_plex_episode]

        plex = MagicMock()
        plex.library.sections.return_value = [section]
        wrapper._plex = plex

        items = list(wrapper.list_items("2"))
        assert len(items) == 1
        assert "Test Show" in items[0].title
        assert "S01E01" in items[0].title.upper()
        assert items[0].id == "12345"

    def test_falls_back_to_key_when_ratingkey_missing(self, mock_config):
        """``_plex_item_id`` strips ``/library/metadata/`` from ``m.key`` when
        ``ratingKey`` is unavailable — defensive against custom plexapi shims."""
        wrapper = PlexServer(mock_config)
        movie = MagicMock(spec=["key", "title", "locations"])
        movie.key = "/library/metadata/777"
        movie.title = "Legacy"
        movie.locations = ["/data/x.mkv"]

        section = MagicMock()
        section.key = 1
        section.METADATA_TYPE = "movie"
        section.search.return_value = [movie]

        plex = MagicMock()
        plex.library.sections.return_value = [section]
        wrapper._plex = plex

        items = list(wrapper.list_items("1"))
        assert items[0].id == "777"

    def test_unknown_library_yields_nothing(self, mock_config):
        wrapper = PlexServer(mock_config)
        plex = MagicMock()
        plex.library.sections.return_value = []
        wrapper._plex = plex

        assert list(wrapper.list_items("missing")) == []

    def test_captures_bundle_metadata_from_plexapi_parts(self, mock_config):
        """Enumeration must capture ``item.media[*].parts[*].(hash, file)``.

        plexapi's ``section.search()`` returns Movie objects with their
        Media + MediaPart already loaded — including the bundle ``hash``
        attribute. Capturing it here lets PlexBundleAdapter skip the
        per-item ``/library/metadata/{id}/tree`` round-trip; without
        capture, a 9981-item full-library scan paid 9981 sequential
        round-trips for hashes that ``section.search()`` already returned.
        """
        wrapper = PlexServer(mock_config)
        # Build a movie with a real .media[*].parts[*] structure (the bare
        # MagicMock fixture skips this — getattr would return a MagicMock
        # the iteration helper wouldn't decode correctly).
        part = MagicMock()
        part.hash = "abcdef0123456789"
        part.file = "/data/movies/Foo (2024)/Foo.mkv"
        media = MagicMock()
        media.parts = [part]
        movie = MagicMock(spec=["key", "ratingKey", "title", "locations", "media"])
        movie.key = "/library/metadata/54321"
        movie.ratingKey = 54321
        movie.title = "Foo (2024)"
        movie.locations = ["/data/movies/Foo (2024)/Foo.mkv"]
        movie.media = [media]

        section = MagicMock()
        section.key = 1
        section.METADATA_TYPE = "movie"
        section.search.return_value = [movie]

        plex = MagicMock()
        plex.library.sections.return_value = [section]
        wrapper._plex = plex

        items = list(wrapper.list_items("1"))
        assert len(items) == 1
        assert items[0].bundle_metadata == (("abcdef0123456789", "/data/movies/Foo (2024)/Foo.mkv"),), (
            "list_items must capture (hash, file) from item.media[*].parts[*] "
            "so PlexBundleAdapter can skip /tree per item — see commit "
            "introducing _extract_plex_bundle_metadata."
        )

    def test_yields_one_item_per_version_for_multi_version_movie(self, mock_config):
        """#268: a movie with multiple versions (multiple files) must yield ONE
        MediaItem per version so each version gets its own BIF — regression from
        the #225 rewrite which collapsed to ``locations[0]`` (first version only)."""
        wrapper = PlexServer(mock_config)

        def _media(hash_, file_):
            part = MagicMock()
            part.hash = hash_
            part.file = file_
            media = MagicMock()
            media.parts = [part]
            return media

        movie = MagicMock(spec=["key", "ratingKey", "title", "locations", "media"])
        movie.key = "/library/metadata/99"
        movie.ratingKey = 99
        movie.title = "Foo (2024)"
        movie.locations = ["/data/Foo (2024)/Foo-1080p.mkv", "/data/Foo (2024)/Foo-2160p.mkv"]
        movie.media = [
            _media("hash1080", "/data/Foo (2024)/Foo-1080p.mkv"),
            _media("hash4k", "/data/Foo (2024)/Foo-2160p.mkv"),
        ]

        section = MagicMock()
        section.key = 1
        section.METADATA_TYPE = "movie"
        section.search.return_value = [movie]
        plex = MagicMock()
        plex.library.sections.return_value = [section]
        wrapper._plex = plex

        items = list(wrapper.list_items("1"))
        assert len(items) == 2, "expected one MediaItem per version"
        assert {it.remote_path for it in items} == {
            "/data/Foo (2024)/Foo-1080p.mkv",
            "/data/Foo (2024)/Foo-2160p.mkv",
        }
        assert all(it.id == "99" for it in items), "all versions share the item id"

    def test_yields_one_item_per_version_for_multi_version_episode(self, mock_config):
        """#268, episode side: multi-version episodes must also fan out per version."""
        wrapper = PlexServer(mock_config)
        ep = MagicMock(
            spec=["key", "ratingKey", "title", "grandparentTitle", "parentIndex", "index", "locations", "media"]
        )
        ep.key = "/library/metadata/7"
        ep.ratingKey = 7
        ep.grandparentTitle = "Test Show"
        ep.parentIndex = 1
        ep.index = 1
        ep.locations = ["/tv/Show/S01E01-1080p.mkv", "/tv/Show/S01E01-2160p.mkv"]
        ep.media = []

        section = MagicMock()
        section.key = 2
        section.METADATA_TYPE = "episode"
        section.search.return_value = [ep]
        plex = MagicMock()
        plex.library.sections.return_value = [section]
        wrapper._plex = plex

        items = list(wrapper.list_items("2"))
        assert len(items) == 2
        assert {it.remote_path for it in items} == {
            "/tv/Show/S01E01-1080p.mkv",
            "/tv/Show/S01E01-2160p.mkv",
        }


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
        with the bare ratingKey — the per-item analog of the #268 scan fix."""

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

    Pins the fast ``file=<basename>`` filter path. The legacy
    ``section.all()`` walk this replaced burned 30-90s on a large
    library because it streamed every item's metadata client-side
    before filtering. A regression to that walk is a perf cliff
    invisible to the test suite without this pin — the function still
    returns the right id, just very slowly.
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
        makes Plex return HTTP 500 silently, killing the resolver
        on every webhook (live regression: every Plex publish was
        SKIPPED_NOT_IN_LIBRARY and the retry queue spun until max
        attempts).
        """
        section = self._section(key="1", metadata_type="movie")
        plex = MagicMock()
        plex.library.sections.return_value = [section]
        plex.fetchItems.return_value = [self._item(rating_key="100", file_path="/media/movies/Foo.mkv")]
        plex_wrapper._plex = plex

        result = plex_wrapper._resolve_one_path("/media/movies/Foo.mkv")

        assert result == "100"
        # Slow path must not fire — section.all() is the regression we're guarding.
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
        """When ``Config.plex_library_ids`` filters libraries
        the user has disabled, the resolver must NOT walk the disabled
        sections.

        Regression scenario: a user disables their 4K library (uses
        their HD library only). A movie with the same basename exists
        in BOTH libraries. Pre-fix the resolver walks both and may
        return the disabled library's ratingKey first → downstream
        ``server_owns_path`` (via ``apply_path_mappings`` against
        enabled libraries only) drops the publisher → silent
        no-publish on the movie the user actually wanted.
        """
        section_enabled = self._section(key="1", title="Movies HD", metadata_type="movie")
        section_disabled = self._section(key="2", title="Movies 4K", metadata_type="movie")
        plex = MagicMock()
        plex.library.sections.return_value = [section_disabled, section_enabled]
        plex.fetchItems.return_value = [self._item(rating_key="100", file_path="/media/movies/Foo.mkv")]
        plex_wrapper._plex = plex
        # User has only enabled the HD library (key=1).
        plex_wrapper._config.plex_library_ids = ["1"]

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
        with patch("media_preview_generator.plex_client.retry_plex_call", side_effect=lambda f, *a, **k: f(*a, **k)):
            assert server.resolve_remote_path_to_item_id(self.EPISODE, library_ids=["2"]) == "42"
        sections = [c.args[0].split("/library/sections/")[1].split("/")[0] for c in plex.fetchItems.call_args_list]
        assert sections == ["2"]

    @pytest.mark.parametrize(("tv_previews", "expected"), [(False, None), (True, "42")])
    def test_preview_caller_keeps_the_preview_library_filter(self, tv_previews, expected):
        server, plex = self._server(tv_previews=tv_previews)
        with patch("media_preview_generator.plex_client.retry_plex_call", side_effect=lambda f, *a, **k: f(*a, **k)):
            assert server.resolve_remote_path_to_item_id(self.EPISODE) == expected
        sections = [c.args[0].split("/library/sections/")[1].split("/")[0] for c in plex.fetchItems.call_args_list]
        assert sections == (["1"] if not tv_previews else ["1", "2"])


class TestGetBundleMetadata:
    """get_bundle_metadata is the canary's path to Plex's bundle hash.

    Critical regression test: the f-string used to build /tree's URL must
    NEVER double-prefix /library/metadata/. The bug we shipped silently
    in production (and only caught after 3 days of users reporting
    "skipped_not_indexed" on every Sonarr/Radarr → Plex webhook):

        item_id="/library/metadata/557676"        # caller passed full path
        f"/library/metadata/{item_id}/tree"        # naive f-string
        → "/library/metadata//library/metadata/557676/tree"
        → 404 silently swallowed, reported as "no MediaPart with bundle hash yet"

    These tests assert the URL passed to plex.query() is exactly correct
    for both the bare-ratingKey input ("557676") AND the URL-form input
    ("/library/metadata/557676") that webhook resolution accidentally fed
    in for months.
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
        """The bug: webhook resolution used to pass /library/metadata/<id>
        as the item_id. Without normalisation the URL became
        /library/metadata//library/metadata/<id>/tree → 404. This test
        proves both input shapes produce the SAME, single-prefix URL."""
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


class TestTriggerRefresh:
    def test_dispatches_to_partial_scan(self, plex_wrapper):
        with patch("media_preview_generator.plex_client.trigger_plex_partial_scan") as scan:
            plex_wrapper.trigger_refresh(item_id=None, remote_path="/m/foo.mkv")

            scan.assert_called_once()
            kwargs = scan.call_args.kwargs
            assert kwargs["unresolved_paths"] == ["/m/foo.mkv"]
            assert kwargs["plex_url"] == plex_wrapper.config.plex_url
            assert kwargs["plex_token"] == plex_wrapper.config.plex_token

    def test_no_path_no_op(self, plex_wrapper):
        with patch("media_preview_generator.plex_client.trigger_plex_partial_scan") as scan:
            plex_wrapper.trigger_refresh(item_id="42", remote_path=None)
            scan.assert_not_called()

    def test_swallows_exceptions(self, plex_wrapper):
        """Trigger MUST attempt the scan call AND swallow exceptions.

        Originally this test only asserted "didn't raise" — a regression
        that early-returned before calling ``trigger_plex_partial_scan``
        would silently no-op and the user's library would never get
        rescanned. Audit fix: also assert the call WAS attempted.
        """
        with patch("media_preview_generator.plex_client.trigger_plex_partial_scan") as scan:
            scan.side_effect = RuntimeError("network is down")
            plex_wrapper.trigger_refresh(item_id=None, remote_path="/m/foo.mkv")
            assert scan.call_count >= 1, (
                "trigger_refresh must attempt trigger_plex_partial_scan even when it "
                "raises — early-return regression would silently no-op the rescan"
            )


class TestParseWebhook:
    def test_library_new_with_rating_key(self, plex_wrapper):
        payload = {
            "event": "library.new",
            "Metadata": {"ratingKey": "12345", "type": "episode"},
            "Server": {"uuid": "abc123", "title": "Home Plex"},
        }
        ev = plex_wrapper.parse_webhook(payload, headers={})
        assert isinstance(ev, WebhookEvent)
        assert ev.event_type == "library.new"
        assert ev.item_id == "12345"
        assert ev.remote_path is None

    def test_irrelevant_event_returns_none(self, plex_wrapper):
        for event_type in ["media.play", "media.stop", "media.pause", "media.resume"]:
            payload = {"event": event_type, "Metadata": {"ratingKey": "1"}}
            assert plex_wrapper.parse_webhook(payload, headers={}) is None

    def test_non_dict_payload_returns_none(self, plex_wrapper):
        assert plex_wrapper.parse_webhook("string-payload", headers={}) is None  # type: ignore[arg-type]

    def test_missing_rating_key_yields_none_item_id(self, plex_wrapper):
        ev = plex_wrapper.parse_webhook({"event": "library.new", "Metadata": {}}, headers={})
        assert ev is not None
        assert ev.item_id is None


class TestPlexSettingsHealth:
    """Plex's settings health check audits server-wide preferences via /:/prefs."""

    def _prefs_response(self, **values):
        """Return a MagicMock shaped like the Plex /:/prefs JSON response."""
        settings = [{"id": k, "value": v} for k, v in values.items()]
        return MagicMock(
            json=MagicMock(return_value={"MediaContainer": {"Setting": settings}}),
            raise_for_status=MagicMock(),
        )

    def test_no_issues_when_all_recommended(self, plex_wrapper):
        with patch("media_preview_generator.servers.plex.requests.get") as get:
            get.return_value = self._prefs_response(
                FSEventLibraryUpdatesEnabled=True,
                FSEventLibraryPartialScanEnabled=True,
                ScheduledLibraryUpdatesEnabled=True,
            )
            assert plex_wrapper.check_settings_health() == []

    def test_reports_each_misset_pref_as_server_wide(self, plex_wrapper):
        with patch("media_preview_generator.servers.plex.requests.get") as get:
            get.return_value = self._prefs_response(
                FSEventLibraryUpdatesEnabled=False,  # recommended (was critical pre-#237)
                FSEventLibraryPartialScanEnabled=False,  # recommended
                ScheduledLibraryUpdatesEnabled=False,  # recommended
            )
            issues = plex_wrapper.check_settings_health()
        assert len(issues) == 3
        # Server-wide prefs use library_id=None so the UI groups them apart.
        assert all(i.library_id is None and i.library_name == "" for i in issues)
        # Issue #237: all three FSEvent prefs are now "recommended". The
        # auto-scan toggle (FSEventLibraryUpdatesEnabled) used to be
        # "critical" but legitimate workflows (autopulse, Tdarr) drive
        # scans externally — gating overall_ok on it was wrong.
        assert all(i.severity == "recommended" for i in issues)
        assert {i.flag for i in issues} == {
            "FSEventLibraryUpdatesEnabled",
            "FSEventLibraryPartialScanEnabled",
            "ScheduledLibraryUpdatesEnabled",
        }

    def test_a_failed_read_raises_instead_of_answering_all_good(self, plex_wrapper):
        with patch(
            "media_preview_generator.servers.plex.requests.get", side_effect=requests.ConnectionError("offline")
        ):
            with pytest.raises(requests.ConnectionError):
                plex_wrapper.check_settings_health()

    def test_text_values_count_as_the_booleans_they_spell(self, plex_wrapper):
        with patch("media_preview_generator.servers.plex.requests.get") as get:
            get.return_value = self._prefs_response(
                FSEventLibraryUpdatesEnabled="1",
                FSEventLibraryPartialScanEnabled="true",
                ScheduledLibraryUpdatesEnabled="0",
            )
            issues = plex_wrapper.check_settings_health()

        assert [i.flag for i in issues] == ["ScheduledLibraryUpdatesEnabled"]


class TestPlexApplyRecommended:
    """One PUT per misset Plex pref; results keyed `:<flag>` (server-wide)."""

    def _prefs_response(self, **values):
        settings = [{"id": k, "value": v} for k, v in values.items()]
        return MagicMock(
            json=MagicMock(return_value={"MediaContainer": {"Setting": settings}}),
            raise_for_status=MagicMock(),
        )

    def test_writes_only_misset_prefs(self, plex_wrapper):
        # Two prefs are wrong; one is already correct. Apply must skip
        # the correct one (no PUT for it, no entry in results).
        with (
            patch("media_preview_generator.servers.plex.requests.get") as get,
            patch("media_preview_generator.servers.plex.requests.put") as put,
        ):
            get.return_value = self._prefs_response(
                FSEventLibraryUpdatesEnabled=False,  # wrong
                FSEventLibraryPartialScanEnabled=True,  # correct
                ScheduledLibraryUpdatesEnabled=False,  # wrong
            )
            put.return_value = MagicMock(raise_for_status=MagicMock())

            results = plex_wrapper.apply_recommended_settings()

        # Exactly the two wrong prefs got results; the correct one didn't.
        assert set(results.keys()) == {
            ":FSEventLibraryUpdatesEnabled",
            ":ScheduledLibraryUpdatesEnabled",
        }
        assert all(v == "ok" for v in results.values())
        # Two PUT calls — one per flipped pref. Each carries the flag
        # name as a query param with value "true".
        assert put.call_count == 2
        flipped = {list(c.kwargs["params"].keys())[0]: list(c.kwargs["params"].values())[0] for c in put.call_args_list}
        assert flipped == {
            "FSEventLibraryUpdatesEnabled": "true",
            "ScheduledLibraryUpdatesEnabled": "true",
        }

    def test_flag_filter_restricts_target(self, plex_wrapper):
        # Caller asks for FSEvent only — even though Scheduled is also
        # wrong, leave it alone (no PUT for it).
        with (
            patch("media_preview_generator.servers.plex.requests.get") as get,
            patch("media_preview_generator.servers.plex.requests.put") as put,
        ):
            get.return_value = self._prefs_response(
                FSEventLibraryUpdatesEnabled=False,
                FSEventLibraryPartialScanEnabled=False,
                ScheduledLibraryUpdatesEnabled=False,
            )
            put.return_value = MagicMock(raise_for_status=MagicMock())

            results = plex_wrapper.apply_recommended_settings(flags=["FSEventLibraryUpdatesEnabled"])

        assert set(results.keys()) == {":FSEventLibraryUpdatesEnabled"}
        assert put.call_count == 1
        assert list(put.call_args.kwargs["params"].keys()) == ["FSEventLibraryUpdatesEnabled"]


class TestPlexApplyFlagValues:
    """apply_flag_values: explicit per-flag value setting for Plex prefs."""

    def test_flips_flag_to_explicit_false(self, plex_wrapper):
        """Disable toggle on the Previews readiness card must flip to False
        literal — not just 'toward recommended'."""
        with patch("media_preview_generator.servers.plex.requests.put") as put:
            put.return_value = MagicMock(raise_for_status=MagicMock())
            targets = [{"flag": "FSEventLibraryUpdatesEnabled", "value": False, "library_ids": None}]
            results = plex_wrapper.apply_flag_values(targets)

        assert results == {":FSEventLibraryUpdatesEnabled": "ok"}
        assert put.call_count == 1
        # PUT carries the explicit "false" — not "true" (recommended).
        assert put.call_args.kwargs["params"] == {"FSEventLibraryUpdatesEnabled": "false"}

    def test_empty_targets_returns_empty(self, plex_wrapper):
        assert plex_wrapper.apply_flag_values([]) == {}


class TestPlexVendorExtractionStatus:
    """``get_vendor_extraction_status``: what the per-library "Plex's own previews" rows on Setup Health are built on."""

    def _make_section(self, *, key, title, bif_on, type="movie"):
        """Build a MagicMock section shaped like plexapi's LibrarySection.

        ``section.settings()`` returns a one-element list whose
        ``enableBIFGeneration`` Setting carries the ``bif_on`` value.
        ``type`` mirrors plexapi's instance attribute — ``movie`` /
        ``show`` / ``artist`` / ``photo``.
        """
        bif_setting = MagicMock()
        bif_setting.id = "enableBIFGeneration"
        bif_setting.value = bif_on
        section = MagicMock()
        section.key = key
        section.title = title
        section.type = type
        section.settings = MagicMock(return_value=[bif_setting])
        return section

    def test_libraries_are_classified_by_their_setting(self, plex_wrapper):
        plex = MagicMock()
        plex.library.sections.return_value = [
            self._make_section(key=1, title="Movies", bif_on=True),
            self._make_section(key=2, title="TV", bif_on=False, type="show"),
        ]
        plex_wrapper._plex = plex

        status = plex_wrapper.get_vendor_extraction_status()

        assert [(lib["name"], lib["state"]) for lib in status["libraries"]] == [
            ("Movies", "extracting"),
            ("TV", "stopped"),
        ]
        assert status["skipped_count"] == 0

    @pytest.mark.parametrize(
        ("settings", "reason"),
        [
            ({"side_effect": RuntimeError("malformed XML")}, "malformed XML"),
            ({"return_value": []}, "Plex didn't list this library's setting"),
        ],
        ids=["read-failed", "setting-absent"],
    )
    def test_a_library_whose_setting_cant_be_read_is_unreadable(self, plex_wrapper, settings, reason):
        broken = MagicMock(key=99, title="Broken", type="movie")
        broken.settings = MagicMock(**settings)
        plex = MagicMock()
        plex.library.sections.return_value = [broken]
        plex_wrapper._plex = plex

        with patch("media_preview_generator.plex_client.retry_plex_call", side_effect=lambda f, *a, **k: f(*a, **k)):
            status = plex_wrapper.get_vendor_extraction_status()

        assert status["libraries"] == [{"key": "99", "name": "Broken", "state": "unreadable", "reason": reason}]
        assert status["skipped_count"] == 1
        assert status["total"] == 1

    def test_a_library_list_that_cant_be_read_raises(self, plex_wrapper):
        plex = MagicMock()
        plex.library.sections.side_effect = RuntimeError("unauthorized")
        plex_wrapper._plex = plex

        with patch("media_preview_generator.plex_client.retry_plex_call", side_effect=lambda f, *a, **k: f(*a, **k)):
            with pytest.raises(RuntimeError, match="unauthorized"):
                plex_wrapper.get_vendor_extraction_status()

    def test_skips_non_video_library_types(self, plex_wrapper):
        """Issue #237: music (``artist``) and photo (``photo``) sections
        must NOT appear in the vendor-extraction audit. They have no
        ``enableBIFGeneration`` toggle in Plex's UI — emitting a row that
        tells the user to disable it produced a confusing "Change in
        Plex UI" instruction for a toggle that doesn't exist.

        Filter mirrors ``api_libraries.py:108`` (same field, same set).
        ``settings()`` is asserted NOT to be called on the non-video
        sections — proves the filter runs before the (potentially slow)
        per-library HTTP probe.
        """
        movies = self._make_section(key=1, title="Movies", bif_on=True, type="movie")
        shows = self._make_section(key=2, title="TV", bif_on=False, type="show")
        music = self._make_section(key=3, title="Music", bif_on=True, type="artist")
        photos = self._make_section(key=4, title="Photos", bif_on=True, type="photo")
        plex = MagicMock()
        plex.library.sections.return_value = [movies, shows, music, photos]
        plex_wrapper._plex = plex

        status = plex_wrapper.get_vendor_extraction_status()

        names = {lib["name"] for lib in status["libraries"]}
        assert names == {"Movies", "TV"}, status
        # extracting_count + stopped_count must reflect ONLY the video
        # libraries — the filter sits before the state classification, so
        # music/photos don't inflate any of the aggregate counters.
        assert status["extracting_count"] == 1
        assert status["stopped_count"] == 1
        assert status["skipped_count"] == 0
        assert status["total"] == 2
        # Non-video sections must be skipped BEFORE the settings probe —
        # we shouldn't even hit Plex for them.
        music.settings.assert_not_called()
        photos.settings.assert_not_called()

    def test_set_vendor_extraction_skips_non_video_library_types(self, plex_wrapper):
        """Defense-in-depth: ``set_vendor_extraction`` must NOT write
        ``enableBIFGeneration`` on music/photo sections even when called
        with ``library_ids=None`` (server-wide apply). The UI never
        targets non-video libraries because ``get_vendor_extraction_status``
        filters them out, but external API callers (Tdarr / curl /
        bookmarklet) can still hit the write endpoint with no
        library_ids — defend here too. Same defensive pattern applied
        to Emby/Jellyfin write-sites for issue #237.
        """
        movies = self._make_section(key=1, title="Movies", bif_on=True, type="movie")
        music = self._make_section(key=3, title="Music", bif_on=True, type="artist")
        photos = self._make_section(key=4, title="Photos", bif_on=True, type="photo")
        plex = MagicMock()
        plex.library.sections.return_value = [movies, music, photos]
        plex_wrapper._plex = plex

        # library_ids=None → "every library on this server"
        plex_wrapper.set_vendor_extraction(scan_extraction=False, library_ids=None)

        plex.query.assert_called_once_with("/library/sections/1/prefs?enableBIFGeneration=0", method=plex._session.put)


class TestPlexPreviewsReadiness:
    """Plex's new unified previews_readiness envelope."""

    def _prefs_response(self, **values):
        settings = [{"id": k, "value": v} for k, v in values.items()]
        return MagicMock(
            status_code=200,
            json=MagicMock(return_value={"MediaContainer": {"Setting": settings}}),
            raise_for_status=MagicMock(),
        )

    _NO_EXTRACTION = {"extracting_count": 0, "stopped_count": 0, "skipped_count": 0, "total": 0}
    _FSEVENTS_ON = {
        "FSEventLibraryUpdatesEnabled": True,
        "FSEventLibraryPartialScanEnabled": True,
        "ScheduledLibraryUpdatesEnabled": True,
    }

    def _readiness(self, plex_wrapper, *, prefs=None, extraction=None, connection=None):
        """Run ``previews_readiness`` with the connection, the server prefs and the vendor-extraction probe stubbed.

        ``extraction`` is the probe's answer; an exception is raised instead.
        """
        with (
            patch.object(PlexServer, "test_connection") as tc,
            patch("media_preview_generator.servers.plex.requests.get") as prefs_get,
            patch.object(PlexServer, "get_vendor_extraction_status") as vs,
        ):
            tc.return_value = connection or ConnectionResult(ok=True, message="Connected")
            prefs_get.return_value = self._prefs_response(**(prefs or {}))
            if isinstance(extraction, Exception):
                vs.side_effect = extraction
            else:
                vs.return_value = self._NO_EXTRACTION if extraction is None else extraction
            return plex_wrapper.previews_readiness()

    def test_unreadable_settings_give_one_row_and_no_verdicts(self, plex_wrapper, tmp_path):
        plex_wrapper._config.plex_config_folder = str(tmp_path)
        failure = requests.ConnectionError("no route to http://bob:hunter2@plex")

        with (
            patch.object(PlexServer, "test_connection", return_value=ConnectionResult(ok=True, message="Connected")),
            patch("media_preview_generator.servers.plex.requests.get", side_effect=failure),
            patch.object(PlexServer, "get_vendor_extraction_status", return_value=self._NO_EXTRACTION),
        ):
            payload = plex_wrapper.previews_readiness()

        section = next(s for s in payload["sections"] if s["id"] == "library_settings")
        assert section["ok"] is False
        assert section["severity"] == "recommended"
        [row] = section["checks"]
        assert row["id"] == "library_settings_read"
        assert row["reason"].startswith("Couldn't read this server's settings: no route to")
        assert "hunter2" not in row["reason"]
        assert row["actions"] == {}

    def test_library_name_is_html_escaped_in_confirm_bodies(self, plex_wrapper, tmp_path):
        """The frontend renders confirm.body with innerHTML, so a hostile library name must not pass through raw."""
        plex_wrapper._config.plex_config_folder = str(tmp_path)
        evil = "<img src=x onerror=alert(1)>"

        payload = self._readiness(
            plex_wrapper,
            prefs={"FSEventLibraryUpdatesEnabled": True},
            extraction={
                "extracting_count": 1,
                "stopped_count": 0,
                "skipped_count": 0,
                "total": 1,
                "libraries": [{"key": "1", "name": evil, "state": "extracting"}],
            },
        )

        vendor = next(s for s in payload["sections"] if s["id"] == "vendor_extraction")
        check = vendor["checks"][0]
        for action in ("disable", "enable"):
            body = check["actions"][action]["confirm"]["body"]
            assert "<img" not in body
            assert "&lt;img src=x onerror=alert(1)&gt;" in body

    def test_unified_envelope_shape(self, plex_wrapper, tmp_path):
        """Payload must carry vendor/overall_ok/sections[]; sections
        include connection, version, library_settings (FSEvent prefs),
        plex_config_folder, vendor_extraction, path_mappings."""
        # Point config folder at a writable tmp_path so the folder probe
        # returns ok.
        plex_wrapper._config.plex_config_folder = str(tmp_path)

        payload = self._readiness(
            plex_wrapper,
            prefs=self._FSEVENTS_ON,
            extraction={"extracting_count": 0, "stopped_count": 2, "skipped_count": 0, "total": 2},
            connection=ConnectionResult(
                ok=True, server_id="m", server_name="Plex", version="1.40.0.0", message="Connected"
            ),
        )

        assert payload["vendor"] == "plex"
        section_ids = [s["id"] for s in payload["sections"]]
        # Plex-specific sections must appear.
        for required in (
            "connection",
            "version",
            "library_settings",
            "plex_config_folder",
            "vendor_extraction",
            "path_mappings",
        ):
            assert required in section_ids, f"missing {required}"
        # Plex-only sections that shouldn't appear (no plugin, no geometry).
        assert "plugin" not in section_ids
        assert "server_options" not in section_ids
        # Healthy wiring → overall_ok.
        assert payload["overall_ok"] is True

    def test_loudness_health_gets_plexs_prefs(self, plex_wrapper):
        with (
            patch.object(PlexServer, "test_connection") as tc,
            patch("media_preview_generator.servers.plex.requests.get") as prefs_get,
            patch.object(PlexServer, "get_vendor_extraction_status", return_value={}),
            patch("media_preview_generator.servers.loudness_readiness.loudness_readiness_section") as loudness,
        ):
            tc.return_value = ConnectionResult(ok=True, server_id="m", server_name="Plex", version="1.43.4.0")
            prefs_get.return_value = self._prefs_response(LoudnessAnalysisBehavior="scheduled")
            plex_wrapper.previews_readiness()
        assert loudness.call_args.args[2]["LoudnessAnalysisBehavior"] == "scheduled"

    def test_plex_config_folder_probe_never_writes(self, plex_wrapper, tmp_path):
        """CRITICAL: the plex_config_folder readiness probe MUST be
        read-only. Writing into the user's Plex bundles folder is a
        catastrophic side-effect we don't want. Regressions here
        would quietly start creating temp files under the user's
        Media/localhost/ tree."""
        plex_wrapper._config.plex_config_folder = str(tmp_path)

        # Patch every filesystem WRITE primitive to error — if the
        # probe tries to use any of them, the test fails.
        with (
            patch("builtins.open", side_effect=AssertionError("probe must not open files")),
            patch("os.makedirs", side_effect=AssertionError("probe must not create dirs")),
            patch("tempfile.TemporaryFile", side_effect=AssertionError("probe must not use tempfile")),
            patch("tempfile.NamedTemporaryFile", side_effect=AssertionError("probe must not use NamedTemporaryFile")),
            patch("tempfile.mkstemp", side_effect=AssertionError("probe must not use mkstemp")),
            patch("os.chmod", side_effect=AssertionError("probe must not chmod")),
            patch.object(PlexServer, "test_connection") as tc,
            patch("media_preview_generator.servers.plex.requests.get") as prefs_get,
            patch.object(PlexServer, "get_vendor_extraction_status") as vs,
        ):
            tc.return_value = ConnectionResult(ok=True, message="Connected")
            prefs_get.return_value = self._prefs_response()
            vs.return_value = {"extracting_count": 0, "stopped_count": 0, "skipped_count": 0, "total": 0}

            payload = plex_wrapper.previews_readiness()

        # Probe should have succeeded using os.access only.
        folder_section = next(s for s in payload["sections"] if s["id"] == "plex_config_folder")
        assert folder_section["ok"] is True

    def test_plex_config_folder_reports_missing(self, plex_wrapper):
        """Folder that doesn't exist → ok=False + a clear reason."""
        plex_wrapper._config.plex_config_folder = "/nonexistent/path/that/is/not/there"

        payload = self._readiness(plex_wrapper)

        folder_section = next(s for s in payload["sections"] if s["id"] == "plex_config_folder")
        assert folder_section["ok"] is False
        row = folder_section["checks"][0]
        assert "does not exist" in (row["reason"] or "")
        assert payload["overall_ok"] is False

    def test_misset_prefs_emit_actionable_rows(self, plex_wrapper, tmp_path):
        """Matrix coverage: walk the ok=False branch. When an FSEvent
        pref is mis-set, the row's `actions.enable.args` must carry
        `{flag, value: True}` — no library_ids (server-wide).

        Regression would be: row emits no actions at all, or emits a
        library_ids key (Plex prefs are server-wide, not per-library)."""
        plex_wrapper._config.plex_config_folder = str(tmp_path)

        # FSEventLibraryUpdatesEnabled mis-set: should surface as a row with an enable action.
        payload = self._readiness(plex_wrapper, prefs={**self._FSEVENTS_ON, "FSEventLibraryUpdatesEnabled": False})

        library_section = next(s for s in payload["sections"] if s["id"] == "library_settings")
        assert library_section["ok"] is False
        # Issue #237: FSEvent prefs are all "recommended" now — the
        # section's severity is "recommended" when any of them fails,
        # never "critical". No FSEvent pref gates overall_ok.
        assert library_section["severity"] == "recommended"

        bad_row = next(c for c in library_section["checks"] if c["meta"].get("flag") == "FSEventLibraryUpdatesEnabled")
        assert bad_row["ok"] is False
        assert bad_row["severity"] == "recommended"
        enable = bad_row["actions"]["enable"]
        assert enable["action"] == "apply_flag"
        # Plex prefs are server-wide — no library_ids in args.
        assert enable["args"] == {"flag": "FSEventLibraryUpdatesEnabled", "value": True}
        # Recommended-only failure → overall_ok stays True (only critical
        # checks gate the overall verdict). True blockers (connection,
        # config folder unwritable) still fail overall_ok independently.
        assert payload["overall_ok"] is True

    def test_vendor_extraction_emits_per_library_rows_when_some_extracting(self, plex_wrapper, tmp_path):
        """The vendor_extraction section now emits one actionable row per
        library instead of one aggregate info row.

        Pre-fix: a single info-severity "stopped on N/M" row hid which
        libraries still had Plex's BIF generation on. Users couldn't tell
        if the offender was Movies or 4K Movies, and the disable button
        was server-wide (all-or-nothing).

        Post-fix: each library gets its own row with current=True/False,
        severity=recommended, and a per-library disable action carrying
        ``library_ids: [section_key]``.
        """
        plex_wrapper._config.plex_config_folder = str(tmp_path)

        payload = self._readiness(
            plex_wrapper,
            prefs=self._FSEVENTS_ON,
            extraction={
                "extracting_count": 1,
                "stopped_count": 1,
                "skipped_count": 1,
                "total": 3,
                "libraries": [
                    {"key": "1", "name": "Movies", "state": "extracting"},
                    {"key": "2", "name": "TV", "state": "stopped"},
                    {"key": "3", "name": "4K Movies", "state": "unreadable", "reason": "timed out"},
                ],
            },
        )

        vendor = next(s for s in payload["sections"] if s["id"] == "vendor_extraction")
        # Section flips ok=False because at least one library is still
        # extracting; severity stays "recommended" (not critical) so the
        # overall_ok gate isn't tripped — Plex's own pass overwrites our
        # output but doesn't break playback.
        assert vendor["ok"] is False
        assert vendor["severity"] == "recommended"

        assert len(vendor["checks"]) == 3, [c["id"] for c in vendor["checks"]]

        movies = next(c for c in vendor["checks"] if c["label"].startswith("Movies"))
        assert movies["ok"] is False
        assert movies["severity"] == "recommended"
        # Boolean current/recommended so the new UI can render "On" vs
        # "Off" with a side-by-side mismatch tint instead of opaque
        # strings like "stopped on 1/2".
        assert movies["current"] is True
        assert movies["recommended"] is False
        # Per-library scope on both actions — server-wide here would
        # silently mass-toggle siblings, which is exactly the bug the
        # promotion is meant to fix.
        assert movies["actions"]["disable"]["args"] == {"scan_extraction": False, "library_ids": ["1"]}
        assert movies["actions"]["enable"]["args"] == {"scan_extraction": True, "library_ids": ["1"]}

        tv = next(c for c in vendor["checks"] if c["label"].startswith("TV"))
        assert tv["ok"] is True
        assert tv["current"] is False
        assert tv["recommended"] is False
        assert tv["actions"]["disable"]["args"] == {"scan_extraction": False, "library_ids": ["2"]}

        unread = next(c for c in vendor["checks"] if c["id"] == "vendor_extraction_unreadable:3")
        assert unread["label"].startswith("4K Movies")
        assert (unread["ok"], unread["severity"], unread["current"]) == (False, "recommended", "unknown")
        assert unread["reason"] == "Couldn't read this library's setting: timed out. Click Check again."
        assert unread["actions"] == {}
        assert not any("custom agent" in c["explanation"] for c in vendor["checks"])
        # Recommended-only failures must not trip the critical gate.
        assert payload["overall_ok"] is True

    def test_vendor_extraction_probe_failure_is_not_green(self, plex_wrapper, tmp_path):
        """A library list that can't be read is a failing row the page shows (it hides plain 'info' rows)."""
        plex_wrapper._config.plex_config_folder = str(tmp_path)
        plex = MagicMock()
        plex.library.sections.side_effect = RuntimeError("boom")
        plex_wrapper._plex = plex

        with (
            patch.object(PlexServer, "test_connection", return_value=ConnectionResult(ok=True, message="Connected")),
            patch("media_preview_generator.servers.plex.requests.get") as get,
            patch("media_preview_generator.plex_client.retry_plex_call", side_effect=lambda f, *a, **k: f(*a, **k)),
        ):
            get.return_value = self._prefs_response(**self._FSEVENTS_ON)
            payload = plex_wrapper.previews_readiness()

        vendor = next(s for s in payload["sections"] if s["id"] == "vendor_extraction")
        assert vendor["ok"] is False
        assert vendor["severity"] == "recommended"
        row = vendor["checks"][0]
        assert row["ok"] is False
        assert row["severity"] == "recommended"
        assert "boom" in (row["reason"] or "")
        assert row["current"] == "unknown (probe failed)"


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
        conn = plex_server_under_test._connect.return_value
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
        assert [c.args[0] for c in conn.query.call_args_list][:2] == [
            "/library/metadata/123?includeGuids=1",
            "/library/metadata/99?includeGuids=1",
        ]

    def test_movie(self, plex_server_under_test):
        movie = self._xml(
            '<MediaContainer><Video type="movie" title="Toy Story" originalTitle="Toy Story Original" year="1995">'
            '<Guid id="tmdb://862"/>'
            '<Guid id="imdb://tt0114709"/></Video></MediaContainer>'
        )
        plex_server_under_test._connect.return_value.query.return_value = movie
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
        plex_server_under_test._connect.return_value.query.side_effect = RuntimeError("down")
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
        conn = plex_server_under_test._connect.return_value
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
        conn = plex_server_under_test._connect.return_value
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
        conn = plex_server_under_test._connect.return_value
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
        conn = plex_server_under_test._connect.return_value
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
        plex_server_under_test._connect.return_value.query.return_value = movie
        ids = plex_server_under_test.get_external_ids("1")
        assert ids["tvdb"] is None
        assert ids["tmdb"] == "862"

    def test_empty_item_id_returns_none_without_query(self, plex_server_under_test):
        assert plex_server_under_test.get_external_ids("") is None
        assert plex_server_under_test.get_external_ids(None) is None
        plex_server_under_test._connect.return_value.query.assert_not_called()

    def test_missing_parent_and_index_become_none(self, plex_server_under_test):
        episode = self._xml('<MediaContainer><Video type="episode" grandparentRatingKey="99"></Video></MediaContainer>')
        show = self._xml('<MediaContainer><Directory type="show"><Guid id="tvdb://1"/></Directory></MediaContainer>')
        conn = plex_server_under_test._connect.return_value
        conn.query.side_effect = [episode, show]
        ids = plex_server_under_test.get_external_ids("1")
        assert ids["season"] is None
        assert ids["episode"] is None


class TestPlexMarkerHelpers:
    @staticmethod
    def _root(subscription):
        import xml.etree.ElementTree as ET

        return ET.fromstring(f'<MediaContainer myPlexSubscription="{subscription}" friendlyName="lab"/>')

    def test_plex_pass_is_read_fresh_from_the_server_root(self, plex_server_under_test):
        # plexapi's myPlexSubscription attribute is frozen at connect time; a claim or lapse must show up.
        conn = plex_server_under_test._connect.return_value
        conn.myPlexSubscription = True
        conn.query.side_effect = [self._root("1"), self._root("0")]
        assert plex_server_under_test.get_server_status()["plex_pass"] is True
        assert plex_server_under_test.get_server_status()["plex_pass"] is False
        assert [c.args[0] for c in conn.query.call_args_list] == ["/", "/"]

    def test_server_status_reads_pass_and_version_from_one_root_query(self, plex_server_under_test):
        import xml.etree.ElementTree as ET

        conn = plex_server_under_test._connect.return_value
        conn.query.return_value = ET.fromstring(
            '<MediaContainer myPlexSubscription="1" version="1.43.4.10903-e5521bd8c" friendlyName="lab"/>'
        )
        assert plex_server_under_test.get_server_status() == {"plex_pass": True, "version": "1.43.4.10903-e5521bd8c"}
        assert [c.args[0] for c in conn.query.call_args_list] == ["/"]

    @pytest.mark.parametrize("failure", ["connect", "query", "empty"])
    def test_server_status_unreachable(self, plex_server_under_test, failure):
        if failure == "connect":
            plex_server_under_test._connect.side_effect = RuntimeError("down")
        elif failure == "query":
            plex_server_under_test._connect.return_value.query.side_effect = RuntimeError("down")
        else:
            plex_server_under_test._connect.return_value.query.return_value = None
        assert plex_server_under_test.get_server_status() is None

    def test_get_markers_parses_served_markers(self, plex_server_under_test):
        import xml.etree.ElementTree as ET

        xml = ET.fromstring(
            '<MediaContainer><Video ratingKey="7"><Marker type="intro" startTimeOffset="990" '
            'endTimeOffset="29306"/><Marker type="credits" startTimeOffset="1156521" endTimeOffset="1186521"/>'
            '<Marker type="credits" startTimeOffset="1294044" endTimeOffset="1322272" final="1"/>'
            '<Marker type="bookmark" startTimeOffset="5" endTimeOffset="6"/></Video></MediaContainer>'
        )
        plex_server_under_test._connect.return_value.query.return_value = xml
        assert plex_server_under_test.get_markers("7") == [
            {"type": "intro", "start_ms": 990, "end_ms": 29306, "final": False},
            {"type": "credits", "start_ms": 1156521, "end_ms": 1186521, "final": False},
            {"type": "credits", "start_ms": 1294044, "end_ms": 1322272, "final": True},
        ]
        assert (
            plex_server_under_test._connect.return_value.query.call_args.args[0]
            == "/library/metadata/7?includeMarkers=1"
        )

    def test_get_markers_accepts_a_metadata_key(self, plex_server_under_test):
        import xml.etree.ElementTree as ET

        conn = plex_server_under_test._connect.return_value
        conn.query.return_value = ET.fromstring('<MediaContainer><Video ratingKey="7"/></MediaContainer>')
        assert plex_server_under_test.get_markers("/library/metadata/7") == []
        assert conn.query.call_args.args[0] == "/library/metadata/7?includeMarkers=1"

    def test_get_markers_returns_none_when_plex_fails_or_has_no_item(self, plex_server_under_test):
        import xml.etree.ElementTree as ET

        conn = plex_server_under_test._connect.return_value
        conn.query.side_effect = RuntimeError("down")
        assert plex_server_under_test.get_markers("7") is None
        conn.query.side_effect = None
        conn.query.return_value = ET.fromstring("<MediaContainer/>")
        assert plex_server_under_test.get_markers("7") is None

    @staticmethod
    def _library_reads(conn, markers_xml: str, prefs_by_library: dict[str, object]) -> None:
        """Serve one item's markers and each library's ``/prefs`` (an exception is raised) from ``conn.query``."""
        import xml.etree.ElementTree as ET

        def query(path, **_kwargs):
            if path.startswith("/library/metadata/"):
                return ET.fromstring(markers_xml)
            library_id = path.removeprefix("/library/sections/").removesuffix("/prefs")
            prefs = prefs_by_library[library_id]
            if isinstance(prefs, Exception):
                raise prefs
            settings = "".join(f'<Setting id="{pref}" value="{value}"/>' for pref, value in prefs.items())
            return ET.fromstring(f"<MediaContainer>{settings}</MediaContainer>")

        conn.query.side_effect = query

    ITEM_IN_TV = (
        '<MediaContainer librarySectionID="2"><Video ratingKey="7" librarySectionID="2">'
        '<Marker type="intro" startTimeOffset="990" endTimeOffset="29306"/></Video></MediaContainer>'
    )

    @pytest.mark.parametrize(
        "prefs",
        [
            {"enableIntroMarkerGeneration": "0", "enableCreditsMarkerGeneration": "1"},
            {"enableIntroMarkerGeneration": "1", "enableCreditsMarkerGeneration": "0"},
            {"enableIntroMarkerGeneration": "false", "enableCreditsMarkerGeneration": "false"},
        ],
        ids=["intro-off", "credits-off", "both-off"],
    )
    def test_get_markers_is_unknown_while_the_items_library_hides_a_type(self, plex_server_under_test, prefs):
        # Plex leaves out every marker of a type, ours included, while the library's own setting for it is off.
        conn = plex_server_under_test._connect.return_value
        self._library_reads(conn, self.ITEM_IN_TV, {"2": prefs})

        assert plex_server_under_test.get_markers("7", unknown_if_hidden=True) is None
        assert [c.args[0] for c in conn.query.call_args_list] == [
            "/library/metadata/7?includeMarkers=1",
            "/library/sections/2/prefs",
        ]

    @pytest.mark.parametrize(
        "prefs",
        [
            {"enableIntroMarkerGeneration": "1", "enableCreditsMarkerGeneration": "1"},
            {"enableCreditsMarkerGeneration": "true"},
            {},
        ],
        ids=["both-on", "movie-library-without-intro", "older-plex-without-either"],
    )
    def test_get_markers_answers_while_the_library_shows_every_type(self, plex_server_under_test, prefs):
        conn = plex_server_under_test._connect.return_value
        self._library_reads(conn, self.ITEM_IN_TV, {"2": prefs})

        assert plex_server_under_test.get_markers("7", unknown_if_hidden=True) == [
            {"type": "intro", "start_ms": 990, "end_ms": 29306, "final": False}
        ]

    def test_get_markers_as_served_never_reads_the_library(self, plex_server_under_test):
        # What clients see: a hidden type is simply not there.
        conn = plex_server_under_test._connect.return_value
        self._library_reads(conn, self.ITEM_IN_TV, {"2": {"enableIntroMarkerGeneration": "0"}})

        assert plex_server_under_test.get_markers("7") == [
            {"type": "intro", "start_ms": 990, "end_ms": 29306, "final": False}
        ]
        assert [c.args[0] for c in conn.query.call_args_list] == ["/library/metadata/7?includeMarkers=1"]

    @pytest.mark.parametrize(
        ("markers_xml", "prefs"),
        [
            (ITEM_IN_TV, RuntimeError("500")),
            ('<MediaContainer><Video ratingKey="7"/></MediaContainer>', {}),
        ],
        ids=["library-prefs-unreadable", "no-library-on-the-item"],
    )
    def test_get_markers_is_unknown_when_the_library_cant_be_read(self, plex_server_under_test, markers_xml, prefs):
        conn = plex_server_under_test._connect.return_value
        self._library_reads(conn, markers_xml, {"2": prefs})

        assert plex_server_under_test.get_markers("7", unknown_if_hidden=True) is None

    def test_each_librarys_settings_are_read_once_per_client(self, plex_server_under_test):
        # One client serves one job's run: every item of a library shares one read of its settings.
        conn = plex_server_under_test._connect.return_value
        in_movies = self.ITEM_IN_TV.replace('librarySectionID="2"', 'librarySectionID="1"')
        on = {"enableIntroMarkerGeneration": "1", "enableCreditsMarkerGeneration": "1"}
        self._library_reads(conn, self.ITEM_IN_TV, {"1": on, "2": on})
        plex_server_under_test.get_markers("7", unknown_if_hidden=True)
        plex_server_under_test.get_markers("8", unknown_if_hidden=True)
        self._library_reads(conn, in_movies, {"1": on, "2": on})
        plex_server_under_test.get_markers("9", unknown_if_hidden=True)

        library_reads = [c.args[0] for c in conn.query.call_args_list if c.args[0].startswith("/library/sections/")]
        assert library_reads == ["/library/sections/2/prefs", "/library/sections/1/prefs"]

    def test_a_failed_settings_read_is_asked_again_by_the_next_item(self, plex_server_under_test):
        # Only an answer is kept: one failed read mustn't leave the library unknown for the rest of the job.
        conn = plex_server_under_test._connect.return_value
        self._library_reads(conn, self.ITEM_IN_TV, {"2": RuntimeError("500")})
        assert plex_server_under_test.get_markers("7", unknown_if_hidden=True) is None

        self._library_reads(conn, self.ITEM_IN_TV, {"2": {"enableIntroMarkerGeneration": "1"}})
        assert plex_server_under_test.get_markers("8", unknown_if_hidden=True) == [
            {"type": "intro", "start_ms": 990, "end_ms": 29306, "final": False}
        ]
        plex_server_under_test.get_markers("9", unknown_if_hidden=True)

        library_reads = [c.args[0] for c in conn.query.call_args_list if c.args[0].startswith("/library/sections/")]
        assert library_reads == ["/library/sections/2/prefs", "/library/sections/2/prefs"]

    def test_concurrent_items_of_one_library_share_one_settings_read(self, plex_server_under_test):
        import threading
        import xml.etree.ElementTree as ET

        conn = plex_server_under_test._connect.return_value
        workers = 6
        started = threading.Barrier(workers)
        library_reads: list[str] = []

        def query(path, **_kwargs):
            if path.startswith("/library/metadata/"):
                started.wait(timeout=5)  # every worker is past its markers read before any library is read
                return ET.fromstring(self.ITEM_IN_TV)
            library_reads.append(path)
            return ET.fromstring(
                '<MediaContainer><Setting id="enableIntroMarkerGeneration" value="0"/></MediaContainer>'
            )

        conn.query.side_effect = query
        answers: list = []
        threads = [
            threading.Thread(
                target=lambda: answers.append(plex_server_under_test.get_markers("7", unknown_if_hidden=True))
            )
            for _ in range(workers)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        assert answers == [None] * workers
        assert library_reads == ["/library/sections/2/prefs"]

    def test_get_part_durations_lists_every_part_of_every_version(self, plex_server_under_test):
        import xml.etree.ElementTree as ET

        xml = ET.fromstring(
            '<MediaContainer><Video ratingKey="777" duration="1444574">'
            '<Media id="1" duration="1444574"><Part id="11" duration="1444574" file="/tv/bd.mkv"/></Media>'
            '<Media id="2" duration="1384574"><Part id="21" duration="1384574" file="/tv/web.mkv"/></Media>'
            '<Media id="3"><Part id="31" file="/tv/unknown.mkv"/></Media>'
            "</Video></MediaContainer>"
        )
        conn = plex_server_under_test._connect.return_value
        conn.query.return_value = xml
        assert plex_server_under_test.get_part_durations("/library/metadata/777") == [1_444_574, 1_384_574, None]
        assert conn.query.call_args.args[0] == "/library/metadata/777"

    def test_get_markers_hands_back_the_part_durations_from_the_same_request(self, plex_server_under_test):
        import xml.etree.ElementTree as ET

        xml = ET.fromstring(
            '<MediaContainer><Video ratingKey="777" duration="1444574">'
            '<Marker type="intro" startTimeOffset="1000" endTimeOffset="9000"/>'
            '<Media id="1" duration="1444574"><Part id="11" duration="1444574" file="/tv/bd.mkv"/></Media>'
            '<Media id="2"><Part id="21" file="/tv/unknown.mkv"/></Media>'
            "</Video></MediaContainer>"
        )
        conn = plex_server_under_test._connect.return_value
        conn.query.return_value = xml
        durations: dict = {}
        markers = plex_server_under_test.get_markers("777", part_durations=durations)
        assert markers == [{"type": "intro", "start_ms": 1000, "end_ms": 9000, "final": False}]
        assert durations == {"777": [1_444_574, None]}
        assert conn.query.call_count == 1
        assert conn.query.call_args.args[0] == "/library/metadata/777?includeMarkers=1"

    @pytest.mark.parametrize(
        ("media", "count"),
        [
            # A stacked version (two parts) is one version.
            ('<Media id="1"><Part id="11" file="/tv/cd1.mkv"/><Part id="12" file="/tv/cd2.mkv"/></Media>', 1),
            # Plex's "Optimize" copy of a version isn't another version.
            (
                '<Media id="1"><Part id="11" file="/tv/bd.mkv"/></Media>'
                '<Media id="2" proxyType="42"><Part id="21" file="/tv/Plex Versions/Optimized for TV/bd.mp4"/></Media>',
                1,
            ),
            (
                '<Media id="1"><Part id="11" file="/tv/bd.mkv"/></Media>'
                '<Media id="2"><Part id="21" file="/tv/web.mkv"/></Media>',
                2,
            ),
        ],
        ids=["stacked", "optimized-copy", "two-versions"],
    )
    def test_get_version_count_counts_versions_not_parts_or_optimized_copies(
        self, plex_server_under_test, media, count
    ):
        import xml.etree.ElementTree as ET

        conn = plex_server_under_test._connect.return_value
        conn.query.return_value = ET.fromstring(
            f'<MediaContainer><Video ratingKey="777">{media}</Video></MediaContainer>'
        )
        assert plex_server_under_test.get_version_count("/library/metadata/777") == count
        assert conn.query.call_args.args[0] == "/library/metadata/777"

    def test_get_version_count_returns_none_when_plex_fails_or_has_no_item(self, plex_server_under_test):
        import xml.etree.ElementTree as ET

        conn = plex_server_under_test._connect.return_value
        conn.query.side_effect = RuntimeError("down")
        assert plex_server_under_test.get_version_count("7") is None
        conn.query.side_effect = None
        conn.query.return_value = ET.fromstring("<MediaContainer/>")
        assert plex_server_under_test.get_version_count("7") is None

    def test_get_part_durations_returns_none_when_plex_fails_or_has_no_item(self, plex_server_under_test):
        import xml.etree.ElementTree as ET

        conn = plex_server_under_test._connect.return_value
        conn.query.side_effect = RuntimeError("down")
        assert plex_server_under_test.get_part_durations("7") is None
        conn.query.side_effect = None
        conn.query.return_value = ET.fromstring("<MediaContainer/>")
        assert plex_server_under_test.get_part_durations("7") is None

    @staticmethod
    def _prefs(**values):
        return [{"id": key, "value": value} for key, value in values.items()]

    def test_marker_detection_prefs_are_read_fresh(self, plex_server_under_test):
        reads = [
            self._prefs(GenerateIntroMarkerBehavior="asap", GenerateCreditsMarkerBehavior="never"),
            self._prefs(GenerateIntroMarkerBehavior="never", GenerateCreditsMarkerBehavior="scheduled"),
        ]
        with patch.object(plex_server_under_test, "_fetch_prefs", side_effect=reads):
            assert plex_server_under_test.get_marker_detection_prefs() == {"intro": "asap", "credits": "never"}
            assert plex_server_under_test.get_marker_detection_prefs() == {"intro": "never", "credits": "scheduled"}

    def test_marker_detection_prefs_hidden_pref_is_none(self, plex_server_under_test):
        # Plex hides these prefs on servers without Plex Pass, so a missing one reads as None.
        read = self._prefs(GenerateIntroMarkerBehavior="asap")
        with patch.object(plex_server_under_test, "_fetch_prefs", return_value=read):
            assert plex_server_under_test.get_marker_detection_prefs() == {"intro": "asap", "credits": None}

    def test_marker_detection_prefs_unreachable(self, plex_server_under_test):
        with patch.object(plex_server_under_test, "_fetch_prefs", side_effect=requests.ConnectionError("down")):
            assert plex_server_under_test.get_marker_detection_prefs() == {"intro": None, "credits": None}

    @staticmethod
    def _section(key: str, section_type: str, settings: dict | Exception | None = None):
        section = MagicMock(key=key, type=section_type, title=f"Library {key}")
        if isinstance(settings, Exception):
            section.settings.side_effect = settings
        else:
            section.settings.return_value = [
                MagicMock(id=pref_id, value=value) for pref_id, value in (settings or {}).items()
            ]
        return section

    def test_library_detection_reads_each_wanted_video_library(self, plex_server_under_test):
        conn = plex_server_under_test._connect.return_value
        conn.library.sections.return_value = [
            self._section("1", "movie", {"enableCreditsMarkerGeneration": True, "enableBIFGeneration": True}),
            self._section("2", "show", {"enableIntroMarkerGeneration": True, "enableCreditsMarkerGeneration": False}),
            self._section("3", "show", {"enableIntroMarkerGeneration": True}),
            self._section("4", "artist", {"enableCreditsMarkerGeneration": True}),
        ]

        answer = plex_server_under_test.get_library_marker_detection(["1", "2", "4"])

        # Library 3 wasn't asked for, library 4 is music: neither is read.
        assert answer == {
            "1": {"type": "movie", "intro": None, "credits": True},
            "2": {"type": "show", "intro": True, "credits": False},
        }
        sections = conn.library.sections.return_value
        assert sections[2].settings.call_count == 0 and sections[3].settings.call_count == 0

    def test_library_detection_unreadable_library_is_none_not_off(self, plex_server_under_test):
        conn = plex_server_under_test._connect.return_value
        conn.library.sections.return_value = [self._section("2", "show", RuntimeError("500"))]

        assert plex_server_under_test.get_library_marker_detection(["2"]) == {
            "2": {"type": "show", "intro": None, "credits": None}
        }

    def test_library_detection_without_a_section_list_is_none(self, plex_server_under_test):
        plex_server_under_test._connect.return_value.library.sections.side_effect = RuntimeError("down")
        assert plex_server_under_test.get_library_marker_detection(["2"]) is None

    def test_library_detection_asks_nothing_for_no_libraries(self, plex_server_under_test):
        assert plex_server_under_test.get_library_marker_detection([]) == {}
        plex_server_under_test._connect.assert_not_called()

    @pytest.mark.parametrize(
        ("prefs", "expected_query"),
        [
            (["enableIntroMarkerGeneration"], "enableIntroMarkerGeneration=1"),
            (["enableCreditsMarkerGeneration"], "enableCreditsMarkerGeneration=1"),
            (
                ["enableIntroMarkerGeneration", "enableCreditsMarkerGeneration"],
                "enableIntroMarkerGeneration=1&enableCreditsMarkerGeneration=1",
            ),
        ],
    )
    def test_turn_on_writes_only_that_librarys_prefs(self, plex_server_under_test, prefs, expected_query):
        conn = plex_server_under_test._connect.return_value
        conn.library.sections.return_value = [self._section("1", "movie"), self._section("2", "show")]

        assert plex_server_under_test.turn_on_library_marker_detection("2", prefs) is None

        conn.query.assert_called_once_with(f"/library/sections/2/prefs?{expected_query}", method=conn._session.put)

    @pytest.mark.parametrize(
        ("library_id", "prefs", "error"),
        [
            ("9", ["enableCreditsMarkerGeneration"], "library 9 not found on this Plex"),
            ("1", ["enableIntroMarkerGeneration"], "library 1 has no intro detection: only TV libraries do"),
            ("5", ["enableCreditsMarkerGeneration"], "library 5 is not a movie or TV library"),
        ],
    )
    def test_turn_on_refuses_a_library_that_cant_have_it(self, plex_server_under_test, library_id, prefs, error):
        conn = plex_server_under_test._connect.return_value
        conn.library.sections.return_value = [self._section("1", "movie"), self._section("5", "photo")]

        assert plex_server_under_test.turn_on_library_marker_detection(library_id, prefs) == error
        conn.query.assert_not_called()

    @pytest.mark.parametrize("prefs", [[], ["GenerateIntroMarkerBehavior"], ["enableBIFGeneration"]])
    def test_turn_on_never_writes_another_pref(self, plex_server_under_test, prefs):
        with pytest.raises(ValueError):
            plex_server_under_test.turn_on_library_marker_detection("2", prefs)
        plex_server_under_test._connect.return_value.query.assert_not_called()

    def test_turn_on_reports_plexs_refusal(self, plex_server_under_test):
        conn = plex_server_under_test._connect.return_value
        conn.library.sections.return_value = [self._section("2", "show")]
        conn.query.side_effect = RuntimeError("(400) bad_request")

        assert (
            plex_server_under_test.turn_on_library_marker_detection("2", ["enableCreditsMarkerGeneration"])
            == "(400) bad_request"
        )

    def test_library_loudness_off_writes_each_librarys_switch_and_forgets_cached_settings(self, plex_server_under_test):
        from media_preview_generator.servers import plex_scheduled_jobs

        conn = plex_server_under_test._connect.return_value
        conn.library.sections.return_value = [self._section("1", "movie"), self._section("2", "show")]
        with patch.object(plex_scheduled_jobs, "invalidate") as invalidate:
            assert plex_server_under_test.set_library_loudness_analysis_off(["1", "2"]) is None
        assert [c.args for c in conn.query.call_args_list] == [
            ("/library/sections/1/prefs?enableLoudnessAnalysis=0",),
            ("/library/sections/2/prefs?enableLoudnessAnalysis=0",),
        ]
        assert all(c.kwargs == {"method": conn._session.put} for c in conn.query.call_args_list)
        invalidate.assert_called_once_with(plex_server_under_test.id)

    def test_library_loudness_off_refuses_a_music_library_and_names_it(self, plex_server_under_test):
        conn = plex_server_under_test._connect.return_value
        conn.library.sections.return_value = [self._section("5", "artist")]
        assert (
            plex_server_under_test.set_library_loudness_analysis_off(["5"]) == "Library 5 is not a movie or TV library"
        )
        conn.query.assert_not_called()

    def test_library_loudness_off_names_the_library_plex_refused_and_masks_tokens(self, plex_server_under_test):
        conn = plex_server_under_test._connect.return_value
        conn.library.sections.return_value = [self._section("1", "movie")]
        conn.query.side_effect = RuntimeError("(401) /prefs?X-Plex-Token=secret-token")
        error = plex_server_under_test.set_library_loudness_analysis_off(["1"])
        assert error == "Library 1: (401) /prefs?X-Plex-Token=****"

    def test_nothing_can_turn_a_librarys_markers_off_any_more(self, plex_server_under_test):
        # Off hides every skip marker in the library, ours included (proven on production 2026-09-24).
        assert not hasattr(plex_server_under_test, "turn_off_library_marker_detection")

    @pytest.mark.parametrize(
        ("types", "expected_query"),
        [
            (["intro", "credits"], "GenerateIntroMarkerBehavior=never&GenerateCreditsMarkerBehavior=never"),
            (["credits", "intro"], "GenerateIntroMarkerBehavior=never&GenerateCreditsMarkerBehavior=never"),
            (["intro"], "GenerateIntroMarkerBehavior=never"),
            (["credits"], "GenerateCreditsMarkerBehavior=never"),
        ],
        ids=["both", "both-any-order", "intro", "credits"],
    )
    def test_server_wide_never_puts_exactly_the_types_asked_for(self, plex_server_under_test, types, expected_query):
        conn = plex_server_under_test._connect.return_value

        assert plex_server_under_test.set_marker_detection_never(types) is None

        conn.query.assert_called_once_with(f"/:/prefs?{expected_query}", method=conn._session.put)

    @pytest.mark.parametrize("types", [[], ["recap"], ["intro", "enableIntroMarkerGeneration"]])
    def test_server_wide_never_writes_nothing_else(self, plex_server_under_test, types):
        with pytest.raises(ValueError):
            plex_server_under_test.set_marker_detection_never(types)
        plex_server_under_test._connect.return_value.query.assert_not_called()

    def test_loudness_never_puts_only_the_loudness_pref(self, plex_server_under_test):
        conn = plex_server_under_test._connect.return_value
        assert plex_server_under_test.set_loudness_analysis_never() is None
        conn.query.assert_called_once_with("/:/prefs?LoudnessAnalysisBehavior=never", method=conn._session.put)
        conn.query.side_effect = RuntimeError("(401) unauthorized")
        assert plex_server_under_test.set_loudness_analysis_never() == "(401) unauthorized"

    def test_voice_never_puts_only_the_voice_pref(self, plex_server_under_test):
        conn = plex_server_under_test._connect.return_value
        assert plex_server_under_test.set_voice_activity_never() is None
        conn.query.assert_called_once_with("/:/prefs?GenerateVADBehavior=never", method=conn._session.put)
        conn.query.side_effect = RuntimeError("(401) unauthorized")
        assert plex_server_under_test.set_voice_activity_never() == "(401) unauthorized"

    def test_library_voice_off_writes_each_librarys_switch_and_forgets_cached_settings(self, plex_server_under_test):
        from media_preview_generator.servers import plex_scheduled_jobs

        conn = plex_server_under_test._connect.return_value
        conn.library.sections.return_value = [self._section("1", "movie"), self._section("2", "show")]
        with patch.object(plex_scheduled_jobs, "invalidate") as invalidate:
            assert plex_server_under_test.set_library_voice_activity_off(["1", "2"]) is None
        assert [c.args for c in conn.query.call_args_list] == [
            ("/library/sections/1/prefs?enableVoiceActivityGeneration=0",),
            ("/library/sections/2/prefs?enableVoiceActivityGeneration=0",),
        ]
        assert all(c.kwargs == {"method": conn._session.put} for c in conn.query.call_args_list)
        invalidate.assert_called_once_with(plex_server_under_test.id)

    def test_library_voice_off_refuses_a_music_library(self, plex_server_under_test):
        conn = plex_server_under_test._connect.return_value
        conn.library.sections.return_value = [self._section("5", "artist")]
        assert plex_server_under_test.set_library_voice_activity_off(["5"]) == "Library 5 is not a movie or TV library"
        conn.query.assert_not_called()

    def test_library_voice_off_names_the_library_plex_refused_and_masks_tokens(self, plex_server_under_test):
        conn = plex_server_under_test._connect.return_value
        conn.library.sections.return_value = [self._section("1", "movie")]
        conn.query.side_effect = RuntimeError("(401) /prefs?X-Plex-Token=secret-token")
        error = plex_server_under_test.set_library_voice_activity_off(["1"])
        assert error == "Library 1: (401) /prefs?X-Plex-Token=****"

    def test_server_wide_never_reports_plexs_refusal(self, plex_server_under_test):
        plex_server_under_test._connect.return_value.query.side_effect = RuntimeError("(401) unauthorized")
        assert plex_server_under_test.set_marker_detection_never(["intro"]) == "(401) unauthorized"


class _MarkerReadinessHarness:
    """Drives ``previews_readiness`` with every non-marker probe stubbed out, for the classes below."""

    CONFIRMED = {"db_write_confirmed_at": "2026-01-01T00:00:00Z", "on_plex_redetect": "restore"}

    def _server(self, markers: dict | None, config_folder: str = "/plex", libraries: list | None = None):
        from media_preview_generator.servers.base import ServerConfig

        cfg = ServerConfig(
            id="plex-1",
            type=ServerType.PLEX,
            name="Plex",
            enabled=True,
            url="http://plex:32400",
            auth={"token": "t"},
            libraries=libraries or [],
            output={"plex_config_folder": config_folder},
            markers=markers if markers is not None else {},
        )
        return PlexServer(cfg)

    def _readiness(
        self,
        server,
        capability: dict | None,
        calls: list | None = None,
        *,
        library_detection: object = None,
        library_calls: list | None = None,
    ):
        """Run ``previews_readiness`` with every non-marker probe stubbed out.

        ``library_detection`` is what ``get_library_marker_detection`` answers (an exception is raised); the
        library ids it was asked for land in ``library_calls``.
        """

        def read_library_detection(library_ids):
            if library_calls is not None:
                library_calls.append(list(library_ids))
            if isinstance(library_detection, Exception):
                raise library_detection
            return library_detection

        def status_payload(live, config):
            if calls is not None:
                calls.append((live, config.id))
            return {
                "server_id": config.id,
                "server_type": "plex",
                "enabled": True,
                "settings": {},
                "capability": capability,
                "can_show": ["intro", "credits"],
                "libraries": [],
            }

        prefs = MagicMock(
            status_code=200,
            json=MagicMock(return_value={"MediaContainer": {"Setting": []}}),
            raise_for_status=MagicMock(),
        )
        with (
            patch.object(PlexServer, "test_connection") as tc,
            patch("media_preview_generator.servers.plex.requests.get", return_value=prefs),
            patch.object(PlexServer, "get_vendor_extraction_status") as vs,
            patch.object(PlexServer, "get_library_marker_detection", side_effect=read_library_detection),
            patch("media_preview_generator.markers.inspect.server_status_payload", status_payload),
        ):
            tc.return_value = ConnectionResult(ok=True, message="Connected", version="1.43.0")
            vs.return_value = {"extracting_count": 0, "stopped_count": 0, "skipped_count": 0, "total": 0}
            return server.previews_readiness()

    @staticmethod
    def _capability(state: str, **details) -> dict:
        return {"state": state, "message": "", "details": details, "warning": ""}

    @staticmethod
    def _failing_critical(payload: dict) -> list[str]:
        """Ids of every failing critical check — what ``overall_ok`` is derived from."""
        return [
            check["id"]
            for section in payload["sections"]
            for check in section["checks"]
            if check["ok"] is False and check["severity"] == "critical"
        ]

    @staticmethod
    def _marker_checks(payload: dict) -> dict[str, dict]:
        """Every emitted Intro & Credits row, by id."""
        return {
            check["id"]: check
            for section in payload["sections"]
            if section["id"] == "markers"
            for check in section["checks"]
        }

    def _server_on(self, config_folder: str = "/plex"):
        """A Plex with Intro & Credits switched on and the database write confirmed.

        Pass ``str(tmp_path)`` whenever the test reads ``overall_ok`` or ``_failing_critical``: an unwritable
        config folder fails its own critical row and would stand in for the one under test.
        """
        return self._server({"enabled": True, "library_ids": None, "plex": self.CONFIRMED}, config_folder)

    @staticmethod
    def _libraries() -> list:
        from media_preview_generator.servers.base import Library

        return [
            Library(id="1", name="Movies", remote_paths=(), kind="movie"),
            Library(id="2", name="TV Shows", remote_paths=(), kind="episode"),
            Library(id="3", name="Kids TV", remote_paths=(), kind="episode"),
        ]

    def _server_with_libraries(self, *, redetect: str = "restore", library_ids: list[str] | None = None):
        """Intro & Credits on, with a movie and two TV libraries; ``library_ids`` narrows the selection."""
        plex = {**self.CONFIRMED, "on_plex_redetect": redetect}
        markers = {"enabled": True, "library_ids": library_ids, "plex": plex}
        return self._server(markers, libraries=self._libraries())


class TestPlexMarkersReadiness(_MarkerReadinessHarness):
    """The Intro & Credits rows Plex's Setup Health card emits.

    Every row is read from the capability report the Intro & Credits tab already asks for, so these tests
    drive ``markers.inspect.server_status_payload`` — the one source of truth — and assert the rows it
    produces, not a second probe.
    """

    def test_feature_off_emits_only_the_one_row_and_probes_nothing(self):
        """A server that isn't sent markers gets one row, in All good, and no capability probe.

        The probe matters: reading the capability of every Plex server would lock its database for a user
        who never asked for markers.
        """
        calls: list = []
        server = self._server({"enabled": False, "library_ids": None, "plex": self.CONFIRMED})

        payload = self._readiness(server, self._capability("ready"), calls)

        section = next(s for s in payload["sections"] if s["id"] == "markers")
        assert section["title"] == "Intro & Credits"
        assert [c["id"] for c in section["checks"]] == ["markers_off"]
        row = section["checks"][0]
        assert row["label"] == "Intro & Credits is off for this server"
        # ``recommended`` + ``ok`` puts it in "All good"; ``info`` would be dropped by _partitionChecks.
        assert row["severity"] == "recommended"
        assert row["ok"] is True
        assert row["current"] is None and row["recommended"] is None
        assert row["reason"] == "Nothing here is checked until you switch it on."
        assert row["actions"] == {}
        assert calls == [], "the capability of a server with the feature off must never be probed"

    def test_a_server_with_no_markers_block_gets_the_off_row(self):
        """A server added before Intro & Credits existed reads as off, not as unknown."""
        payload = self._readiness(self._server(None), self._capability("ready"))
        assert list(self._marker_checks(payload)) == ["markers_off"]

    def test_legacy_config_server_emits_no_markers_section(self, plex_wrapper, tmp_path):
        """A PlexServer built from the legacy single-server Config has no per-server markers block."""
        plex_wrapper._config.plex_config_folder = str(tmp_path)
        payload = self._readiness(plex_wrapper, self._capability("ready"))
        assert [s["id"] for s in payload["sections"] if s["id"] == "markers"] == []

    def test_everything_healthy_shows_four_passing_rows(self, tmp_path):
        """Feature on, capability READY: all four facts are known and good."""
        calls: list = []
        server = self._server({"enabled": True, "library_ids": None, "plex": self.CONFIRMED}, str(tmp_path))
        capability = self._capability(
            "ready",
            plex_pass=True,
            lock_holder=True,
            fs_type="ext4",
            detection={"intro": "never", "credits": "never"},
        )

        payload = self._readiness(server, capability, calls)

        # The status is asked for THIS live client and THIS server's config — passing None would take
        # ``_preview_capability``'s "couldn't set up a connection" branch and every row below would vanish.
        assert calls == [(server, "plex-1")]
        checks = self._marker_checks(payload)
        assert set(checks) == {
            "markers_plex_pass",
            "markers_plex_tag_row",
            "markers_plex_db_local",
            "markers_plex_detection",
        }
        assert all(c["ok"] is True for c in checks.values())
        assert checks["markers_plex_pass"]["current"] == "active"
        assert checks["markers_plex_tag_row"]["current"] == "present"
        assert checks["markers_plex_db_local"]["current"] == "this machine"
        assert checks["markers_plex_detection"]["current"] == "Off"
        # A passing row never keeps the failure wording.
        assert checks["markers_plex_pass"]["label"] == "Plex Pass is active"
        assert checks["markers_plex_detection"]["label"] == "Plex's own detection is off"
        assert all(c["reason"] is None for c in checks.values())
        assert payload["overall_ok"] is True

    def test_no_plex_pass_is_critical_with_the_approved_copy(self, tmp_path):
        server = self._server({"enabled": True, "library_ids": None, "plex": self.CONFIRMED}, str(tmp_path))
        capability = self._capability("needs_pass", plex_pass=False, lock_holder=True, fs_type="ext4")

        payload = self._readiness(server, capability)

        checks = self._marker_checks(payload)
        row = checks["markers_plex_pass"]
        assert row["label"] == "Skip buttons need Plex Pass"
        assert row["severity"] == "critical"
        assert row["ok"] is False
        assert (row["current"], row["recommended"]) == ("not active", "active")
        assert row["reason"] == "Nothing is written until the server has Plex Pass."
        assert row["tooltip"] == ("Plex only shows Skip Intro and Skip Credits to viewers on a server with Plex Pass.")
        # Nothing this app can toggle → no actions, so the card shows the shipped "Change in Plex UI" badge.
        assert row["actions"] == {}
        # The check stopped at Plex Pass, so the tag row and Plex's detection are simply unknown.
        assert "markers_plex_tag_row" not in checks
        assert "markers_plex_detection" not in checks
        # The database it got past IS known.
        assert checks["markers_plex_db_local"]["ok"] is True
        # ...and the Plex Pass row is what fails the card, not another probe in the wiring.
        assert self._failing_critical(payload) == ["markers_plex_pass"]
        assert payload["overall_ok"] is False

    def test_database_on_another_machine_is_critical_and_the_rest_unknown(self, tmp_path):
        server = self._server({"enabled": True, "library_ids": None, "plex": self.CONFIRMED}, str(tmp_path))
        capability = self._capability("needs_local_db", fs_type="nfs4", db_path="/plex/db")

        payload = self._readiness(server, capability)

        checks = self._marker_checks(payload)
        assert list(checks) == ["markers_plex_db_local"]
        row = checks["markers_plex_db_local"]
        assert row["label"] == "Plex's library database isn't on this machine"
        assert row["severity"] == "critical"
        assert row["ok"] is False
        assert (row["current"], row["recommended"]) == ("another machine", "this machine")
        assert row["reason"] == (
            "Add a Plex database node on the Plex machine, or run this app on the same machine as Plex."
        )
        # No agent configured for this server, so this app itself must move — not the agent's badge.
        assert "fix_where" not in row
        assert self._failing_critical(payload) == ["markers_plex_db_local"]
        assert payload["overall_ok"] is False

    def test_plex_running_on_another_copy_of_the_database_is_the_same_row(self):
        """``lock_holder`` False + needs_local_db — a local file, but not the one Plex has open."""
        server = self._server({"enabled": True, "library_ids": None, "plex": self.CONFIRMED})
        capability = self._capability(
            "needs_local_db", fs_type="ext4", lock_holder=False, db_path="/plex/db", plex_pass=True
        )

        payload = self._readiness(server, capability)

        checks = self._marker_checks(payload)
        assert checks["markers_plex_db_local"]["ok"] is False
        assert checks["markers_plex_db_local"]["current"] == "another machine"
        # Plex answered, so Plex Pass is known even though the write is refused.
        assert checks["markers_plex_pass"]["ok"] is True

    def test_missing_marker_list_is_critical_and_detection_is_a_recommendation(self):
        server = self._server_with_libraries(library_ids=["2"])
        capability = self._capability(
            "needs_plex_detection_once",
            plex_pass=True,
            lock_holder=True,
            fs_type="ext4",
            detection={"intro": "scheduled", "credits": "never"},
        )

        payload = self._readiness(
            server, capability, library_detection={"2": {"type": "show", "intro": True, "credits": True}}
        )

        checks = self._marker_checks(payload)
        tag = checks["markers_plex_tag_row"]
        assert tag["label"] == "Plex hasn't made its marker list yet"
        assert tag["severity"] == "critical"
        assert tag["ok"] is False
        assert (tag["current"], tag["recommended"]) == ("missing", "present")
        assert tag["reason"] == (
            "Turn on Plex's own intro detection for one library and play a file, then check again."
        )
        assert tag["tooltip"] == (
            "Plex builds this list the first time it finds a marker itself. This app never creates it."
        )
        detection = checks["markers_plex_detection"]
        assert detection["label"] == "Plex's own detection can replace your markers"
        assert detection["severity"] == "recommended"
        assert detection["ok"] is False
        assert (detection["current"], detection["recommended"]) == ("On", "Never")
        # Credits is ``never`` server-wide, so only the intro is Plex's to detect in TV Shows.
        assert detection["actions"]["disable"]["args"] == {"types": ["intro"]}

    @pytest.mark.parametrize(
        ("detection", "expected"),
        [
            ({"intro": "never", "credits": "never"}, True),
            ({"intro": "scheduled", "credits": "never"}, False),
            ({"intro": "never", "credits": "asap"}, False),
            ({"intro": None, "credits": "never"}, True),
        ],
    )
    def test_detection_row_matches_the_edit_tabs_rule(self, detection, expected):
        """Server-wide, the same rule as ``markers_server_tab.js plexDetectionOn``: anything but ``never`` is on."""
        server = self._server_with_libraries(library_ids=["2"])
        capability = self._capability("ready", plex_pass=True, lock_holder=True, fs_type="ext4", detection=detection)

        checks = self._marker_checks(
            self._readiness(
                server, capability, library_detection={"2": {"type": "show", "intro": True, "credits": True}}
            )
        )

        assert checks["markers_plex_detection"]["ok"] is expected

    @pytest.mark.parametrize("detection", [{"intro": None, "credits": None}, None, "nonsense"])
    def test_unreadable_detection_prefs_emit_no_row(self, detection):
        """Plex hides these prefs on a server without Plex Pass — an unknown fact says nothing."""
        server = self._server({"enabled": True, "library_ids": None, "plex": self.CONFIRMED})
        capability = self._capability("ready", plex_pass=True, lock_holder=True, fs_type="ext4", detection=detection)

        assert "markers_plex_detection" not in self._marker_checks(self._readiness(server, capability))

    def test_a_capability_that_knows_nothing_emits_no_section(self):
        """No facts → no rows, rather than a guessed row: the card must not cry wolf."""
        server = self._server({"enabled": True, "library_ids": None, "plex": self.CONFIRMED})

        payload = self._readiness(server, self._capability("unknown"))

        assert [s["id"] for s in payload["sections"] if s["id"] == "markers"] == []

    @pytest.mark.parametrize(
        ("state", "message", "details"),
        [
            ("misconfigured", "Plex database not found at /plex/x.db", {}),
            ("misconfigured", "Can't write /plex/x.db", {"db_path": "/plex/x.db", "unwritable": ["/plex/x.db"]}),
            ("unsupported_schema", "Plex's database has a layout this app doesn't know", {}),
            (
                "unreachable",
                "Plex doesn't have its database open through this folder right now",
                {"lock_holder": False},
            ),
            ("misconfigured", "", {}),
        ],
        ids=["no-database", "read-only", "unknown-layout", "not-held-open", "no-message"],
    )
    def test_a_refused_database_fails_the_section_with_the_checks_own_reason(self, tmp_path, state, message, details):
        """Every Intro & Credits file is skipped with this message, so Setup Health can't be all green."""
        capability = {**self._capability(state, plex_pass=True, **details), "message": message}

        payload = self._readiness(self._server_on(str(tmp_path)), capability)

        checks = self._marker_checks(payload)
        assert list(checks) == ["markers_plex_pass", "markers_plex_db"]
        row = checks["markers_plex_db"]
        assert (row["ok"], row["severity"]) == (False, "critical")
        assert row["reason"] == (
            message or "Markers aren't written until this is fixed. The Intro & Credits tab says why."
        )
        assert self._failing_critical(payload) == ["markers_plex_db"]
        assert row["fix_where"] == "app"

    def test_a_refused_database_behind_a_node_is_fixed_on_the_node(self, tmp_path):
        agent = {"state": "connected", "url": "http://plex-host:9494", "version": "1.2.0"}
        capability = {
            **self._capability("misconfigured", agent=agent, plex_pass=True),
            "message": "Plex database not found at /plex/x.db",
        }

        checks = self._marker_checks(self._readiness(self._server_on(str(tmp_path)), capability))

        assert checks["markers_plex_agent"]["ok"] is True
        assert (checks["markers_plex_db"]["ok"], checks["markers_plex_db"]["fix_where"]) == (False, "agent")

    def test_a_refusal_another_row_explains_gets_no_second_row(self, tmp_path):
        capability = self._capability("needs_local_db", fs_type="nfs4", db_path="/plex/x.db", plex_pass=True)

        checks = self._marker_checks(self._readiness(self._server_on(str(tmp_path)), capability))

        assert "markers_plex_db" not in checks and checks["markers_plex_db_local"]["ok"] is False

    def test_a_busy_database_is_not_a_refusal(self, tmp_path):
        capability = self._capability("unreachable", plex_pass=True, db_busy=True)

        assert "markers_plex_db" not in self._marker_checks(self._readiness(self._server_on(str(tmp_path)), capability))

    def test_unreadable_settings_emit_no_section_rather_than_the_off_row(self, tmp_path):
        """Settings that can't be read are unknown, not "off" — the card says nothing either way."""
        server = self._server({"enabled": True, "library_ids": None, "plex": self.CONFIRMED}, str(tmp_path))

        def boom(raw, server_type):
            raise RuntimeError("settings.json is unreadable")

        with patch("media_preview_generator.markers.settings.load_server", boom):
            payload = self._readiness(server, self._capability("ready", plex_pass=True, lock_holder=True))

        assert [s["id"] for s in payload["sections"] if s["id"] == "markers"] == []

    def test_a_failing_status_read_emits_no_section(self, tmp_path):
        """The Setup Health card survives an Intro & Credits status that raised."""
        server = self._server({"enabled": True, "library_ids": None, "plex": self.CONFIRMED}, str(tmp_path))

        def boom(live, config):
            raise RuntimeError("markers.db is unreadable")

        prefs = MagicMock(
            status_code=200,
            json=MagicMock(return_value={"MediaContainer": {"Setting": []}}),
            raise_for_status=MagicMock(),
        )
        with (
            patch.object(PlexServer, "test_connection") as tc,
            patch("media_preview_generator.servers.plex.requests.get", return_value=prefs),
            patch.object(PlexServer, "get_vendor_extraction_status") as vs,
            patch("media_preview_generator.markers.inspect.server_status_payload", boom),
        ):
            tc.return_value = ConnectionResult(ok=True, message="Connected")
            vs.return_value = {"extracting_count": 0, "stopped_count": 0, "skipped_count": 0, "total": 0}
            payload = server.previews_readiness()

        assert [s["id"] for s in payload["sections"] if s["id"] == "markers"] == []
        assert payload["overall_ok"] is True

    @pytest.mark.parametrize(
        "capability_kwargs",
        [
            {"state": "ready", "plex_pass": True, "lock_holder": True, "detection": {"intro": "never"}},
            {"state": "needs_pass", "plex_pass": False, "lock_holder": True},
            {"state": "needs_local_db", "fs_type": "nfs4"},
            {
                "state": "needs_plex_detection_once",
                "plex_pass": True,
                "lock_holder": True,
                "detection": {"intro": "scheduled"},
            },
        ],
    )
    def test_no_marker_row_is_ever_severity_info(self, capability_kwargs):
        """``servers.js _partitionChecks`` drops every ``info`` row, so one here would never render."""
        kwargs = dict(capability_kwargs)
        state = kwargs.pop("state")
        server = self._server({"enabled": True, "library_ids": None, "plex": self.CONFIRMED})

        payload = self._readiness(server, self._capability(state, **kwargs))

        rows = self._marker_checks(payload)
        assert rows, "expected at least one Intro & Credits row"
        assert all(row["severity"] in ("critical", "recommended") for row in rows.values())

    def test_the_section_sits_before_library_settings(self):
        """Mockup order: Intro & Credits rows read first inside a bucket."""
        server = self._server({"enabled": True, "library_ids": None, "plex": self.CONFIRMED})
        capability = self._capability("ready", plex_pass=True, lock_holder=True, fs_type="ext4")

        ids = [s["id"] for s in self._readiness(server, capability)["sections"]]

        assert ids.index("markers") < ids.index("library_settings")


class TestPlexLibraryMarkerSettings(_MarkerReadinessHarness):
    """Each Intro & Credits library's own "Intro markers" / "Credits markers" setting (Edit library → Advanced).

    While one is off, Plex serves no marker of that type in the library, its own or ours, so no skip button shows
    (proven on production 2026-09-24). A setting that is off is a must-fix row with a "Turn on"; nothing offers to
    turn one off. The note under the rows offers Plex's server-wide Never instead, which stops Plex's detection and
    hides nothing.
    """

    INTRO = "enableIntroMarkerGeneration"
    CREDITS = "enableCreditsMarkerGeneration"
    ALL_ON = {
        "1": {"type": "movie", "intro": None, "credits": True},
        "2": {"type": "show", "intro": True, "credits": True},
        "3": {"type": "show", "intro": True, "credits": True},
    }
    BOTH_REASON = (
        'Plex\'s "Intro markers" and "Credits markers" are off for this library, and Plex then hides every skip '
        "marker in it, this app's included."
    )
    BOTH_NOTE = (
        "Don't want Plex detecting intros itself? Set Plex's server-wide \"Generate intro video markers\" and "
        '"Generate credits video markers" to Never instead. That stops Plex\'s detection and keeps skip buttons '
        "working."
    )

    def _payload(
        self,
        server,
        library_detection: object,
        *,
        detection: dict | None = None,
        library_calls: list | None = None,
    ) -> dict:
        detection = detection or {"intro": "scheduled", "credits": "asap"}
        capability = self._capability("ready", plex_pass=True, lock_holder=True, fs_type="ext4", detection=detection)
        return self._readiness(server, capability, library_detection=library_detection, library_calls=library_calls)

    def _hidden(self, payload: dict) -> list[dict]:
        return [c for c in self._marker_checks(payload).values() if c["id"].startswith("markers_plex_library_markers")]

    def test_a_library_with_its_settings_off_is_a_must_fix_row_with_turn_on(self):
        tv_off = {**self.ALL_ON, "2": {"type": "show", "intro": False, "credits": False}}

        payload = self._payload(self._server_with_libraries(library_ids=["2"]), tv_off)

        [row] = self._hidden(payload)
        assert row["id"] == "markers_plex_library_markers_2"
        assert row["label"] == "TV Shows: skip buttons are hidden"
        assert (row["severity"], row["ok"]) == ("critical", False)
        assert row["reason"] == self.BOTH_REASON
        assert (row["current"], row["recommended"]) == ("off", "on")
        assert (row["fix_action"], row["fix_label"]) == ("enable", "Turn on")
        assert list(row["actions"]) == ["enable"], "Turn on is the only fix: nothing turns a library's markers off"
        assert "bulk" not in row, "Turn on is in Fix must-fix items / Fix all"
        action = row["actions"]["enable"]
        assert action["action"] == "turn_on_plex_library_markers"
        assert action["args"] == {"library_id": "2", "prefs": [self.INTRO, self.CREDITS]}
        assert action["confirm"]["kind"] == "button"
        assert "TV Shows" in action["confirm"]["body"]
        assert "turn_off" not in json.dumps(payload), "no Turn off action anywhere in Setup Health"
        assert "markers_plex_library_markers_2" in self._failing_critical(payload)
        assert payload["overall_ok"] is False

    def test_the_note_offers_server_wide_never_for_the_types_that_are_off(self):
        tv_off = {**self.ALL_ON, "2": {"type": "show", "intro": False, "credits": False}}

        [row] = self._hidden(self._payload(self._server_with_libraries(library_ids=["2"]), tv_off))

        note = row["note"]
        assert note["text"] == self.BOTH_NOTE
        assert note["button"] == "Set server-wide to Never"
        assert note["action"]["action"] == "set_plex_detection_never"
        assert note["action"]["args"] == {"types": ["intro", "credits"]}
        assert note["action"]["confirm"]["kind"] == "button"

    @pytest.mark.parametrize(
        ("library_id", "entry", "reason", "prefs"),
        [
            (
                "1",
                {"type": "movie", "intro": None, "credits": False},
                'Plex\'s "Credits markers" is off for this library, and Plex then hides every credits marker in it, '
                "this app's included.",
                [CREDITS],
            ),
            (
                "2",
                {"type": "show", "intro": False, "credits": True},
                'Plex\'s "Intro markers" is off for this library, and Plex then hides every intro marker in it, '
                "this app's included.",
                [INTRO],
            ),
        ],
        ids=["movies-credits-off", "tv-intro-off"],
    )
    def test_only_the_types_actually_off_are_named(self, library_id, entry, reason, prefs):
        payload = self._payload(
            self._server_with_libraries(library_ids=[library_id]), {**self.ALL_ON, library_id: entry}
        )

        [row] = self._hidden(payload)
        assert row["reason"] == reason
        assert row["actions"]["enable"]["args"] == {"library_id": library_id, "prefs": prefs}

    def test_the_note_names_only_the_types_in_scope(self):
        movies_off = {**self.ALL_ON, "1": {"type": "movie", "intro": None, "credits": False}}

        [row] = self._hidden(self._payload(self._server_with_libraries(library_ids=["1"]), movies_off))

        assert row["note"]["text"] == (
            "Don't want Plex detecting credits itself? Set Plex's server-wide \"Generate credits video markers\" to "
            "Never instead. That stops Plex's detection and keeps skip buttons working."
        )
        assert row["note"]["action"]["args"] == {"types": ["credits"]}

    def test_one_note_under_the_last_hidden_library(self):
        both_off = {
            **self.ALL_ON,
            "1": {"type": "movie", "intro": None, "credits": False},
            "2": {"type": "show", "intro": False, "credits": True},
        }

        rows = self._hidden(self._payload(self._server_with_libraries(library_ids=["1", "2"]), both_off))

        assert [row["label"] for row in rows] == [
            "Movies: skip buttons are hidden",
            "TV Shows: skip buttons are hidden",
        ]
        assert "note" not in rows[0]
        assert rows[1]["note"]["action"]["args"] == {"types": ["intro", "credits"]}

    @pytest.mark.parametrize(
        ("redetect", "detection"),
        [
            ("restore", {"intro": "never", "credits": "never"}),
            ("keep_plex", {"intro": "scheduled", "credits": "asap"}),
            ("restore", {"intro": None, "credits": None}),
        ],
        ids=["plex-already-never-detects", "keep-plexs-wants-its-detection", "server-prefs-unreadable"],
    )
    def test_no_note_when_server_wide_never_isnt_wanted_or_changes_nothing(self, redetect, detection):
        tv_off = {**self.ALL_ON, "2": {"type": "show", "intro": False, "credits": False}}
        server = self._server_with_libraries(redetect=redetect, library_ids=["2"])

        [row] = self._hidden(self._payload(server, tv_off, detection=detection))

        assert row["label"] == "TV Shows: skip buttons are hidden"
        assert "note" not in row

    def test_every_library_showing_its_markers_is_one_passing_row(self):
        payload = self._payload(self._server_with_libraries(), self.ALL_ON)

        [row] = self._hidden(payload)
        assert row["id"] == "markers_plex_library_markers"
        assert row["label"] == "Plex shows skip buttons in your Intro & Credits libraries"
        assert (row["severity"], row["ok"]) == ("critical", True)
        assert (row["current"], row["recommended"]) == ("on", "on")
        assert row["actions"] == {}

    @pytest.mark.parametrize(
        "library_detection",
        [
            RuntimeError("down"),
            None,
            {"2": {"type": "show", "intro": None, "credits": None}},
            {"2": {"type": "show", "intro": True, "credits": None}},
        ],
        ids=["read-raised", "no-section-list", "library-unreadable", "older-plex-without-credits-pref"],
    )
    def test_a_setting_that_couldnt_be_read_emits_no_row(self, library_detection):
        payload = self._payload(self._server_with_libraries(library_ids=["2"]), library_detection)
        assert self._hidden(payload) == []

    @pytest.mark.parametrize(
        ("redetect", "detection"),
        [("keep_plex", {"intro": "scheduled", "credits": "asap"}), ("restore", {"intro": "never", "credits": "never"})],
        ids=["keep-plexs", "detection-never"],
    )
    def test_the_selected_libraries_are_read_whatever_plexs_detection_does(self, redetect, detection):
        # Hiding doesn't depend on Plex's detection: "Keep Plex's" loses Plex's own skip buttons the same way.
        calls: list = []
        tv_off = {**self.ALL_ON, "2": {"type": "show", "intro": False, "credits": False}}

        payload = self._payload(
            self._server_with_libraries(redetect=redetect), tv_off, detection=detection, library_calls=calls
        )

        assert calls == [["1", "2", "3"]]
        assert [row["label"] for row in self._hidden(payload)] == ["TV Shows: skip buttons are hidden"]

    def test_the_confirm_body_escapes_the_library_name(self):
        """``_openConfirmModal`` renders the body as HTML."""
        library = Library(id="2", name="<b>TV</b>", remote_paths=(), kind="episode")
        server = self._server({"enabled": True, "library_ids": None, "plex": self.CONFIRMED}, libraries=[library])

        [row] = self._hidden(self._payload(server, {"2": {"type": "show", "intro": False, "credits": True}}))

        body = row["actions"]["enable"]["confirm"]["body"]
        assert "&lt;b&gt;TV&lt;/b&gt;" in body and "<b>" not in body
        assert row["label"] == "<b>TV</b>: skip buttons are hidden", "the page escapes the label itself"


class TestPlexDetectionRow(_MarkerReadinessHarness):
    """The "Plex's own detection" row: Plex's detection overwrites ours under "Use ours", and the fix is its server-wide
    Never — never a library's own setting, which would hide every marker there."""

    ALL_ON = TestPlexLibraryMarkerSettings.ALL_ON

    def _row(self, server, detection: dict, *, library_detection: object = None) -> dict:
        capability = self._capability("ready", plex_pass=True, lock_holder=True, fs_type="ext4", detection=detection)
        payload = self._readiness(server, capability, library_detection=library_detection)
        return self._marker_checks(payload)["markers_plex_detection"]

    def test_server_never_is_all_good_whatever_the_libraries_say(self):
        row = self._row(
            self._server_with_libraries(), {"intro": "never", "credits": "never"}, library_detection=self.ALL_ON
        )

        assert (row["ok"], row["severity"]) == (True, "recommended")
        assert row["label"] == "Plex's own detection is off"
        assert (row["current"], row["recommended"]) == ("Off", "Off")
        assert row["actions"] == {}

    @pytest.mark.parametrize(
        "library_detection",
        [ALL_ON, {**ALL_ON, "2": {"type": "show", "intro": False, "credits": False}}],
        ids=["library-on", "library-off-and-about-to-be-turned-on"],
    )
    def test_server_on_recommends_server_wide_never(self, library_detection):
        row = self._row(
            self._server_with_libraries(library_ids=["2"]),
            {"intro": "scheduled", "credits": "scheduled"},
            library_detection=library_detection,
        )

        assert (row["ok"], row["severity"]) == (False, "recommended")
        assert row["label"] == "Plex's own detection can replace your markers"
        assert (row["current"], row["recommended"]) == ("On", "Never")
        assert row["reason"] == "Plex settings → Library → Generate intro and credits video markers → Never."
        assert (row["fix_action"], row["fix_label"]) == ("disable", "Set server-wide to Never")
        # Never reaches every library: only this row's own button (and its confirm) sets it, never "Fix all".
        assert row["bulk"] is False
        action = row["actions"]["disable"]
        assert action["action"] == "set_plex_detection_never"
        assert action["args"] == {"types": ["intro", "credits"]}
        assert list(row["actions"]) == ["disable"]
        assert "libraries" not in row, "no per-library buttons any more"

    def test_only_the_types_plex_detects_server_wide_and_in_these_libraries_are_set(self):
        row = self._row(
            self._server_with_libraries(library_ids=["1", "2"]),
            {"intro": "never", "credits": "scheduled"},
            library_detection=self.ALL_ON,
        )
        assert row["actions"]["disable"]["args"] == {"types": ["credits"]}

    def test_intro_detection_doesnt_reach_a_movie_library(self):
        row = self._row(
            self._server_with_libraries(library_ids=["1"]),
            {"intro": "scheduled", "credits": "never"},
            library_detection=self.ALL_ON,
        )

        assert (row["ok"], row["severity"]) == (True, "recommended")
        assert row["label"] == "Plex's own detection doesn't reach your Intro & Credits libraries"
        assert (row["current"], row["recommended"], row["actions"]) == (None, None, {})

    @pytest.mark.parametrize("library_detection", [RuntimeError("down"), None], ids=["read-raised", "no-section-list"])
    def test_libraries_that_couldnt_be_read_still_get_the_server_wide_fix(self, library_detection):
        row = self._row(
            self._server_with_libraries(library_ids=["2"]),
            {"intro": "scheduled", "credits": "scheduled"},
            library_detection=library_detection,
        )

        assert (row["ok"], row["current"], row["recommended"]) == (False, "On", "Never")
        assert row["actions"]["disable"]["args"] == {"types": ["intro", "credits"]}

    def test_keep_plex_never_warns(self):
        row = self._row(
            self._server_with_libraries(redetect="keep_plex"),
            {"intro": "scheduled", "credits": "scheduled"},
            library_detection=self.ALL_ON,
        )

        assert (row["ok"], row["severity"]) == (True, "recommended")
        assert row["label"] == "Keeping Plex's own markers: its detection can stay on"
        assert (row["current"], row["recommended"], row["reason"], row["actions"]) == (None, None, None, {})

    def test_intro_and_credits_off_on_the_server_has_no_detection_row(self):
        calls: list = []
        markers = {"enabled": False, "library_ids": None, "plex": self.CONFIRMED}
        server = self._server(markers, libraries=self._libraries())

        payload = self._readiness(server, self._capability("ready"), library_detection=self.ALL_ON, library_calls=calls)

        assert list(self._marker_checks(payload)) == ["markers_off"]
        assert calls == []

    def test_the_row_keeps_its_id_so_a_dismissal_still_applies(self):
        """One id for every variant: the Dismiss the user already clicked keeps hiding the warning."""
        rows = [
            self._row(self._server_with_libraries(redetect=redetect), detection, library_detection=self.ALL_ON)
            for redetect, detection in [
                ("restore", {"intro": "scheduled", "credits": "scheduled"}),
                ("keep_plex", {"intro": "scheduled", "credits": "scheduled"}),
                ("restore", {"intro": "never", "credits": "never"}),
            ]
        ]
        assert {row["id"] for row in rows} == {"markers_plex_detection"}


class TestPlexMarkerAgentReadiness(_MarkerReadinessHarness):
    """The row for the Plex marker agent — the whole write path for a Plex on another machine.

    ``AGENT_UNAVAILABLE`` returns from ``capability()`` before Plex Pass, the marker list, the database and
    detection are read, so without this row a Plex writing no markers at all showed either no Intro & Credits
    section (Plex unreachable too) or, when Plex still answered over HTTP, a lone green "Plex Pass is active".
    """

    @staticmethod
    def _agent(state: str = "connected", url: str = "http://plex-host.lan:9494", **extra) -> dict:
        return {"url": url, "version": "1.0.0", "state": state, "machine_identifier": "", **extra}

    def _agent_row(self, capability: dict) -> dict:
        server = self._server({"enabled": True, "library_ids": None, "plex": self.CONFIRMED})
        return self._marker_checks(self._readiness(server, capability))["markers_plex_agent"]

    @pytest.mark.parametrize(
        ("agent", "label", "current", "reason"),
        [
            (
                {"state": "unreachable"},
                "The Plex database node isn't answering",
                "can't be reached",
                "Markers wait here until it answers again. Nothing is lost.",
            ),
            (
                {"state": "rejected"},
                "The Plex database node refused this app's key",
                "key refused",
                "Set the same key on the node and on the Nodes page.",
            ),
            (
                {"state": "incompatible"},
                "The Plex database node and this app are different versions",
                "version mismatch",
                "The Intro & Credits tab says which of the two to update.",
            ),
            (
                {"state": "connected", "wrong_plex": True},
                "The Plex database node is beside a different Plex",
                "wrong Plex server",
                "Check which node this server uses in Edit → Connection: markers would have gone into the wrong database.",
            ),
            # Connected and refused anyway, but NOT the wrong Plex: the agent answered something this app can't
            # decode. Inferring "wrong Plex" from connected-yet-refused would send the user to change a correct
            # address, so this cell has to read as "not answering" instead.
            (
                {"state": "connected"},
                "The Plex database node isn't answering",
                "can't be reached",
                "Markers wait here until it answers again. Nothing is lost.",
            ),
        ],
        ids=[
            "unreachable",
            "rejected",
            "incompatible",
            "connected-to-the-wrong-plex",
            "connected-but-the-answer-was-unreadable",
        ],
    )
    def test_every_refused_agent_state_is_its_own_must_fix_row(self, agent, label, current, reason):
        row = self._agent_row(self._capability("agent_unavailable", agent=self._agent(**agent), plex_pass=True))

        assert row["label"] == label
        assert row["severity"] == "critical"
        assert row["ok"] is False
        assert (row["current"], row["recommended"]) == (current, "connected")
        assert row["reason"] == reason
        # Nothing this app can toggle for the user → the card shows the read-only badge, not a fix button.
        assert row["actions"] == {}
        # The fix happens on the agent's own machine, not in Plex's admin UI — servers.js reads this to swap
        # the badge to "Fix on the agent".
        assert row["fix_where"] == "agent"

    @pytest.mark.parametrize(
        ("state", "label", "current"),
        [
            ("disabled", "The Plex database node is turned off", "turned off"),
            ("no_node", "This server's Plex database node isn't on the Nodes page", "no node"),
        ],
    )
    def test_a_node_this_app_refused_to_use_is_fixed_in_this_app(self, state, label, current):
        row = self._agent_row(self._capability("agent_unavailable", agent=self._agent(state)))

        assert (row["label"], row["current"], row["ok"], row["severity"]) == (label, current, False, "critical")
        # The fix is on the Nodes page or in Edit → Connection: servers.js shows "Fix in this app".
        assert row["fix_where"] == "app"

    def test_a_working_agent_is_a_passing_row(self):
        capability = self._capability("ready", agent=self._agent(), plex_pass=True, lock_holder=True, fs_type="ext4")

        row = self._agent_row(capability)

        assert row["label"] == "The Plex database node is connected"
        assert row["ok"] is True
        assert (row["current"], row["recommended"]) == ("connected", "connected")
        assert row["reason"] is None

    @pytest.mark.parametrize(
        "agent",
        [{"url": "http://a:9494"}, {"url": "http://a:9494", "state": ""}, {"state": "something-new"}],
        ids=["no-state-key", "empty-state", "unknown-state"],
    )
    def test_a_state_this_build_doesnt_know_reads_as_cant_be_reached(self, agent):
        """The same fallback the Edit tab's badge uses (``markers_server_tab.js AGENT_BADGES``)."""
        row = self._agent_row(self._capability("agent_unavailable", agent=agent))

        assert row["current"] == "can't be reached"
        assert row["ok"] is False

    def test_a_refusal_with_no_agent_block_still_emits_the_row(self):
        """Defensive: the row exists so this state is never silent, whatever the details carry."""
        row = self._agent_row(self._capability("agent_unavailable"))

        assert row["current"] == "can't be reached"
        assert row["severity"] == "critical"

    def test_a_plex_with_no_agent_gets_no_agent_row(self):
        capability = self._capability("ready", plex_pass=True, lock_holder=True, fs_type="ext4")
        assert "markers_plex_agent" not in self._marker_checks(self._readiness(self._server_on(), capability))

    def test_an_unavailable_agent_fails_the_card_instead_of_looking_healthy(self, tmp_path):
        """The regression: Plex still answers over HTTP, so ``plex_pass`` is known and used to be the only row —
        a green "Plex Pass is active" on a server no marker can reach."""
        capability = self._capability("agent_unavailable", agent=self._agent("unreachable"), plex_pass=True)

        payload = self._readiness(self._server_on(str(tmp_path)), capability)

        checks = self._marker_checks(payload)
        assert list(checks) == ["markers_plex_agent", "markers_plex_pass"]
        assert self._failing_critical(payload) == ["markers_plex_agent"]
        section = next(s for s in payload["sections"] if s["id"] == "markers")
        assert (section["ok"], section["severity"]) == (False, "critical")
        assert payload["overall_ok"] is False

    def test_an_unavailable_agent_on_an_unreachable_plex_still_emits_the_row(self, tmp_path):
        """The cell the other test's ``plex_pass`` hides: with no fact at all the section used to be None."""
        payload = self._readiness(
            self._server_on(str(tmp_path)), self._capability("agent_unavailable", agent=self._agent("unreachable"))
        )

        assert list(self._marker_checks(payload)) == ["markers_plex_agent"]
        assert self._failing_critical(payload) == ["markers_plex_agent"]
        assert payload["overall_ok"] is False

    @pytest.mark.parametrize("state", ["unreachable", "rejected", "incompatible", "connected"])
    def test_no_agent_row_is_ever_severity_info(self, state):
        """``servers.js _partitionChecks`` drops every ``info`` row, so one here would never render."""
        row = self._agent_row(self._capability("agent_unavailable", agent=self._agent(state)))
        assert row["severity"] in ("critical", "recommended")

    def test_the_agent_row_reads_first(self):
        """It is the gate: when it fails nothing past it was even checked."""
        capability = self._capability("ready", agent=self._agent(), plex_pass=True, lock_holder=True, fs_type="ext4")
        assert list(self._marker_checks(self._readiness(self._server_on(), capability)))[0] == "markers_plex_agent"

    def test_the_states_are_the_ones_the_transport_sets(self):
        """`readiness` keeps its own copy of the state names; a rename in the transport must not drift past it."""
        from media_preview_generator.markers import readiness
        from media_preview_generator.markers.publishers import plex_remote

        assert set(readiness.AGENT_STATES) == {
            plex_remote.AGENT_UNREACHABLE,
            plex_remote.AGENT_REJECTED,
            plex_remote.AGENT_INCOMPATIBLE,
            plex_remote.AGENT_NO_ROLE,
            plex_remote.AGENT_DISABLED,
            plex_remote.AGENT_NO_NODE,
            plex_remote.AGENT_UNCONFIRMED_NODE,
        }
        assert readiness.AGENT_FIXED_IN_APP == {
            plex_remote.AGENT_DISABLED,
            plex_remote.AGENT_NO_NODE,
            plex_remote.AGENT_UNCONFIRMED_NODE,
        }
        assert readiness.AGENT_RECOMMENDED == plex_remote.AGENT_CONNECTED
        assert readiness.AGENT_FALLBACK_STATE == plex_remote.AGENT_UNREACHABLE

    def test_the_database_row_names_the_agents_machine_when_an_agent_did_the_check(self):
        """The check ran on the agent's machine, so "this machine" would be about the wrong container —
        and the fix would tell the user to move the app the agent exists to leave where it is."""
        capability = self._capability("needs_local_db", agent=self._agent(), fs_type="nfs4", db_path="/agent/db")

        row = self._marker_checks(self._readiness(self._server_on(), capability))["markers_plex_db_local"]

        assert row["label"] == "The Plex database node isn't on the machine with Plex's database"
        assert (row["current"], row["recommended"]) == ("another machine", "the node's machine")
        assert row["reason"] == (
            "Run the Plex database node on the Plex machine, with Plex's config folder on a local disk."
        )
        assert "run this app on the same machine as Plex" not in row["reason"]
        assert "The Plex database node does this write" in row["explanation"]
        # Every piece of the row's copy switches together — a tooltip still saying "this app must run on the
        # Plex machine" would contradict the label right next to it.
        assert row["tooltip"] == (
            "Markers go straight into Plex's database, so the Plex database node must run on the Plex machine "
            "with that machine's own copy of Plex's config folder."
        )
        # The fix happens on the agent's own machine, not in Plex's admin UI.
        assert row["fix_where"] == "agent"

    def test_the_database_row_keeps_this_machine_without_an_agent(self):
        capability = self._capability("needs_local_db", fs_type="nfs4", db_path="/plex/db")

        row = self._marker_checks(self._readiness(self._server_on(), capability))["markers_plex_db_local"]

        assert row["label"] == "Plex's library database isn't on this machine"
        assert (row["current"], row["recommended"]) == ("another machine", "this machine")
        assert row["tooltip"] == (
            "Markers go straight into Plex's database, so this app must run on the Plex machine, or reach it "
            "through a Plex database node."
        )
        # No agent configured, so the fix is on this app's own machine — the shipped "Change in Plex UI" badge.
        assert "fix_where" not in row

    def test_an_agent_that_can_write_says_so_without_claiming_this_machine(self):
        capability = self._capability("ready", agent=self._agent(), plex_pass=True, lock_holder=True, fs_type="ext4")

        row = self._marker_checks(self._readiness(self._server_on(), capability))["markers_plex_db_local"]

        assert row["label"] == "The Plex database node is on the machine with Plex's database"
        assert row["ok"] is True
        assert (row["current"], row["recommended"]) == ("the node's machine", "the node's machine")
        assert row["fix_where"] == "agent"


class TestListItemsPaging:
    """A whole library is never held in memory: Plex is asked one page at a time.

    A 121k-episode library listed in one call peaked at ~2 GB per job (three jobs per
    nightly run), and the freed memory stayed with the worker for good.
    """

    @staticmethod
    def _wrapper_with_section(mock_config, metadata_type: str, names: list[str]):
        from types import SimpleNamespace

        wrapper = PlexServer(mock_config)
        section = MagicMock()
        section.key = 2
        section.title = "Library"
        section.METADATA_TYPE = metadata_type
        all_items = [
            SimpleNamespace(
                ratingKey=i,
                title=name,
                grandparentTitle="Show",
                seasonEpisode="s01e01",
                locations=[f"/data/{name}.mkv"],
            )
            for i, name in enumerate(names, start=1)
        ]

        def search(*, container_start, container_size, maxresults, **kwargs):
            return all_items[container_start : container_start + min(container_size, maxresults)]

        section.search.side_effect = search
        plex = MagicMock()
        plex.library.sections.return_value = [section]
        wrapper._plex = plex
        return wrapper, section

    @pytest.mark.parametrize(
        ("metadata_type", "expected_libtype"),
        [("episode", {"libtype": "episode"}), ("movie", {})],
    )
    def test_requests_one_page_at_a_time_when_listing_a_library(
        self, mock_config, monkeypatch, metadata_type, expected_libtype
    ):
        monkeypatch.setattr("media_preview_generator.servers.plex._LIST_ITEMS_PAGE_SIZE", 2)
        wrapper, section = self._wrapper_with_section(mock_config, metadata_type, ["a", "b", "c", "d", "e"])

        items = list(wrapper.list_items("2", sort_by="newest"))

        assert [i.remote_path for i in items] == [f"/data/{n}.mkv" for n in "abcde"]
        calls = [c.kwargs for c in section.search.call_args_list]
        assert calls == [
            {"container_start": s, "container_size": 2, "maxresults": 2, "sort": "addedAt:desc", **expected_libtype}
            for s in (0, 2, 4)
        ]

    def test_asks_for_one_more_page_when_the_last_page_is_full(self, mock_config, monkeypatch):
        monkeypatch.setattr("media_preview_generator.servers.plex._LIST_ITEMS_PAGE_SIZE", 2)
        wrapper, section = self._wrapper_with_section(mock_config, "episode", ["a", "b", "c", "d"])

        items = list(wrapper.list_items("2"))

        assert len(items) == 4
        assert [c.kwargs["container_start"] for c in section.search.call_args_list] == [0, 2, 4]

    def test_hands_on_items_before_fetching_the_next_page(self, mock_config, monkeypatch):
        monkeypatch.setattr("media_preview_generator.servers.plex._LIST_ITEMS_PAGE_SIZE", 2)
        wrapper, section = self._wrapper_with_section(mock_config, "episode", ["a", "b", "c", "d", "e"])

        stream = wrapper.list_items("2")
        first = next(stream)

        assert first.remote_path == "/data/a.mkv"
        assert section.search.call_count == 1

    def test_keeps_items_already_listed_when_a_later_page_fails(self, mock_config, monkeypatch):
        monkeypatch.setattr("media_preview_generator.servers.plex._LIST_ITEMS_PAGE_SIZE", 2)
        monkeypatch.setattr("media_preview_generator.plex_client.time.sleep", lambda *_: None)
        wrapper, section = self._wrapper_with_section(mock_config, "episode", ["a", "b", "c"])
        first_page = section.search.side_effect

        def search(**kwargs):
            if kwargs["container_start"] > 0:
                raise requests.exceptions.ConnectionError("Plex went away")
            return first_page(**kwargs)

        section.search.side_effect = search

        items = list(wrapper.list_items("2"))

        assert [i.remote_path for i in items] == ["/data/a.mkv", "/data/b.mkv"]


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

        conn = plex_server_under_test._connect.return_value
        conn.query.side_effect = [ET.fromstring(self._EPISODE), ET.fromstring(self._show(ordering))]
        out = plex_server_under_test.get_external_ids("1")
        assert (out["episode_tvdb"], out["episode_order"], out["tvdb"]) == ("9001", ordering, "275274")
        assert "multi_episode" not in out
        assert conn.query.call_count == 2

    def test_missing_ordering_and_no_episode_guid_stay_none_when_prefs_have_none(self, plex_server_under_test):
        import xml.etree.ElementTree as ET

        conn = plex_server_under_test._connect.return_value
        episode = '<MediaContainer><Video type="episode" parentIndex="2" index="3" grandparentRatingKey="99"/></MediaContainer>'
        conn.query.side_effect = [ET.fromstring(episode), ET.fromstring(self._show())]
        out = plex_server_under_test.get_external_ids("1")
        assert (out["episode_tvdb"], out["episode_order"]) == (None, None)
        assert conn.query.call_count == 2

    def test_missing_show_ordering_reads_the_library_default_once(self, plex_server_under_test):
        import xml.etree.ElementTree as ET

        conn = plex_server_under_test._connect.return_value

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

        conn = plex_server_under_test._connect.return_value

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

        conn = plex_server_under_test._connect.return_value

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

        conn = plex_server_under_test._connect.return_value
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

        conn = plex_server_under_test._connect.return_value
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
        from media_preview_generator.servers.plex import photo_videos_key

        assert photo_videos_key(5, sort="addedAt:desc") == self._key("addedAt:desc")
        assert photo_videos_key("5", sort="addedAt:asc", added_since=1700000000) == self._key("addedAt:asc", 1700000000)

    @staticmethod
    def _wrapper(mock_config, names: list[str]):
        from types import SimpleNamespace

        wrapper = PlexServer(mock_config)
        section = MagicMock()
        section.key = 5
        section.title = "Phone"
        section.METADATA_TYPE = "photo"
        clips = [
            SimpleNamespace(
                ratingKey=i,
                title=name,
                year=2024,
                addedAt=datetime(2026, 1, i),
                locations=[f"/photos/{name}.mp4"],
                media=[SimpleNamespace(parts=[SimpleNamespace(hash=f"h{i}", file=f"/photos/{name}.mp4")])],
            )
            for i, name in enumerate(names, start=1)
        ]
        section._server.fetchItems.side_effect = lambda ekey, *, container_start, container_size, maxresults: clips[
            container_start : container_start + min(container_size, maxresults)
        ]
        plex = MagicMock()
        plex.library.sections.return_value = [section]
        wrapper._plex = plex
        return wrapper, section

    @pytest.mark.parametrize(
        ("sort_by", "sort"), [("newest", "addedAt:desc"), ("oldest", "addedAt:asc"), (None, "addedAt:asc")]
    )
    def test_listing_pages_through_the_clip_key(self, mock_config, monkeypatch, sort_by, sort):
        monkeypatch.setattr("media_preview_generator.servers.plex._LIST_ITEMS_PAGE_SIZE", 2)
        wrapper, section = self._wrapper(mock_config, ["a", "b", "c"])

        items = list(wrapper.list_items("5", sort_by=sort_by))

        assert [i.remote_path for i in items] == [f"/photos/{n}.mp4" for n in "abc"]
        assert section._server.fetchItems.call_args_list == [
            call(self._key(sort), container_start=start, container_size=2, maxresults=2) for start in (0, 2)
        ]
        section.search.assert_not_called()

    def test_a_listed_clip_carries_its_id_hash_and_kind(self, mock_config):
        wrapper, _section = self._wrapper(mock_config, ["a"])

        (item,) = wrapper.list_items("5")

        assert (item.id, item.library_id, item.title, item.media_type) == ("1", "5", "a", "photo")
        assert item.remote_path == "/photos/a.mp4"
        assert item.bundle_metadata == (("h1", "/photos/a.mp4"),)
        assert item.added_at is not None
        assert item.original_title is None and item.series_id is None and item.season_number is None

    def test_a_music_library_is_still_skipped(self, mock_config):
        wrapper, section = self._wrapper(mock_config, ["a"])
        section.METADATA_TYPE = "track"

        assert list(wrapper.list_items("5")) == []
        section.search.assert_not_called()
        section._server.fetchItems.assert_not_called()

    @pytest.mark.parametrize(
        ("metadata_type", "type_id"), [("photo", 12), ("movie", 1), ("episode", 4), ("track", None)]
    )
    def test_the_path_lookup_asks_for_the_librarys_video_type(self, mock_config, metadata_type, type_id):
        wrapper = PlexServer(mock_config)
        mock_config.plex_library_ids = []
        mock_config.plex_libraries = []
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
        mock_config.plex_libraries = []
        mock_config.plex_library_ids = []
        wrapper = PlexServer(mock_config)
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

    @pytest.mark.parametrize("method", ["search_items", "search_suggestions"])
    @pytest.mark.parametrize(
        ("typed", "title", "asked"),
        [
            ("IMG_5858", "IMG_5858", ["IMG_5858"]),
            ("Beach_Day", "Beach Day", ["Beach_Day", "beach day"]),
            ("Beach Day", "Beach Day", ["beach day"]),
        ],
    )
    def test_finds_it(self, plex_wrapper, method, typed, title, asked):
        fake_plex = self._plex([title])
        with patch.object(PlexServer, "_connect", return_value=fake_plex):
            found = getattr(plex_wrapper, method)(typed, limit=10)

        assert [hit.title for hit in found] == [title]
        assert method == "search_items" or found[0].kind == "clip"
        assert [call.kwargs["query"] for call in fake_plex.search.call_args_list] == asked


class TestEmptyLibrarySelection:
    def test_set_vendor_extraction_changes_nothing_when_no_library_is_selected(self, plex_wrapper):
        section = MagicMock(type="movie", key="1")
        with patch.object(plex_wrapper, "_connect") as connect:
            connect.return_value.library.sections.return_value = [section]
            results = plex_wrapper.set_vendor_extraction(scan_extraction=False, library_ids=[])

        assert results == {}
        section.editAdvanced.assert_not_called()


def _saved_server(**overrides):
    """A :class:`PlexServer` built the way production builds one, from a saved :class:`ServerConfig`."""
    values = {
        "id": "plex-saved",
        "type": ServerType.PLEX,
        "name": "Saved Plex",
        "enabled": True,
        "url": "http://plex:32400",
        "auth": {"token": "t"},
        "libraries": [],
        "output": {},
    }
    values.update(overrides)
    return PlexServer(ServerConfig(**values))


class TestSavedServerWithoutAConfigFolderKey:
    def test_setup_health_says_the_folder_is_not_configured(self):
        """The publisher writes nothing without the key, so Setup Health must not assume ``/plex``."""
        with patch.object(PlexServer, "_connect", side_effect=ConnectionError("offline")):
            with patch("media_preview_generator.servers.plex.requests.get", side_effect=requests.ConnectionError("x")):
                payload = _saved_server().previews_readiness()

        row = next(s for s in payload["sections"] if s["id"] == "plex_config_folder")["checks"][0]
        assert row["ok"] is False
        assert row["current"] == "unset"
        assert row["meta"] == {"path": ""}


class TestEmptyTreeAnswer:
    def test_an_empty_answer_is_a_failed_lookup(self, plex_server_under_test):
        """plexapi gives None for a 200 with no body."""
        plex_server_under_test._connect.return_value.query.return_value = None

        assert plex_server_under_test.get_bundle_parts("7") == []


class TestSingularPathIsTheFirstOfThePlural:
    def test_the_api_path_form_of_an_item_id_is_accepted(self, plex_server_under_test):
        conn = plex_server_under_test._connect.return_value
        part = MagicMock(file="/m/a.mkv")
        conn.fetchItem.return_value = MagicMock(media=[MagicMock(parts=[part])])

        assert plex_server_under_test.resolve_item_to_remote_path("/library/metadata/7") == "/m/a.mkv"
        conn.fetchItem.assert_called_once_with(7)


def _plex_holding(server, files_by_key, *, sections=("1",)):
    """Answer the reverse lookup's ``file=`` query of each section with these items."""
    conn = server._connect.return_value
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
        _plex_holding(plex_server_under_test, [("1", self.OTHER), ("2", self.MINE)])

        assert plex_server_under_test._resolve_one_path("/mnt/elsewhere/Season 01/S01E01.mkv") is None

    def test_a_mapped_exact_file_wins_before_the_unmapped_tail(self, plex_server_under_test):
        """The unmapped app path is tried first; the exact Plex path is one mapping away."""
        _plex_holding(plex_server_under_test, [("1", self.OTHER), ("2", self.MINE)])
        plex_server_under_test._config.path_mappings = [{"remote_prefix": "/tv", "local_prefix": "/data/tv"}]

        assert plex_server_under_test.resolve_remote_path_to_item_id("/data/tv/Show A/Season 01/S01E01.mkv") == "2"

    def test_a_folder_name_is_matched_whole(self, plex_server_under_test):
        _plex_holding(plex_server_under_test, [("1", "/movies/Other Film/Film.mkv")])

        assert plex_server_under_test._resolve_one_path("/data/Film/Film.mkv") is None

    def test_one_file_held_by_two_items_still_resolves_by_its_tail(self, plex_server_under_test):
        """A double episode: two items, one file."""
        _plex_holding(plex_server_under_test, [("5", self.MINE), ("6", self.MINE)])

        found = list(plex_server_under_test._items_at_path("/mnt/Season 01/S01E01.mkv"))

        assert found == [("5", self.MINE), ("6", self.MINE)]

    def test_a_tail_match_is_not_trusted_while_a_library_could_not_be_read(self, plex_server_under_test):
        conn = _plex_holding(plex_server_under_test, [], sections=("1", "2"))
        only = MagicMock(ratingKey="1", media=[MagicMock(parts=[MagicMock(file=self.OTHER)])])
        conn.fetchItems.side_effect = [[only], RuntimeError("busy")]

        assert plex_server_under_test._resolve_one_path(self.MINE) is None


@pytest.mark.parametrize(
    ("value", "key"),
    [
        ("557676", "557676"),
        (" /library/metadata/557676 ", "557676"),
        (7, "7"),
        ("", None),
        (None, None),
        ("abc", None),
        ("/library/metadata/", None),
    ],
)
def test_bare_rating_key(value, key):
    from media_preview_generator.servers.rating_key import bare_rating_key

    assert bare_rating_key(value) == key


class TestPreferenceWrites:
    """Every change to Plex's settings goes through one writer: it masks the error and forgets the cached jobs."""

    CACHED = (1e12, plex_scheduled_jobs.PlexJobSettings({}, {}, None, None))

    def test_a_refused_library_write_is_reported_with_the_password_masked(self, plex_server_under_test):
        conn = plex_server_under_test._connect.return_value
        conn.library.sections.return_value = [MagicMock(key="1", type="movie")]
        conn.query.side_effect = RuntimeError("(400) bad_request; http://bob:hunter2@plex:32400/x")

        results = plex_server_under_test.set_vendor_extraction(scan_extraction=False)

        assert results["1"].startswith("error: (400) bad_request")
        assert "hunter2" not in results["1"]
        conn.query.assert_called_once()

    @pytest.mark.parametrize("fails", [False, True])
    @pytest.mark.parametrize(
        "write",
        [
            lambda server: server.set_loudness_analysis_never(),
            lambda server: server.set_voice_activity_never(),
            lambda server: server.set_marker_detection_never(["intro"]),
            lambda server: server.set_jobs_for_previews({"GenerateVADBehavior": "asap"}),
            lambda server: server.turn_on_library_marker_detection("2", ["enableCreditsMarkerGeneration"]),
            lambda server: server.set_library_loudness_analysis_off(["2"]),
            lambda server: server.set_vendor_extraction(scan_extraction=False),
            lambda server: server.apply_flag_values([{"flag": "ScheduledLibraryUpdatesEnabled", "value": True}]),
        ],
        ids=["loudness", "voice", "markers", "jobs", "library-markers", "library-loudness", "bif", "flag"],
    )
    def test_the_cached_job_settings_are_forgotten(self, plex_server_under_test, monkeypatch, write, fails):
        conn = plex_server_under_test._connect.return_value
        conn.library.sections.return_value = [MagicMock(key="2", type="show", title="TV")]
        error = RuntimeError("refused") if fails else None
        conn.query.side_effect = error
        monkeypatch.setattr(plex_server_under_test, "_plex_http", MagicMock(side_effect=error))
        monkeypatch.setitem(plex_scheduled_jobs._cache, "plex-test", self.CACHED)

        write(plex_server_under_test)

        assert "plex-test" not in plex_scheduled_jobs._cache


class TestConnectionFailureTexts:
    """What Test connection says on the Servers page."""

    @staticmethod
    def _answer(server, *, status=None, raises=None, body_error=None):
        response = MagicMock()
        if status is not None:
            response.raise_for_status.side_effect = requests.HTTPError(response=MagicMock(status_code=status))
        if body_error is not None:
            response.json.side_effect = body_error
        with patch("media_preview_generator.servers.plex.requests.get", return_value=response, side_effect=raises):
            return server.test_connection()

    @pytest.mark.parametrize(
        ("status", "text"),
        [
            (401, "Re-authenticate with Plex or check your token."),
            (403, "Ensure your account has access."),
            (404, "Check 'http://plex:32400' is your Plex base URL."),
            (500, "Plex returned HTTP 500."),
        ],
    )
    def test_an_http_error_says_what_to_do(self, status, text):
        result = self._answer(_saved_server(), status=status)

        assert result.ok is False
        assert result.message.endswith(text)

    def test_a_web_page_is_not_a_plex_server(self):
        """requests' own JSONDecodeError is also a RequestException."""
        error = requests.exceptions.JSONDecodeError("Expecting value", "<html>", 0)

        result = self._answer(_saved_server(), body_error=error)

        assert result.message.startswith("Server responded but did not return valid Plex data.")

    def test_a_url_without_a_scheme(self):
        result = self._answer(_saved_server(url="plex:32400"), raises=requests.exceptions.MissingSchema("x"))

        assert result.message == "Invalid URL 'plex:32400'. Include the scheme, e.g. http://plex:32400."

    @pytest.mark.parametrize(
        "failure",
        [requests.ConnectionError("refused"), requests.Timeout(), requests.exceptions.InvalidURL("bad")],
        ids=["unreachable", "timeout", "invalid-url"],
    )
    def test_a_password_in_the_url_is_masked(self, failure):
        server = _saved_server(url="http://bob:hunter2@plex:32400")

        result = self._answer(server, raises=failure)

        assert "bob:" in result.message
        assert "hunter2" not in result.message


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
    @pytest.mark.parametrize("method", ["search_items", "search_suggestions"])
    def test_the_other_hit_is_still_returned(self, plex_server_under_test, method, field):
        plex_server_under_test._connect.return_value.search.return_value = [_UnreadableHit(field), self.GOOD]

        results = getattr(plex_server_under_test, method)("heat")

        assert len(results) == 1
        assert "/m/Heat 2/Heat.mkv" in str(results[0])

    @pytest.mark.parametrize("method", ["search_items", "search_suggestions"])
    def test_a_search_plex_refuses_raises(self, plex_server_under_test, method):
        """Both callers turn it into a message; an empty list would read as 'no such file'."""
        plex_server_under_test._connect.return_value.search.side_effect = RuntimeError("refused")

        with pytest.raises(RuntimeError, match="refused"):
            getattr(plex_server_under_test, method)("heat")
