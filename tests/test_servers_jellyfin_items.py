"""Jellyfin libraries, their items, and looking one item up by id or path."""

# ruff: noqa: F811 - imported fixtures

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
import requests

from media_preview_generator.servers import (
    JellyfinServer,
    Library,
    MediaItem,
)
from media_preview_generator.servers.base import ServerNoAnswerError
from tests.helpers.jellyfin_server import _jelly_config, jelly, make_server  # noqa: F401 - fixtures


class TestListLibraries:
    def test_maps_virtual_folders(self, jelly):
        with patch.object(JellyfinServer, "_request") as req:
            response = MagicMock()
            response.json.return_value = [
                {
                    "Name": "Movies",
                    "ItemId": "1",
                    "Locations": ["/jf-media/Movies"],
                    "CollectionType": "movies",
                },
                {
                    "Name": "TV Shows",
                    "ItemId": "2",
                    "Locations": ["/jf-media/TV"],
                    "CollectionType": "tvshows",
                },
            ]
            response.raise_for_status.return_value = None
            req.return_value = response

            libs = jelly.list_libraries()

        assert [lib.name for lib in libs] == ["Movies", "TV Shows"]
        assert libs[0].kind == "movies"

    def test_preserves_existing_enabled_toggles(self):
        jelly = JellyfinServer(
            _jelly_config(
                libraries=[
                    Library(id="1", name="Movies", remote_paths=("/m",), enabled=False),
                ]
            )
        )

        with patch.object(JellyfinServer, "_request") as req:
            response = MagicMock()
            response.json.return_value = [
                {"Name": "Movies", "ItemId": "1", "Locations": ["/jf-media/Movies"]},
                {"Name": "TV Shows", "ItemId": "2", "Locations": ["/jf-media/TV"]},
            ]
            response.raise_for_status.return_value = None
            req.return_value = response

            libs = jelly.list_libraries()

        by_id = {lib.id: lib for lib in libs}
        assert by_id["1"].enabled is False
        assert by_id["2"].enabled is True


class TestListItems:
    def test_yields_movies_and_episodes(self, jelly):
        with patch.object(JellyfinServer, "_request") as req:
            response = MagicMock()
            response.json.return_value = {
                "Items": [
                    {"Id": "100", "Type": "Movie", "Name": "Test Movie", "Path": "/m/movie.mkv"},
                    {
                        "Id": "200",
                        "Type": "Episode",
                        "Name": "Pilot",
                        "SeriesName": "Test Show",
                        "ParentIndexNumber": 1,
                        "IndexNumber": 1,
                        "Path": "/m/show.mkv",
                    },
                ]
            }
            response.raise_for_status.return_value = None
            req.return_value = response

            items = list(jelly.list_items("lib-1"))

        assert len(items) == 2
        assert all(isinstance(i, MediaItem) for i in items)
        assert any("S01E01" in i.title for i in items)

    def test_a_movies_original_title_is_listed_when_it_differs(self, jelly):
        with patch.object(JellyfinServer, "_request") as req:
            response = MagicMock()
            response.json.return_value = {
                "Items": [
                    {
                        "Id": "1",
                        "Type": "Movie",
                        "Name": "Ms. President",
                        "OriginalTitle": "PREZIDENTKA",
                        "Path": "/m/a.mkv",
                    },
                    {"Id": "2", "Type": "Episode", "Name": "Pilot", "OriginalTitle": "Pilote", "Path": "/m/b.mkv"},
                    {"Id": "3", "Type": "Movie", "Name": "Same", "OriginalTitle": "same", "Path": "/m/c.mkv"},
                ]
            }
            response.raise_for_status.return_value = None
            req.return_value = response

            items = list(jelly.list_items("lib-1"))

        assert [i.original_title for i in items] == ["PREZIDENTKA", None, None]
        assert "OriginalTitle" in req.call_args.kwargs["params"]["Fields"]

    def test_yields_one_item_per_version_for_multi_version_item(self, jelly):
        """A merged
        item must fan out to one MediaItem per MediaSource, each carrying the
        per-version GUID (Jellyfin keys off-media trickplay on it ≥10.11.5)."""
        list_resp = MagicMock()
        list_resp.json.return_value = {
            "Items": [
                {
                    "Id": "9895",
                    "Type": "Movie",
                    "Name": "Multi",
                    "Path": "/m/Multi - 2160p.mkv",
                    "MediaSourceCount": 2,
                }
            ]
        }
        list_resp.raise_for_status.return_value = None
        sources_resp = MagicMock()
        sources_resp.json.return_value = {
            "Items": [
                {
                    "Id": "9895",
                    "MediaSources": [
                        {"Id": "9895", "Path": "/m/Multi - 2160p.mkv"},
                        {"Id": "afc0", "Path": "/m/Multi - 1080p.mkv"},
                    ],
                }
            ]
        }
        sources_resp.raise_for_status.return_value = None

        with patch.object(JellyfinServer, "_request") as req:
            req.side_effect = [list_resp, sources_resp]
            items = list(jelly.list_items("lib-1"))

        assert len(items) == 2
        by_path = {i.remote_path: i.id for i in items}
        assert by_path == {"/m/Multi - 2160p.mkv": "9895", "/m/Multi - 1080p.mkv": "afc0"}

    def test_multi_version_falls_back_to_primary_when_sources_fetch_raises(self, jelly):
        """Safety net: if the targeted MediaSources fetch errors (network blip),
        the item must NOT be dropped — we degrade to the primary's top-level
        (Id, Path) so the merged item still gets at least one preview."""
        list_resp = MagicMock()
        list_resp.json.return_value = {
            "Items": [
                {"Id": "9895", "Type": "Movie", "Name": "Multi", "Path": "/m/Multi - 2160p.mkv", "MediaSourceCount": 2}
            ]
        }
        list_resp.raise_for_status.return_value = None

        with patch.object(JellyfinServer, "_request") as req:
            req.side_effect = [list_resp, RuntimeError("sources fetch boom")]
            items = list(jelly.list_items("lib-1"))

        assert len(items) == 1, "must degrade to the primary, not drop the whole item"
        assert items[0].id == "9895"
        assert items[0].remote_path == "/m/Multi - 2160p.mkv"

    def test_multi_version_falls_back_to_primary_when_sources_empty(self, jelly):
        """Same fallback when the sources fetch succeeds but yields no usable
        paths (e.g. an item still being analysed): keep the primary, don't drop."""
        list_resp = MagicMock()
        list_resp.json.return_value = {
            "Items": [
                {"Id": "9895", "Type": "Movie", "Name": "Multi", "Path": "/m/Multi - 2160p.mkv", "MediaSourceCount": 2}
            ]
        }
        list_resp.raise_for_status.return_value = None
        empty_sources = MagicMock()
        empty_sources.json.return_value = {"Items": [{"Id": "9895", "MediaSources": []}]}
        empty_sources.raise_for_status.return_value = None

        with patch.object(JellyfinServer, "_request") as req:
            req.side_effect = [list_resp, empty_sources]
            items = list(jelly.list_items("lib-1"))

        assert len(items) == 1
        assert items[0].id == "9895"
        assert items[0].remote_path == "/m/Multi - 2160p.mkv"

    def test_pages_through_items_when_first_page_is_full(self, jelly):
        """A library larger than one page must be fetched in chunks.

        A single un-paginated ``GET /Items`` would silently drop everything past its limit, so ``list_items``
        pages with ``StartIndex`` and stops on a short page.
        """
        from media_preview_generator.servers._embyish import _LIST_ITEMS_PAGE_SIZE

        page1 = [
            {"Id": str(i), "Type": "Movie", "Name": f"Movie {i}", "Path": f"/m/{i}.mkv"}
            for i in range(_LIST_ITEMS_PAGE_SIZE)
        ]
        page2 = [
            {"Id": f"p2-{i}", "Type": "Movie", "Name": f"Movie p2-{i}", "Path": f"/m/p2-{i}.mkv"} for i in range(3)
        ]
        with patch.object(JellyfinServer, "_request") as req:
            resp1 = MagicMock()
            resp1.json.return_value = {"Items": page1, "TotalRecordCount": _LIST_ITEMS_PAGE_SIZE + 3}
            resp1.raise_for_status.return_value = None
            resp2 = MagicMock()
            resp2.json.return_value = {"Items": page2, "TotalRecordCount": _LIST_ITEMS_PAGE_SIZE + 3}
            resp2.raise_for_status.return_value = None
            req.side_effect = [resp1, resp2]

            items = list(jelly.list_items("lib-1"))

        assert req.call_count == 2, (
            f"Expected two paginated /Items calls, got {req.call_count}. "
            "If still 1, list_items is sending a single un-paginated request and silently capping."
        )
        first_params = req.call_args_list[0].kwargs.get("params", {})
        second_params = req.call_args_list[1].kwargs.get("params", {})
        assert first_params.get("StartIndex", 0) == 0
        assert second_params.get("StartIndex") == _LIST_ITEMS_PAGE_SIZE
        assert first_params.get("Limit") == _LIST_ITEMS_PAGE_SIZE
        assert second_params.get("Limit") == _LIST_ITEMS_PAGE_SIZE
        assert len(items) == _LIST_ITEMS_PAGE_SIZE + 3

    def test_stops_paginating_on_short_first_page(self, jelly):
        """Smaller-than-PAGE_SIZE library: one request, no second call."""
        from media_preview_generator.servers._embyish import _LIST_ITEMS_PAGE_SIZE

        items_payload = [{"Id": str(i), "Type": "Movie", "Name": f"Movie {i}", "Path": f"/m/{i}.mkv"} for i in range(5)]
        with patch.object(JellyfinServer, "_request") as req:
            resp = MagicMock()
            resp.json.return_value = {"Items": items_payload, "TotalRecordCount": 5}
            resp.raise_for_status.return_value = None
            req.return_value = resp

            items = list(jelly.list_items("lib-1"))

        assert req.call_count == 1
        assert len(items) == 5
        params = req.call_args.kwargs.get("params", {})
        assert params.get("Limit") == _LIST_ITEMS_PAGE_SIZE

    def test_a_first_page_that_cant_be_read_raises_once_its_attempts_are_used(self, jelly):
        """A library that couldn't be listed must never look like an empty one."""
        with (
            patch.object(JellyfinServer, "_request", side_effect=RuntimeError("server down")) as req,
            patch("media_preview_generator.servers._embyish.time.sleep") as mock_sleep,
        ):
            with pytest.raises(RuntimeError, match="server down"):
                list(jelly.list_items("lib-1"))
        assert req.call_count == mock_sleep.call_count + 1  # every attempt but the last backs off first

    def test_list_items_keeps_extended_timeout_on_retries(self, jelly):
        """A cold ``/Items`` query on a very large library outlasts the default request timeout, because Jellyfin
        walks the whole library before paging. Every attempt must carry the longer timeout, or a retry gives up
        where the first one would have waited.
        """
        import requests as _requests

        from media_preview_generator.servers._embyish import _LIST_ITEMS_MAX_ATTEMPTS, _LIST_ITEMS_TIMEOUT_S

        good_response = MagicMock()
        good_response.json.return_value = {"Items": [], "TotalRecordCount": 0}
        good_response.raise_for_status.return_value = None
        side_effect = [_requests.exceptions.ReadTimeout("blip")] * (_LIST_ITEMS_MAX_ATTEMPTS - 1) + [good_response]

        with (
            patch.object(JellyfinServer, "_request", side_effect=side_effect) as req,
            patch("media_preview_generator.servers._embyish.time.sleep"),
        ):
            list(jelly.list_items("lib-1"))

        assert req.call_count == _LIST_ITEMS_MAX_ATTEMPTS
        for i, req_call in enumerate(req.call_args_list, start=1):
            assert req_call.kwargs.get("timeout") == _LIST_ITEMS_TIMEOUT_S, (
                f"Attempt {i}/{_LIST_ITEMS_MAX_ATTEMPTS} dropped the extended timeout — "
                f"a transient that recovers on retry-2 would still hit the short timeout. "
                f"Got kwargs: {req_call.kwargs!r}"
            )

    def test_list_items_lists_collection_movies_not_their_boxset(self, jelly):
        """Without ``CollapseBoxSetItems=false`` Jellyfin answers a movies-library
        walk with one BoxSet per collection (Path inside its own config dir) in
        place of the collection's movies, which are then never scanned.
        """
        response = MagicMock()
        response.json.return_value = {"Items": [], "TotalRecordCount": 0}
        response.raise_for_status.return_value = None

        with patch.object(JellyfinServer, "_request", return_value=response) as req:
            list(jelly.list_items("lib-1"))

        assert req.call_args.kwargs["params"]["CollapseBoxSetItems"] == "false"

    def test_first_page_retries_on_transient_timeout_then_succeeds(self, jelly):
        """Jellyfin took >30s to respond on a
        118k-item Shows library, ``_request`` raised ``ReadTimeout``,
        and the existing first-page-fail path bailed silently. Same
        query ran in 0.2s minutes later — the failure was transient.

        ``list_items`` must retry with backoff before giving up.
        Without this, a 30-second blip on a busy Jellyfin server
        nukes the entire scan and the user sees "0 items processed,
        completed successfully" — exactly the symptom this test
        defends against.
        """
        import requests as _requests

        page_payload = [{"Id": str(i), "Type": "Movie", "Name": f"Movie {i}", "Path": f"/m/{i}.mkv"} for i in range(5)]
        good_response = MagicMock()
        good_response.json.return_value = {"Items": page_payload, "TotalRecordCount": 5}
        good_response.raise_for_status.return_value = None

        attempts: list[int] = []

        def _flaky(method, path, **kwargs):
            attempts.append(len(attempts) + 1)
            if len(attempts) < 3:
                raise _requests.exceptions.ReadTimeout("simulated transient timeout")
            return good_response

        from media_preview_generator.servers._embyish import _LIST_ITEMS_RETRY_BASE_WAIT_S

        with (
            patch.object(JellyfinServer, "_request", side_effect=_flaky),
            patch("media_preview_generator.servers._embyish.time.sleep") as mock_sleep,
        ):
            items = list(jelly.list_items("lib-1"))

        assert len(attempts) == 3, (
            f"Expected 3 attempts (fail, fail, succeed); got {len(attempts)}. "
            f"Without retry, a transient timeout fails the entire library scan and "
            f"the job UI silently reports 'completed' with zero items processed — "
            f"the symptom users saw."
        )
        assert len(items) == 5
        # Pin the backoff: two sleeps between three attempts, growing
        # exponentially from the configured base. A regression that
        # removes the sleep (retry-as-tight-CPU-spin) or flattens the
        # growth to a constant would slip past the attempt-count check.
        assert mock_sleep.call_count == 2, (
            f"Expected 2 sleeps between 3 attempts; got {mock_sleep.call_count}. "
            f"If sleep is bypassed the retries become a tight loop against the failing server."
        )
        wait_args = [call.args[0] for call in mock_sleep.call_args_list]
        assert wait_args == [_LIST_ITEMS_RETRY_BASE_WAIT_S, _LIST_ITEMS_RETRY_BASE_WAIT_S * 2], (
            f"Backoff must be exponential starting at _LIST_ITEMS_RETRY_BASE_WAIT_S; observed: {wait_args!r}"
        )

    def test_first_page_gives_up_after_max_retries(self, jelly):
        """When every attempt fails the listing raises, so the job names the library instead of passing it off as empty.

        The retry budget is pinned exactly, so a change to ``_LIST_ITEMS_MAX_ATTEMPTS`` has to be made here too.
        """
        import requests as _requests

        from media_preview_generator.servers._embyish import _LIST_ITEMS_MAX_ATTEMPTS

        attempts: list[int] = []

        def _always_fails(method, path, **kwargs):
            attempts.append(len(attempts) + 1)
            raise _requests.exceptions.ReadTimeout("simulated persistent timeout")

        with (
            patch.object(JellyfinServer, "_request", side_effect=_always_fails),
            patch("media_preview_generator.servers._embyish.time.sleep"),
        ):
            with pytest.raises(_requests.exceptions.ReadTimeout):
                list(jelly.list_items("lib-1"))

        assert len(attempts) == _LIST_ITEMS_MAX_ATTEMPTS, (
            f"Expected exactly _LIST_ITEMS_MAX_ATTEMPTS={_LIST_ITEMS_MAX_ATTEMPTS} attempts; "
            f"got {len(attempts)}. Pin the budget exactly so a silent inflation can't ship."
        )

    def test_mid_pagination_failure_raises_to_avoid_silent_truncation(self, jelly):
        """Transient failure on page N>0 must NOT silently report a
        partial library as complete. Pre-MED-fix, a successful page 1
        followed by a failed page 2 yielded only page 1's items and
        returned cleanly — the caller treated 1000 items of a >1000-item
        library as a complete enumeration. With the fix, ``list_items``
        re-raises so the caller's existing server-level ``try/except``
        in ``enumerate_items_for_servers`` turns the partial scan into
        a visible WARNING instead of a silent truncation. Items already
        yielded stay yielded — they're still valid work; the
        re-raise's job is to make the partial-completion **visible**."""
        from media_preview_generator.servers._embyish import _LIST_ITEMS_MAX_ATTEMPTS, _LIST_ITEMS_PAGE_SIZE

        page1 = [
            {"Id": str(i), "Type": "Movie", "Name": f"Movie {i}", "Path": f"/m/{i}.mkv"}
            for i in range(_LIST_ITEMS_PAGE_SIZE)
        ]
        with (
            patch.object(JellyfinServer, "_request") as req,
            patch("media_preview_generator.servers._embyish.time.sleep"),
        ):
            resp1 = MagicMock()
            resp1.json.return_value = {"Items": page1, "TotalRecordCount": _LIST_ITEMS_PAGE_SIZE + 50}
            resp1.raise_for_status.return_value = None
            # Page 1 succeeds; page 2 fails every retry attempt so the
            # exhausted-retries branch raises. ``_LIST_ITEMS_MAX_ATTEMPTS``
            # is the per-page retry budget.
            req.side_effect = [resp1] + [RuntimeError("transient 502 on page 2")] * _LIST_ITEMS_MAX_ATTEMPTS

            yielded: list = []
            with pytest.raises(RuntimeError, match="transient 502"):
                for item in jelly.list_items("lib-1"):
                    yielded.append(item)

        assert len(yielded) == _LIST_ITEMS_PAGE_SIZE, (
            "Items from successfully-fetched pages must reach the caller "
            "before the re-raise — they're real items that should still be "
            "processed; the re-raise only signals 'this library is incomplete'."
        )
        # 1 success on page 1 + N retries on page 2 before giving up.
        assert req.call_count == 1 + _LIST_ITEMS_MAX_ATTEMPTS


class TestResolveItemToRemotePath:
    def test_prefers_media_sources_path(self, jelly):
        """Verifies BOTH the parsed result AND the URL Jellyfin was queried at.

        Without the URL assertion, a regression that called the wrong endpoint
        (e.g. doubling the prefix to ``/Users/u/Items//Users/u/Items/42``, or
        flipping to the bare ``/Items/{id}`` shape that 400s on Jellyfin)
        would still pass — the mock returns the canned payload regardless.
        Mirrors the assertion pattern in
        ``test_servers_emby.py::test_per_user_endpoint_when_user_id_present``.
        """
        with patch.object(JellyfinServer, "_request") as req:
            response = MagicMock()
            response.json.return_value = {
                "Path": "/top.mkv",
                "MediaSources": [{"Path": "/media-source.mkv"}],
            }
            response.raise_for_status.return_value = None
            req.return_value = response

            assert jelly.resolve_item_to_remote_path("42") == "/media-source.mkv"

            # Default auth fixture has user_id="u" so the per-user endpoint must be used.
            call_args = req.call_args
            assert call_args.args[0] == "GET", call_args
            assert call_args.args[1] == "/Users/u/Items/42", (
                f"Jellyfin item lookup hit the wrong URL: {call_args.args[1]!r}. "
                "Expected /Users/u/Items/42 — bare /Items/{id} returns 400 on Jellyfin."
            )

    def test_resolve_paths_returns_one_entry_per_media_source(self, jelly):
        """resolve_item_to_remote_paths fans a merged Jellyfin item out to one
        (sourceId, path) per MediaSource — so a native webhook previews every
        version, each keyed by its own per-version GUID for off-media."""
        with patch.object(JellyfinServer, "_request") as req:
            response = MagicMock()
            response.json.return_value = {
                "Items": [
                    {
                        "Id": "9895",
                        "MediaSources": [
                            {"Id": "9895", "Path": "/m/Multi - 2160p.mkv"},
                            {"Id": "afc0", "Path": "/m/Multi - 1080p.mkv"},
                        ],
                    }
                ]
            }
            response.raise_for_status.return_value = None
            req.return_value = response

            result = jelly.resolve_item_to_remote_paths("9895")

        assert result == [("9895", "/m/Multi - 2160p.mkv"), ("afc0", "/m/Multi - 1080p.mkv")]

    def test_falls_back_to_plural_items_endpoint_when_no_user_id(self):
        """Without user_id (api_key auth), the universal /Items?Ids= endpoint is used."""
        config = _jelly_config(auth={"method": "api_key", "api_key": "k"})
        jelly_no_user = JellyfinServer(config)
        with patch.object(JellyfinServer, "_request") as req:
            response = MagicMock()
            response.json.return_value = {"Items": [{"Path": "/found.mkv"}]}
            response.raise_for_status.return_value = None
            req.return_value = response

            assert jelly_no_user.resolve_item_to_remote_path("99") == "/found.mkv"

            call_args = req.call_args
            assert call_args.args[0] == "GET"
            assert call_args.args[1] == "/Items", (
                f"Jellyfin item lookup hit the wrong URL: {call_args.args[1]!r}. "
                "Expected /Items (plural) when user_id is unknown."
            )
            # And the params carry the id — otherwise we'd get the whole library.
            assert call_args.kwargs.get("params", {}).get("Ids") == "99"


class TestResolveRemotePathToItemIdViaPlugin:
    """Jellyfin override that prefers the Media Preview Bridge plugin's
    ``/MediaPreviewBridge/ResolvePath`` (single indexed-column lookup,
    ~1 ms) over the public ``/Items?searchTerm=…`` API (full-text
    title index that drops 4K/HDR/DV tokens, plus ~30 s Pass-2 walk
    when Pass 1 misses).
    """

    def test_uses_plugin_resolve_path_when_installed(self, jelly):
        plugin_resp = MagicMock(status_code=200)
        plugin_resp.json.return_value = {"itemId": "abc-123", "name": "Inception", "type": "Movie"}
        with patch.object(JellyfinServer, "_request", return_value=plugin_resp) as req:
            got = jelly._uncached_resolve_remote_path_to_item_id("/data/movies/inception.mkv")
            assert got == "abc-123"
            # Exactly ONE network call — the plugin endpoint, not the
            # legacy two-pass searchTerm path.
            assert req.call_count == 1
            args, kwargs = req.call_args
            assert args == ("GET", "/MediaPreviewBridge/ResolvePath")
            assert kwargs["params"]["path"] == "/data/movies/inception.mkv"

    @pytest.mark.parametrize(
        "plugin_answer",
        [
            pytest.param(MagicMock(status_code=404), id="404"),
            pytest.param(MagicMock(status_code=500), id="500"),
            pytest.param(MagicMock(status_code=200, json=MagicMock(return_value={"itemId": ""})), id="empty-item-id"),
            pytest.param(MagicMock(status_code=200, json=MagicMock(side_effect=ValueError("no"))), id="bad-json"),
            pytest.param(RuntimeError("malformed plugin response"), id="raises"),
        ],
    )
    @pytest.mark.parametrize("indexed", [True, False], ids=["public-hit", "public-miss"])
    def test_falls_back_to_the_public_api_when_the_plugin_gives_no_id(self, jelly, plugin_answer, indexed):
        rows = [{"Id": "public-1", "Path": "/x.mkv"}] if indexed else []
        public = MagicMock(json=MagicMock(return_value={"Items": rows}))
        with patch.object(JellyfinServer, "_request", side_effect=[plugin_answer, public, public]) as req:
            got = jelly._uncached_resolve_remote_path_to_item_id("/x.mkv")

        assert got == ("public-1" if indexed else None)
        # A hit ends at the search; a miss also walks the listing.
        assert [c.args for c in req.call_args_list] == [("GET", "/MediaPreviewBridge/ResolvePath")] + [
            ("GET", "/Items")
        ] * (1 if indexed else 2)

    @pytest.mark.parametrize(
        "transport_exc",
        [
            requests.exceptions.Timeout("plugin call timed out after 30s"),
            requests.exceptions.ConnectTimeout("connect timeout"),
            requests.exceptions.ReadTimeout("read timeout"),
            requests.exceptions.ConnectionError("connection refused / broken pipe"),
        ],
        ids=["Timeout", "ConnectTimeout", "ReadTimeout", "ConnectionError"],
    )
    def test_skips_base_fallback_when_plugin_times_out(self, jelly, transport_exc):
        """A transport-level failure means Jellyfin is unreachable or overloaded (a library scan, say). The public
        search would hit the same server and cost a second timeout, so only the plugin request is sent; the
        slow-backoff retry queue picks the file up later.
        """
        with patch.object(JellyfinServer, "_request", side_effect=[transport_exc]) as req:
            with pytest.raises(ServerNoAnswerError):
                jelly._uncached_resolve_remote_path_to_item_id("/x.mkv")
            # Exactly ONE _request — the plugin probe. Base resolver
            # MUST NOT fire (would be req.call_count >= 3).
            assert req.call_count == 1, (
                f"On transport-level plugin failure, base fallback MUST be skipped to avoid "
                f"a second 30s timeout against the same overloaded server. Got "
                f"{req.call_count} requests: {[c.args for c in req.call_args_list]!r}"
            )
            assert req.call_args_list[0].args == ("GET", "/MediaPreviewBridge/ResolvePath")


class TestResolveWithMarkersLibraryScope:
    """Intro & Credits passes the libraries holding the file. Jellyfin resolves by exact path, so a library with
    previews off is found all the same."""

    PATH = "/tv/Show/Season 01/Show S01E01.mkv"

    def test_found_in_a_library_with_previews_off(self):
        server = JellyfinServer(_jelly_config(libraries=[Library("2", "TV Shows", ("/tv",), enabled=False)]))
        plugin_resp = MagicMock(status_code=200)
        plugin_resp.json.return_value = {"itemId": "abc123"}
        with patch.object(JellyfinServer, "_request", return_value=plugin_resp) as req:
            assert server.resolve_remote_path_to_item_id(self.PATH, library_ids=["2"]) == "abc123"
        assert req.call_args.args == ("GET", "/MediaPreviewBridge/ResolvePath")
        assert req.call_args.kwargs["params"] == {"path": self.PATH}

    def test_one_lookup_answers_every_library_scope(self, jelly):
        """The lookup goes by path alone, so an answer found under one scope holds for the others."""
        with patch.object(JellyfinServer, "_uncached_resolve_remote_path_to_item_id", return_value="abc") as uncached:
            assert jelly._resolve_one_path(self.PATH, library_ids=["2"]) == "abc"
            assert jelly._resolve_one_path(self.PATH) == "abc"
            assert jelly._resolve_one_path(self.PATH, library_ids=["1"]) == "abc"
        uncached.assert_called_once_with(self.PATH)


class TestResolveOnePathCacheSemantics:
    """``_resolve_one_path`` caches found ids for a while and never caches a miss.

    A retry runs against the same server object as the first attempt. A cached miss would hide an item Jellyfin has
    indexed since, until the entry expired.
    """

    def test_negative_result_is_not_cached(self, jelly):
        path = "/disk2/Movies/Foo (2024)/Foo (2024).mkv"
        with patch.object(JellyfinServer, "_uncached_resolve_remote_path_to_item_id") as uncached:
            uncached.return_value = None

            assert jelly._resolve_one_path(path) is None
            assert jelly._resolve_one_path(path) is None

            # If the cache had absorbed the first ``None``, the second
            # call would short-circuit and ``_uncached`` would only run
            # once. Two calls proves the lookup re-runs.
            assert uncached.call_count == 2, (
                f"Negative result was cached — retry chains would short-circuit on stale ``None`` "
                f"for the full TTL (see TestResolveOnePathCacheSemantics docstring). Expected "
                f"two ``_uncached`` invocations on back-to-back miss-then-miss, got "
                f"{uncached.call_count}."
            )
            # Pin the forwarded kwarg the SUT controls — a future
            # refactor that normalised or stripped the path before
            # forwarding would leave call_count untouched but break
            # the cache key contract.
            assert uncached.call_args_list[0].args == (path,)
            assert uncached.call_args_list[1].args == (path,)

    def test_retry_chain_pattern_negative_then_positive_returns_positive(self, jelly):
        """The first lookup misses while Jellyfin is still scanning; a retry on the same server object must ask
        again and get the id.
        """
        path = "/disk2/Movies/Film (2006)/Film (2006).mkv"
        with patch.object(JellyfinServer, "_uncached_resolve_remote_path_to_item_id") as uncached:
            uncached.side_effect = [None, "ecaae1ad830f417baa6c521237e86a64"]

            first = jelly._resolve_one_path(path)
            second = jelly._resolve_one_path(path)

            assert first is None
            assert second == "ecaae1ad830f417baa6c521237e86a64", (
                "Retry attempt re-queried a server that has now indexed the file but the "
                "wrapper returned a stale cached ``None``. The negative result from the "
                "originating dispatch must not survive in the cache."
            )
            assert uncached.call_count == 2
            # Both invocations must forward the exact ``server_view_path``;
            # a regression that transformed the path between calls would
            # silently change the cache key.
            assert uncached.call_args_list[0].args == (path,)
            assert uncached.call_args_list[1].args == (path,)

    def test_positive_result_is_cached_within_ttl(self, jelly):
        """A full-library scan asks about the same path more than once; a found id is kept."""
        path = "/disk2/Movies/Foo (2024)/Foo (2024).mkv"
        with patch.object(JellyfinServer, "_uncached_resolve_remote_path_to_item_id") as uncached:
            uncached.return_value = "item-42"

            assert jelly._resolve_one_path(path) == "item-42"
            assert jelly._resolve_one_path(path) == "item-42"

            assert uncached.call_count == 1, (
                f"Positive result was NOT cached — full-library scans would re-pay the lookup "
                f"cost on every duplicate path within the TTL window. Expected one ``_uncached`` "
                f"invocation on back-to-back hits, got {uncached.call_count}."
            )

    def test_positive_result_is_looked_up_again_once_the_ttl_has_passed(self, jelly):
        """A replaced file gets a new item id; a kept answer must not outlive the TTL."""
        from media_preview_generator.servers import _embyish

        path = "/disk2/Movies/Foo (2024)/Foo (2024).mkv"
        clock = [1000.0]
        with (
            patch.object(JellyfinServer, "_uncached_resolve_remote_path_to_item_id", side_effect=["old-id", "new-id"]),
            patch.object(_embyish, "time", MagicMock(monotonic=lambda: clock[0])),
        ):
            assert jelly._resolve_one_path(path) == "old-id"
            clock[0] += _embyish._REVERSE_LOOKUP_TTL_S - 1
            assert jelly._resolve_one_path(path) == "old-id"
            clock[0] += 1
            assert jelly._resolve_one_path(path) == "new-id"


class TestPathMappedItemResolution:
    """Off-media trickplay REQUIRES the item id; on path-mapped Jellyfin the
    dispatcher passes the LOCAL canonical path, so the lookup must also ask the
    plugin's FindByPath for the path in Jellyfin's own space."""

    @staticmethod
    def _lookup(mappings: list[dict], path: str, indexed: str, *, libraries: list[str]) -> tuple[str | None, list]:
        """Look ``path`` up on a server that holds ``indexed``; returns the id and every path the plugin was asked."""
        cfg = _jelly_config()
        cfg.path_mappings = mappings
        cfg.libraries = [Library(id="l", name="Films", remote_paths=tuple(libraries), enabled=True)]
        queried: list[str] = []

        def request(_method: str, url: str, **kwargs: object) -> MagicMock:
            asked = (kwargs.get("params") or {}).get("path")
            assert url == "/MediaPreviewBridge/ResolvePath", url
            queried.append(asked)
            if asked == indexed:
                return MagicMock(status_code=200, json=MagicMock(return_value={"itemId": "found"}))
            return MagicMock(status_code=404, json=MagicMock(return_value={"error": "no item at this path"}))

        jelly = JellyfinServer(cfg)
        with patch.object(JellyfinServer, "_request", side_effect=request):
            return jelly.resolve_remote_path_to_item_id(path), queried

    def test_the_path_jellyfin_indexed_is_asked_for_a_local_path(self):
        mappings = [{"remote_prefix": "/jf-media", "local_prefix": "/mnt/media"}]

        item_id, queried = self._lookup(
            mappings, "/mnt/media/Movies/Foo.mkv", "/jf-media/Movies/Foo.mkv", libraries=["/jf-media/Movies"]
        )

        assert item_id == "found"
        assert queried == ["/jf-media/Movies/Foo.mkv"]

    def test_a_file_jellyfin_does_not_have_yet_is_asked_for_once_per_path(self):
        mappings = [{"remote_prefix": "/data/media", "local_prefix": "/data"}]

        item_id, queried = self._lookup(mappings, "/data/movies/x.mkv", "not indexed", libraries=["/data/media"])

        assert item_id is None
        assert queried == ["/data/media/movies/x.mkv", "/data/movies/x.mkv"]

    def test_chained_mappings_never_reach_another_files_path(self):
        mappings = [
            {"remote_prefix": "/media", "local_prefix": "/data"},
            {"remote_prefix": "/mnt", "local_prefix": "/media"},
        ]

        item_id, queried = self._lookup(
            mappings, "/data/movies/x.mkv", "/mnt/movies/x.mkv", libraries=["/media/movies", "/mnt/movies"]
        )

        assert item_id is None
        assert "/mnt/movies/x.mkv" not in queried


@pytest.mark.parametrize(
    ("user_id", "expected_path", "expected_params"),
    [
        (None, "/Items", {"Ids": "../../System/Configuration?x=", "Fields": "Path,MediaSources"}),
        ("u1", "/Users/u1/Items/..%2F..%2FSystem%2FConfiguration%3Fx%3D", {"Fields": "Path,MediaSources"}),
    ],
)
def test_item_lookup_quotes_the_item_id_in_the_url_path(make_server, user_id, expected_path, expected_params):
    # An item id from an API caller must never change which Jellyfin endpoint the app's credentials reach.
    server = make_server(user_id=user_id)
    resp = MagicMock(status_code=200)
    resp.json.return_value = {"Items": [{"Path": "/m.mkv"}]} if user_id is None else {"Path": "/m.mkv"}
    server._request = MagicMock(return_value=resp)
    assert server.resolve_item_to_remote_path("../../System/Configuration?x=") == "/m.mkv"
    server._request.assert_called_once_with("GET", expected_path, params=expected_params)


@pytest.mark.parametrize(
    ("display_order", "index_end", "expected_order", "expected_multi"),
    [
        ("Aired", None, "Aired", False),
        ("DVD", 2, "DVD", False),
        ("", 3, None, True),
        (None, 2, None, False),
    ],
)
def test_get_external_ids_reports_episode_tvdb_display_order_and_multi_episode(
    make_server, display_order, index_end, expected_order, expected_multi
):
    server = make_server()
    episode = {
        "Type": "Episode",
        "ParentIndexNumber": 1,
        "IndexNumber": 2,
        "SeriesId": "s",
        "ProviderIds": {"Tvdb": "9001"},
    }
    if index_end is not None:
        episode["IndexNumberEnd"] = index_end
    series = {"Type": "Series", "ProviderIds": {"Tvdb": "275274"}}
    if display_order is not None:
        series["DisplayOrder"] = display_order
    server._fetch_item_fields = MagicMock(side_effect=[episode, series])
    out = server.get_external_ids("e")
    assert (out["episode_tvdb"], out["episode_order"], out["multi_episode"], out["tvdb"]) == (
        "9001",
        expected_order,
        expected_multi,
        "275274",
    )
