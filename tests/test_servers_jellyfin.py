"""Tests for the Jellyfin server client.

Covers the same MediaServer surface as the Emby tests but with Jellyfin's
particularities (Quick Connect-derived auth shape, NotificationType
webhook payload, ``/Items/{id}/Refresh`` instead of
``/Library/Media/Updated``).
"""

from __future__ import annotations

import copy
import json
import os
from unittest.mock import MagicMock, patch

import pytest
import requests

from media_preview_generator.output import BifBundle, JellyfinTrickplayAdapter
from media_preview_generator.servers import (
    JellyfinServer,
    Library,
    MediaItem,
    ServerConfig,
    ServerType,
    WebhookEvent,
)

_DEFAULT_AUTH = {"method": "quick_connect", "access_token": "tok", "user_id": "u"}
_SENTINEL = object()


def _jelly_config(
    *,
    server_id: str = "jelly-1",
    name: str = "Test Jellyfin",
    auth=_SENTINEL,
    libraries: list[Library] | None = None,
    url: str = "http://jellyfin:8096",
    output: dict | None = None,
    markers: dict | None = None,
) -> ServerConfig:
    if auth is _SENTINEL:
        auth = dict(_DEFAULT_AUTH)
    return ServerConfig(
        id=server_id,
        type=ServerType.JELLYFIN,
        name=name,
        enabled=True,
        url=url,
        auth=auth,
        libraries=libraries or [],
        output=output or {},
        markers=markers or {},
    )


@pytest.fixture
def jelly():
    return JellyfinServer(_jelly_config())


@pytest.fixture
def make_server():
    """Build a :class:`JellyfinServer` with an explicit ``token``/``user_id`` auth shape.

    ``user_id=None`` exercises the ``/Items?Ids=`` fallback path; a truthy
    ``user_id`` exercises the per-user ``/Users/{id}/Items/{id}`` endpoint.
    """

    def _make(*, user_id=None):
        return JellyfinServer(_jelly_config(auth={"token": "t", "user_id": user_id}))

    return _make


class TestTokenExtraction:
    def test_quick_connect_token(self):
        s = JellyfinServer(_jelly_config(auth={"method": "quick_connect", "access_token": "qc"}))
        assert s._token() == "qc"

    def test_password_flow_token(self):
        s = JellyfinServer(_jelly_config(auth={"method": "password", "access_token": "pw", "user_id": "u"}))
        assert s._token() == "pw"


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
        """Jellyfin side of the Emby/Jellyfin #268 multi-version fix: a merged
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

    def test_first_page_failure_swallowed_and_library_skipped(self, jelly):
        """An exception on the FIRST request is a whole-library outage:
        log a warning, yield nothing, return cleanly. Matches the
        pre-pagination behaviour ``_shared.py:list_canonical_paths``
        already handles by ``continue``-ing to the next library."""
        with (
            patch.object(JellyfinServer, "_request", side_effect=RuntimeError("server down")) as req,
            patch("media_preview_generator.servers._embyish.time.sleep") as mock_sleep,
        ):
            items = list(jelly.list_items("lib-1"))
        assert items == []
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
        """If every attempt fails, the existing first-page contract still
        applies — log a warning, yield no items, return cleanly. The
        caller in ``_shared.py:list_canonical_paths`` treats this as a
        whole-library outage and skips to the next library; the
        job-status propagation fix surfaces it as an amber warning
        badge at the job level.

        Pins the retry budget EXACTLY (not ``>= 3``) so a future
        ``_LIST_ITEMS_MAX_ATTEMPTS = 50`` change has to update this
        test explicitly. Bug-blind would let a silent budget
        inflation ship.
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
            items = list(jelly.list_items("lib-1"))

        assert items == []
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
        in ``_enumerate_items_for_servers`` turns the partial scan into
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
            got = jelly._uncached_resolve_remote_path_to_item_id("/x.mkv")
            assert got is None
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


class TestTriggerRefresh:
    def test_calls_plugin_bridge_then_per_item_refresh_when_id_known(self, jelly):
        # Two requests fire when an item_id is supplied: the Media Preview
        # Bridge plugin endpoint (HTTP 204 = trickplay registered, no
        # ffmpeg, no flag flip), then the standard /Items/{id}/Refresh.
        plugin_resp = MagicMock(status_code=204, text="")
        refresh_resp = MagicMock()
        refresh_resp.raise_for_status.return_value = None

        with patch.object(JellyfinServer, "_request", side_effect=[plugin_resp, refresh_resp]) as req:
            jelly.trigger_refresh(item_id="42", remote_path=None)

            assert req.call_count == 2
            assert req.call_args_list[0].args == ("POST", "/MediaPreviewBridge/Trickplay/42")
            assert req.call_args_list[1].args == ("POST", "/Items/42/Refresh")

    def test_item_ids_are_quoted_into_both_urls(self, jelly):
        # Ids arrive from webhook payloads: "../" or "?" must not reach another Jellyfin route.
        plugin_resp = MagicMock(status_code=204, text="")
        refresh_resp = MagicMock()
        refresh_resp.raise_for_status.return_value = None

        with patch.object(JellyfinServer, "_request", side_effect=[plugin_resp, refresh_resp]) as req:
            jelly.trigger_refresh(item_id="../System/Restart?x=", remote_path=None)

        assert [c.args for c in req.call_args_list] == [
            ("POST", "/MediaPreviewBridge/Trickplay/..%2FSystem%2FRestart%3Fx%3D"),
            ("POST", "/Items/..%2FSystem%2FRestart%3Fx%3D/Refresh"),
        ]

    def test_plugin_registration_uses_adapter_width_and_interval_not_hardcoded_defaults(self):
        """The plugin checks that ``<basename>.trickplay/<width> - 10x10/`` exists before it registers the row, so
        a width or interval other than the adapter's means a 404 and no previews until the next 3 AM scan.
        """
        custom_jelly = JellyfinServer(
            _jelly_config(),
        )
        # Inject non-default output settings on the wrapped config so
        # the plugin call has to read them, not fall back to defaults.
        custom_jelly._config.output = {"adapter": "jellyfin_trickplay", "width": 480, "frame_interval": 5}

        plugin_resp = MagicMock(status_code=204, text="")
        refresh_resp = MagicMock()
        refresh_resp.raise_for_status.return_value = None

        with patch.object(JellyfinServer, "_request", side_effect=[plugin_resp, refresh_resp]) as req:
            custom_jelly.trigger_refresh(item_id="42", remote_path=None)

        # The plugin call's params must reflect the adapter's actual
        # configured values (width=480, interval=5s → 5000 ms), not the defaults.
        plugin_call = req.call_args_list[0]
        params = plugin_call.kwargs.get("params") or {}
        assert params.get("width") == 480, (
            f"Plugin width must mirror server_config.output.width (480); got {params!r}. "
            "Any other width is a silent 404, and registration waits for the next 3 AM scan."
        )
        assert params.get("intervalMs") == 5000, (
            f"Plugin intervalMs must equal frame_interval * 1000 (5*1000=5000); got {params!r}."
        )
        # save_with_media unset → media-adjacent (the historical default).
        assert params.get("saveWithMedia") == "true", (
            f"saveWithMedia must mirror the adapter's storage mode; got {params!r}."
        )

    def test_plugin_registration_passes_save_with_media_false_for_off_media(self):
        """Off-media publishes must send ``saveWithMedia=false``: the plugin defaults to true, looks beside the
        video where off-media never writes, answers 404, and the previews wait for the next scheduled scan.
        """
        off_jelly = JellyfinServer(_jelly_config())
        off_jelly._config.output = {"adapter": "jellyfin_trickplay", "save_with_media": False, "width": 320}

        plugin_resp = MagicMock(status_code=204, text="")
        refresh_resp = MagicMock()
        refresh_resp.raise_for_status.return_value = None

        with patch.object(JellyfinServer, "_request", side_effect=[plugin_resp, refresh_resp]) as req:
            off_jelly.trigger_refresh(item_id="42", remote_path=None)

        params = req.call_args_list[0].kwargs.get("params") or {}
        assert params.get("saveWithMedia") == "false", (
            f"off-media (save_with_media=False) must send saveWithMedia=false to the plugin; got {params!r}"
        )

    def test_plugin_registration_falls_back_to_safe_defaults_when_output_missing(self):
        """Belt-and-braces — when ``server_config.output`` is empty
        (older configs, mid-migration), the plugin call still uses
        sensible defaults (width=320, intervalMs=10000) rather than
        raising. The 320/10000 case is the dominant default shape in
        production today, so a user who hasn't touched their settings
        keeps working unchanged.
        """
        bare_jelly = JellyfinServer(_jelly_config())
        bare_jelly._config.output = {}  # no width / frame_interval

        plugin_resp = MagicMock(status_code=204, text="")
        refresh_resp = MagicMock()
        refresh_resp.raise_for_status.return_value = None

        with patch.object(JellyfinServer, "_request", side_effect=[plugin_resp, refresh_resp]) as req:
            bare_jelly.trigger_refresh(item_id="42", remote_path=None)

        params = req.call_args_list[0].kwargs.get("params") or {}
        assert params.get("width") == 320
        assert params.get("intervalMs") == 10000
        assert params.get("saveWithMedia") == "true"  # empty output → media-adjacent default

    def test_continues_to_per_item_refresh_when_plugin_not_installed(self, jelly):
        # Plugin returns 404 (not installed) — log and continue to the
        # standard refresh so the call chain still fires.
        plugin_resp = MagicMock(status_code=404, text="not found")
        refresh_resp = MagicMock()
        refresh_resp.raise_for_status.return_value = None

        with patch.object(JellyfinServer, "_request", side_effect=[plugin_resp, refresh_resp]) as req:
            jelly.trigger_refresh(item_id="42", remote_path=None)

            assert req.call_count == 2
            assert req.call_args_list[1].args == ("POST", "/Items/42/Refresh")

    def test_path_based_nudge_when_no_item_id(self, jelly):
        # With a remote_path but no item_id we use Jellyfin's
        # path-based scan-nudge (/Library/Media/Updated, same shape
        # as Emby's). Per-file, no global library scan.
        with patch.object(JellyfinServer, "_request") as req:
            response = MagicMock()
            response.raise_for_status.return_value = None
            req.return_value = response

            jelly.trigger_refresh(item_id=None, remote_path="/some/path.mkv")

            req.assert_called_once_with(
                "POST",
                "/Library/Media/Updated",
                json_body={"Updates": [{"Path": "/some/path.mkv", "UpdateType": "Created"}]},
            )

    def test_no_path_or_id_is_a_noop(self, jelly):
        # With nothing to refresh, no call is made: a full /Library/Refresh would be an expensive guess.
        with patch.object(JellyfinServer, "_request") as req:
            jelly.trigger_refresh(item_id=None, remote_path=None)
            req.assert_not_called()

    @staticmethod
    def _failing_path_nudge(full_refresh):
        """``_request`` stand-in: the per-path nudge always fails; ``full_refresh()`` answers /Library/Refresh."""

        def side_effect(method, endpoint, *args, **kwargs):
            if endpoint == "/Library/Media/Updated":
                raise RuntimeError("path nudge failed")
            return full_refresh()

        return side_effect

    @staticmethod
    def _full_refreshes(req) -> int:
        return len([c for c in req.call_args_list if c.args == ("POST", "/Library/Refresh")])

    def test_full_refresh_cooldown_outlives_the_server_object(self):
        """Server objects are rebuilt for every job, so a season pack's jobs each hold a new one."""
        ok = MagicMock(raise_for_status=MagicMock(return_value=None))

        with patch.object(JellyfinServer, "_request", side_effect=self._failing_path_nudge(lambda: ok)) as req:
            for _job in range(3):
                JellyfinServer(_jelly_config()).trigger_refresh(item_id=None, remote_path="/some/path.mkv")

            assert self._full_refreshes(req) == 1

    @pytest.mark.parametrize("failure", ["request_raises", "http_error_status"])
    def test_full_refresh_that_fails_does_not_start_the_cooldown(self, failure):
        ok = MagicMock(raise_for_status=MagicMock(return_value=None))
        refused = MagicMock(raise_for_status=MagicMock(side_effect=requests.HTTPError("503")))
        answers: list = [requests.ConnectionError("down") if failure == "request_raises" else refused, ok, ok]

        def full_refresh():
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        with patch.object(JellyfinServer, "_request", side_effect=self._failing_path_nudge(full_refresh)) as req:
            for _job in range(3):
                JellyfinServer(_jelly_config()).trigger_refresh(item_id=None, remote_path="/some/path.mkv")

            # The failed one, then the one that got through; the third is inside that one's cooldown.
            assert self._full_refreshes(req) == 2

    def test_full_refresh_that_fails_after_its_cooldown_leaves_a_newer_ones_cooldown_alone(self):
        from media_preview_generator.servers import jellyfin as jellyfin_module

        ok = MagicMock(raise_for_status=MagicMock(return_value=None))
        now = [1000.0]
        answers: list = ["outlives its cooldown, then fails", ok, ok]

        def trigger():
            JellyfinServer(_jelly_config()).trigger_refresh(item_id=None, remote_path="/some/path.mkv")

        def full_refresh():
            answer = answers.pop(0)
            if answer is ok:
                return ok
            # While this request is still out its cooldown ends, and another caller's refresh gets through.
            now[0] += jellyfin_module._JELLYFIN_FULL_REFRESH_COOLDOWN_S + 1
            trigger()
            raise requests.ConnectionError("timed out")

        with (
            patch.object(JellyfinServer, "_request", side_effect=self._failing_path_nudge(full_refresh)) as req,
            patch.object(jellyfin_module, "_monotonic", side_effect=lambda: now[0]),
        ):
            trigger()
            now[0] += 1
            trigger()

            # The one that failed and the newer one; the third is inside the newer one's cooldown.
            assert self._full_refreshes(req) == 2

    def test_full_refresh_cooldown_is_per_server(self):
        ok = MagicMock(raise_for_status=MagicMock(return_value=None))

        with patch.object(JellyfinServer, "_request", side_effect=self._failing_path_nudge(lambda: ok)) as req:
            for url in ("http://jelly-a:8096", "http://jelly-b:8096", "http://jelly-a:8096/"):
                JellyfinServer(_jelly_config(url=url)).trigger_refresh(item_id=None, remote_path="/some/path.mkv")

            assert self._full_refreshes(req) == 2

    def test_full_refresh_is_sent_again_once_the_cooldown_has_passed(self):
        from media_preview_generator.servers import jellyfin as jellyfin_module

        ok = MagicMock(raise_for_status=MagicMock(return_value=None))
        cooldown = jellyfin_module._JELLYFIN_FULL_REFRESH_COOLDOWN_S
        clock = iter([1000.0, 1000.0 + cooldown - 1, 1000.0 + cooldown])

        with (
            patch.object(JellyfinServer, "_request", side_effect=self._failing_path_nudge(lambda: ok)) as req,
            patch.object(jellyfin_module, "_monotonic", side_effect=lambda: next(clock)),
        ):
            sent = []
            for _job in range(3):
                JellyfinServer(_jelly_config()).trigger_refresh(item_id=None, remote_path="/some/path.mkv")
                sent.append(self._full_refreshes(req))

            assert sent == [1, 1, 2]

    def test_path_nudge_failure_falls_back_to_full_refresh(self, jelly):
        # Path-based nudge raises (e.g. older Jellyfin without the
        # endpoint, or Jellyfin returns 5xx) — fall back to the
        # rate-limited full refresh so the SKIPPED_NOT_IN_LIBRARY
        # retry path still gets *some* scan triggered.
        path_exc = RuntimeError("path nudge failed")
        full_resp = MagicMock(raise_for_status=MagicMock(return_value=None))
        responses = [path_exc, full_resp]

        def side_effect(*args, **kwargs):
            value = responses.pop(0)
            if isinstance(value, Exception):
                raise value
            return value

        with patch.object(JellyfinServer, "_request", side_effect=side_effect) as req:
            jelly.trigger_refresh(item_id=None, remote_path="/some/path.mkv")

            assert req.call_count == 2
            assert req.call_args_list[0].args == (
                "POST",
                "/Library/Media/Updated",
            )
            assert req.call_args_list[1].args == ("POST", "/Library/Refresh")

    def test_falls_back_to_library_refresh_when_per_item_fails(self, jelly):
        # Plugin call + per-item refresh both raise → full library
        # refresh fires as last-resort best-effort.
        plugin_exc = RuntimeError("plugin 404")
        refresh_exc = RuntimeError("refresh 404")
        library_resp = MagicMock(raise_for_status=MagicMock(return_value=None))
        responses = [plugin_exc, refresh_exc, library_resp]

        def side_effect(*args, **kwargs):
            value = responses.pop(0)
            if isinstance(value, Exception):
                raise value
            return value

        with patch.object(JellyfinServer, "_request", side_effect=side_effect) as req:
            jelly.trigger_refresh(item_id="42", remote_path=None)

            assert req.call_count == 3
            assert req.call_args_list[0].args == ("POST", "/MediaPreviewBridge/Trickplay/42")
            assert req.call_args_list[1].args == ("POST", "/Items/42/Refresh")
            assert req.call_args_list[2].args == ("POST", "/Library/Refresh")


class TestRefreshIfFileChanged:
    """Jellyfin deletes an item's trickplay on its first refresh after the file changes; the plugin runs it first."""

    PATH = "/media/Movies/Foo (2024)/Foo (2024).mkv"

    def test_asks_the_plugin_with_the_quoted_id_and_a_long_timeout(self, jelly):
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"refreshed": False}
        with patch.object(JellyfinServer, "_request", return_value=resp) as req:
            jelly.refresh_if_file_changed("../System/Restart?x=", self.PATH)

        req.assert_called_once()
        assert req.call_args.args == ("POST", "/MediaPreviewBridge/RefreshIfChanged/..%2FSystem%2FRestart%3Fx%3D")
        assert req.call_args.kwargs["timeout"] >= 60

    def test_logs_when_jellyfin_re_read_the_file(self, jelly, loguru_caplog):
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"refreshed": True}
        with patch.object(JellyfinServer, "_request", return_value=resp):
            jelly.refresh_if_file_changed("42", self.PATH)

        infos = [r.getMessage() for r in loguru_caplog.records if r.levelname == "INFO"]
        assert infos == [
            f"{jelly.name} hadn't re-read {self.PATH} since it changed; it did so before the new preview was saved"
        ]

    @pytest.mark.parametrize(
        "status, body",
        [(200, {"refreshed": False}), (404, {}), (500, {})],
        ids=["unchanged", "older-plugin-or-no-plugin", "server-error"],
    )
    def test_says_nothing_at_info_otherwise(self, jelly, loguru_caplog, status, body):
        resp = MagicMock(status_code=status)
        resp.json.return_value = body
        with patch.object(JellyfinServer, "_request", return_value=resp):
            jelly.refresh_if_file_changed("42", self.PATH)

        assert not [r for r in loguru_caplog.records if r.levelname != "DEBUG"]

    def test_a_failed_call_does_not_stop_the_publish(self, jelly):
        with patch.object(JellyfinServer, "_request", side_effect=requests.ConnectionError("refused")):
            jelly.refresh_if_file_changed("42", self.PATH)


class TestParseWebhook:
    def test_itemadded_event(self, jelly):
        payload = {
            "NotificationType": "ItemAdded",
            "ItemId": "42",
            "ItemType": "Movie",
            "ServerId": "abc",
        }
        ev = jelly.parse_webhook(payload, headers={})
        assert isinstance(ev, WebhookEvent)
        assert ev.event_type == "ItemAdded", "event_type must be captured for downstream filtering"
        assert ev.item_id == "42"

    def test_itemadded_event_captures_path_when_template_provides_it(self, jelly):
        """Jellyfin's "Generic Destination" webhook template
        includes ``{{ItemPath}}``. Capturing it lets the dispatcher skip
        the per-item reverse lookup. A regression that drops this field
        forces every Jellyfin webhook to pay an extra HTTP roundtrip.
        """
        payload = {
            "NotificationType": "ItemAdded",
            "ItemId": "42",
            "ItemType": "Movie",
            "ItemPath": "/media/movies/Foo.mkv",
            "ServerId": "abc",
        }
        ev = jelly.parse_webhook(payload, headers={})
        assert ev is not None
        assert ev.item_id == "42"
        assert ev.remote_path == "/media/movies/Foo.mkv", (
            "Jellyfin's ItemPath template field was silently dropped — "
            "dispatcher will pay for an extra reverse-lookup roundtrip"
        )

    def test_library_new_emby_template(self, jelly):
        payload = {"Event": "library.new", "ItemId": "99"}
        ev = jelly.parse_webhook(payload, headers={})
        assert ev is not None
        assert ev.item_id == "99"

    def test_irrelevant_events_return_none(self, jelly):
        for event in ["PlaybackStart", "PlaybackStop", "UserCreated"]:
            payload = {"NotificationType": event, "ItemId": "1"}
            assert jelly.parse_webhook(payload, headers={}) is None

    def test_accepts_raw_bytes(self, jelly):
        body = json.dumps({"NotificationType": "ItemAdded", "ItemId": "7"}).encode("utf-8")
        ev = jelly.parse_webhook(body, headers={})
        assert ev is not None
        assert ev.item_id == "7"


class TestSettingsHealth:
    """check_settings_health surfaces every mis-set preview-relevant flag."""

    def test_no_issues_when_all_recommended_with_plugin(self, jelly):
        """Mode A (plugin installed): scan-extraction OFF is recommended."""
        jelly._media_preview_bridge_installed = True
        all_good = {
            "EnableTrickplayImageExtraction": True,
            "SaveTrickplayWithMedia": True,
            "ExtractTrickplayImagesDuringLibraryScan": False,  # off — plugin handles activation
            "EnableRealtimeMonitor": True,
        }
        with patch.object(JellyfinServer, "_request") as req:
            req.return_value = MagicMock(
                status_code=200,
                json=MagicMock(return_value=[{"Name": "Movies", "ItemId": "1", "LibraryOptions": all_good}]),
                raise_for_status=MagicMock(),
            )
            issues = jelly.check_settings_health()
        assert issues == []

    def test_no_issues_when_all_recommended_without_plugin(self, jelly):
        """Mode B (no plugin): scan-extraction ON is recommended — it's what
        triggers TrickplayProvider to adopt our existing tiles on scan."""
        jelly._media_preview_bridge_installed = False
        all_good = {
            "EnableTrickplayImageExtraction": True,
            "SaveTrickplayWithMedia": True,
            "ExtractTrickplayImagesDuringLibraryScan": True,  # ON — needed for adoption
            "EnableRealtimeMonitor": True,
        }
        with patch.object(JellyfinServer, "_request") as req:
            req.return_value = MagicMock(
                status_code=200,
                json=MagicMock(return_value=[{"Name": "Movies", "ItemId": "1", "LibraryOptions": all_good}]),
                raise_for_status=MagicMock(),
            )
            issues = jelly.check_settings_health()
        assert issues == []

    def test_scan_extraction_recommendation_flips_with_plugin_state(self, jelly):
        """Pin the plugin-aware flag: same library options render as OK or
        as an issue depending solely on whether the plugin is installed."""
        options = {
            "EnableTrickplayImageExtraction": True,
            "SaveTrickplayWithMedia": True,
            "ExtractTrickplayImagesDuringLibraryScan": False,  # Mode A: fine, Mode B: wrong
            "EnableRealtimeMonitor": True,
        }

        def _one_lib_response(*a, **kw):
            return MagicMock(
                status_code=200,
                json=MagicMock(return_value=[{"Name": "Movies", "ItemId": "1", "LibraryOptions": options}]),
                raise_for_status=MagicMock(),
            )

        # Plugin installed → flag=False is the recommendation → no issue.
        jelly._media_preview_bridge_installed = True
        with patch.object(JellyfinServer, "_request", side_effect=_one_lib_response):
            issues_with_plugin = jelly.check_settings_health()
        assert issues_with_plugin == []

        # Plugin absent → flag=False is wrong (Mode B needs True for
        # scan-nudge adoption) → issue raised.
        jelly._media_preview_bridge_installed = False
        with patch.object(JellyfinServer, "_request", side_effect=_one_lib_response):
            issues_without_plugin = jelly.check_settings_health()
        assert any(
            i.flag == "ExtractTrickplayImagesDuringLibraryScan" and i.recommended is True for i in issues_without_plugin
        )

    def test_reports_each_misset_flag_per_library(self, jelly):
        # Pin plugin-installed path so scan-extraction=False is the
        # expected recommendation. Without this, the per-library issue
        # count depends on plugin state (covered separately above).
        jelly._media_preview_bridge_installed = True
        bad_critical = {
            "EnableTrickplayImageExtraction": False,  # critical
            "SaveTrickplayWithMedia": False,  # critical
            "ExtractTrickplayImagesDuringLibraryScan": True,  # recommended (with plugin: want False)
            "EnableRealtimeMonitor": False,  # recommended
        }
        movies_good_except_realtime = {
            "EnableTrickplayImageExtraction": True,
            "SaveTrickplayWithMedia": True,
            "ExtractTrickplayImagesDuringLibraryScan": False,
            "EnableRealtimeMonitor": False,  # only this one wrong
        }
        with patch.object(JellyfinServer, "_request") as req:
            req.return_value = MagicMock(
                status_code=200,
                json=MagicMock(
                    return_value=[
                        {"Name": "Movies", "ItemId": "m", "LibraryOptions": movies_good_except_realtime},
                        {"Name": "TV", "ItemId": "t", "LibraryOptions": bad_critical},
                    ]
                ),
                raise_for_status=MagicMock(),
            )
            issues = jelly.check_settings_health()

        # Movies: 1 issue (Realtime). TV: 4 issues (all of them).
        movies_issues = [i for i in issues if i.library_id == "m"]
        tv_issues = [i for i in issues if i.library_id == "t"]
        assert len(movies_issues) == 1
        assert movies_issues[0].flag == "EnableRealtimeMonitor"
        assert movies_issues[0].severity == "recommended"
        assert len(tv_issues) == 4

        critical_flags = {i.flag for i in tv_issues if i.severity == "critical"}
        assert critical_flags == {"EnableTrickplayImageExtraction", "SaveTrickplayWithMedia"}

    def test_empty_on_request_failure(self, jelly):
        with patch.object(JellyfinServer, "_request", side_effect=RuntimeError("offline")):
            assert jelly.check_settings_health() == []


class TestApplyRecommendedSettings:
    """Apply step writes only the flags actually needing change."""

    def test_writes_only_misset_flags_back(self, jelly):
        # The audit endpoint will surface a single issue (Realtime off)
        # — the apply path must flip THAT flag (and only that flag) on
        # the library. Other flags retain their current values in the
        # POST'd LibraryOptions because Jellyfin's update endpoint is a
        # wholesale replace, not a diff.
        #
        # Pin plugin-installed → scan-extraction=False is the
        # recommendation, keeping this test insensitive to plugin state
        # (covered separately in TestSettingsHealth).
        jelly._media_preview_bridge_installed = True
        bad_realtime = {
            "EnableTrickplayImageExtraction": True,
            "SaveTrickplayWithMedia": True,
            "ExtractTrickplayImagesDuringLibraryScan": False,
            "EnableRealtimeMonitor": False,
            "SomeUnrelatedFlag": "preserve_me",
        }
        get_response = MagicMock(
            status_code=200,
            json=MagicMock(return_value=[{"Name": "Movies", "ItemId": "1", "LibraryOptions": bad_realtime}]),
            raise_for_status=MagicMock(),
        )
        post_response = MagicMock(status_code=204, raise_for_status=MagicMock())

        def fake_request(method, url, **kwargs):
            if method == "GET":
                return get_response
            if method == "POST":
                return post_response
            raise AssertionError(f"unexpected {method} {url}")

        with patch.object(JellyfinServer, "_request", side_effect=fake_request) as req:
            results = jelly.apply_recommended_settings()

        # Only EnableRealtimeMonitor was wrong; no other rows in results.
        assert results == {"1:EnableRealtimeMonitor": "ok"}

        # And the POSTed body kept SomeUnrelatedFlag intact (replace,
        # not diff) and only flipped EnableRealtimeMonitor.
        post_call = next(c for c in req.call_args_list if c.args[0] == "POST")
        sent_options = post_call.kwargs["json_body"]["LibraryOptions"]
        assert sent_options["EnableRealtimeMonitor"] is True
        assert sent_options["SomeUnrelatedFlag"] == "preserve_me"
        # ``results`` lists only the flags reported as changed, so also check the body left the other critical
        # flags alone.
        assert sent_options["EnableTrickplayImageExtraction"] is True, (
            "apply changed EnableTrickplayImageExtraction, which wasn't mis-set"
        )
        assert sent_options["SaveTrickplayWithMedia"] is True
        assert sent_options["ExtractTrickplayImagesDuringLibraryScan"] is False

    def test_skips_libraries_already_correct(self, jelly):
        # Both libraries fine — apply makes zero POSTs and returns {}.
        # Pin plugin-installed so scan-ext=False matches the recommendation.
        jelly._media_preview_bridge_installed = True
        all_good = {
            "EnableTrickplayImageExtraction": True,
            "SaveTrickplayWithMedia": True,
            "ExtractTrickplayImagesDuringLibraryScan": False,
            "EnableRealtimeMonitor": True,
        }
        with patch.object(JellyfinServer, "_request") as req:
            req.return_value = MagicMock(
                status_code=200,
                json=MagicMock(
                    return_value=[
                        {"Name": "Movies", "ItemId": "1", "LibraryOptions": all_good},
                        {"Name": "TV", "ItemId": "2", "LibraryOptions": all_good},
                    ]
                ),
                raise_for_status=MagicMock(),
            )
            results = jelly.apply_recommended_settings()

        assert results == {}
        # Only the GET fired, no POST attempts.
        post_calls = [c for c in req.call_args_list if c.args[0] == "POST"]
        assert post_calls == []

    def test_flag_filter_restricts_target(self, jelly):
        # Caller asks for only EnableRealtimeMonitor — even though
        # other flags are also wrong, leave them alone.
        all_wrong = {
            "EnableTrickplayImageExtraction": False,  # would be touched if not filtered
            "SaveTrickplayWithMedia": False,
            "ExtractTrickplayImagesDuringLibraryScan": True,
            "EnableRealtimeMonitor": False,
        }
        get_response = MagicMock(
            status_code=200,
            json=MagicMock(return_value=[{"Name": "Movies", "ItemId": "1", "LibraryOptions": all_wrong}]),
            raise_for_status=MagicMock(),
        )
        post_response = MagicMock(status_code=204, raise_for_status=MagicMock())

        def fake_request(method, url, **kwargs):
            return get_response if method == "GET" else post_response

        with patch.object(JellyfinServer, "_request", side_effect=fake_request) as req:
            results = jelly.apply_recommended_settings(flags=["EnableRealtimeMonitor"])

        assert results == {"1:EnableRealtimeMonitor": "ok"}
        post_call = next(c for c in req.call_args_list if c.args[0] == "POST")
        sent_options = post_call.kwargs["json_body"]["LibraryOptions"]
        # Only the filtered flag flipped; the others left at False/True.
        assert sent_options["EnableRealtimeMonitor"] is True
        assert sent_options["EnableTrickplayImageExtraction"] is False
        assert sent_options["SaveTrickplayWithMedia"] is False
        assert sent_options["ExtractTrickplayImagesDuringLibraryScan"] is True


class TestInstallPluginRepositoryUrl:
    """install_plugin registers the manifest URL once, whichever address the user already has.

    The docs site moved from stevezau.github.io to mediapreviewgenerator.dev; the old URL
    301s to the new one. Users who registered the old address must not get a second
    repository entry, and the install must come from the repository that's registered.
    """

    OLD_URL = "https://stevezau.github.io/media_preview_generator/jellyfin-plugin/manifest.json"
    NEW_URL = "https://mediapreviewgenerator.dev/jellyfin-plugin/manifest.json"

    def _run_install(self, jelly, existing_repos):
        posted = {}

        def fake_request(method, url, **kwargs):
            if (method, url) == ("GET", "/Repositories"):
                return MagicMock(status_code=200, raise_for_status=MagicMock(), json=lambda: existing_repos)
            if (method, url) == ("POST", "/Repositories"):
                posted["repositories"] = kwargs["json_body"]
            if method == "POST" and url.startswith("/Packages/Installed/"):
                posted["install_params"] = kwargs["params"]
            return MagicMock(status_code=204, raise_for_status=MagicMock())

        with patch.object(JellyfinServer, "_request", side_effect=fake_request):
            result = jelly.install_plugin()
        return result, posted

    def test_registers_new_url_when_no_repository_is_present(self, jelly):
        result, posted = self._run_install(jelly, [{"Name": "Jellyfin Stable", "Url": "https://repo.jellyfin.org/x"}])

        assert result["ok"] is True
        assert [r["Url"] for r in posted["repositories"]] == ["https://repo.jellyfin.org/x", self.NEW_URL]
        assert posted["install_params"]["repositoryUrl"] == self.NEW_URL

    def test_reuses_old_url_when_user_registered_it_before_the_move(self, jelly):
        result, posted = self._run_install(jelly, [{"Name": "Media Preview Bridge", "Url": self.OLD_URL}])

        assert result["ok"] is True
        assert "repositories" not in posted
        assert posted["install_params"]["repositoryUrl"] == self.OLD_URL
        add_step = next(s for s in result["steps"] if s["step"] == "add_repository")
        assert add_step["detail"] == f"already present ({self.OLD_URL})"

    def test_reuses_new_url_when_already_registered(self, jelly):
        result, posted = self._run_install(jelly, [{"Name": "Media Preview Bridge", "Url": self.NEW_URL}])

        assert result["ok"] is True
        assert "repositories" not in posted
        assert posted["install_params"]["repositoryUrl"] == self.NEW_URL

    def test_prefers_the_new_url_when_both_are_registered_in_any_order(self, jelly):
        """A server that somehow has both addresses registered must install from the
        new one regardless of which order Jellyfin returns them in — the fix picks
        by preference order, not by scanning the server's repository list."""
        for order in ([self.OLD_URL, self.NEW_URL], [self.NEW_URL, self.OLD_URL]):
            repos = [{"Name": "Media Preview Bridge", "Url": url} for url in order]
            result, posted = self._run_install(jelly, repos)

            assert "repositories" not in posted, order
            assert posted["install_params"]["repositoryUrl"] == self.NEW_URL, order
            assert result["ok"] is True
            add_step = next(s for s in result["steps"] if s["step"] == "add_repository")
            assert self.NEW_URL in add_step["detail"], order


class TestUninstallPlugin:
    """uninstall_plugin: DELETE /Plugins/{guid} + restart Jellyfin.

    404 on the DELETE is treated as success (already gone is the desired end state). A restart failure leaves
    ``ok=True`` because the plugin was removed; it unloads at the next restart.
    """

    def test_happy_path_deletes_then_restarts(self, jelly):
        responses: dict[tuple[str, str], MagicMock] = {
            ("DELETE", f"/Plugins/{JellyfinServer.PLUGIN_GUID}"): MagicMock(
                status_code=204, raise_for_status=MagicMock()
            ),
            ("POST", "/System/Restart"): MagicMock(status_code=204, raise_for_status=MagicMock()),
        }

        def fake_request(method, url, **kwargs):
            return responses[(method, url)]

        with patch.object(JellyfinServer, "_request", side_effect=fake_request) as req:
            result = jelly.uninstall_plugin()

        assert result["ok"] is True
        steps = {s["step"] for s in result["steps"]}
        assert steps == {"uninstall_package", "restart"}
        # /Plugins/{guid}, never /Packages/{guid}: Jellyfin answers 405 to a DELETE on /Packages.
        assert [c.args for c in req.call_args_list] == [
            ("DELETE", f"/Plugins/{JellyfinServer.PLUGIN_GUID}"),
            ("POST", "/System/Restart"),
        ]

    def test_treats_404_as_success(self, jelly):
        """Uninstalling a plugin that's already gone is the desired end state —
        no error, restart still fires, ok=True. If this regresses, users
        will see "uninstall failed" on a redundant click."""
        responses: dict[tuple[str, str], MagicMock] = {
            ("DELETE", f"/Plugins/{JellyfinServer.PLUGIN_GUID}"): MagicMock(
                status_code=404, raise_for_status=MagicMock()
            ),
            ("POST", "/System/Restart"): MagicMock(status_code=204, raise_for_status=MagicMock()),
        }

        def fake_request(method, url, **kwargs):
            return responses[(method, url)]

        with patch.object(JellyfinServer, "_request", side_effect=fake_request):
            result = jelly.uninstall_plugin()

        assert result["ok"] is True
        uninstall_step = next(s for s in result["steps"] if s["step"] == "uninstall_package")
        assert uninstall_step["ok"] is True
        assert "already" in uninstall_step["detail"].lower()

    def test_restart_failure_still_reports_package_removed(self, jelly):
        """Plugin removed but the restart call errored — treat as success
        (ok=True) because the package IS gone, it just won't unload
        visibly until the user restarts Jellyfin themselves. This matches
        install_plugin's symmetrical behaviour."""

        def fake_request(method, url, **kwargs):
            if method == "DELETE":
                return MagicMock(status_code=204, raise_for_status=MagicMock())
            if method == "POST":
                raise RuntimeError("restart endpoint unavailable")
            raise AssertionError(f"unexpected {method} {url}")

        with patch.object(JellyfinServer, "_request", side_effect=fake_request):
            result = jelly.uninstall_plugin()

        assert result["ok"] is True
        assert "restart failed" in result["error"]

    @pytest.mark.parametrize("status", [401, 403, 500])
    def test_a_refused_uninstall_is_reported_and_jellyfin_is_not_restarted(self, jelly, status):
        refused = MagicMock(status_code=status, text="no")
        with patch.object(JellyfinServer, "_request", return_value=refused) as req:
            result = jelly.uninstall_plugin()

        assert result["ok"] is False
        assert result["error"] == f"uninstall failed: HTTP {status}: no"
        assert result["steps"] == [{"step": "uninstall_package", "ok": False, "detail": f"HTTP {status}: no"}]
        assert [c.args for c in req.call_args_list] == [("DELETE", f"/Plugins/{JellyfinServer.PLUGIN_GUID}")]

    def test_an_unanswered_uninstall_is_reported_and_jellyfin_is_not_restarted(self, jelly):
        with patch.object(JellyfinServer, "_request", side_effect=requests.ConnectionError("down")) as req:
            result = jelly.uninstall_plugin()

        assert result["ok"] is False
        assert result["error"] == "could not send uninstall request: down"
        assert [s["ok"] for s in result["steps"]] == [False]
        req.assert_called_once()


class TestInstallPluginFailures:
    """A step that fails ends the install: nothing later is sent, above all not the restart."""

    REQUESTS = [
        ("GET", "/Repositories"),
        ("POST", "/Repositories"),
        ("POST", "/Packages/Installed/Media%20Preview%20Bridge"),
        ("POST", "/System/Restart"),
    ]

    def _install(self, jelly, *, failing: int | None = None, repositories: object = None):
        def fake_request(method, url, **kwargs):
            if failing is not None and (method, url) == self.REQUESTS[failing]:
                return MagicMock(raise_for_status=MagicMock(side_effect=requests.HTTPError("500 boom")))
            return MagicMock(status_code=200, json=MagicMock(return_value=repositories or []))

        with patch.object(JellyfinServer, "_request", side_effect=fake_request) as req:
            result = jelly.install_plugin()
        return result, [c.args for c in req.call_args_list]

    @pytest.mark.parametrize(
        ("failing", "step", "error"),
        [
            (0, "read_repositories", "could not read repositories: 500 boom"),
            (1, "add_repository", "could not add repository: 500 boom"),
            (2, "queue_install", "could not queue install: 500 boom"),
        ],
    )
    def test_a_failed_step_stops_the_install(self, jelly, failing, step, error):
        result, sent = self._install(jelly, failing=failing)

        assert (result["ok"], result["error"]) == (False, error)
        assert [(s["step"], s["ok"]) for s in result["steps"]][-1] == (step, False)
        assert [s["ok"] for s in result["steps"]] == [True] * failing + [False]
        assert sent == self.REQUESTS[: failing + 1]

    def test_a_repository_answer_that_is_not_a_list_stops_the_install(self, jelly):
        result, sent = self._install(jelly, repositories={"error": "x"})

        assert (result["ok"], result["error"]) == (False, "unexpected /Repositories shape: dict")
        assert [(s["step"], s["ok"]) for s in result["steps"]] == [("read_repositories", False)]
        assert sent == self.REQUESTS[:1]

    def test_a_failed_restart_still_reports_the_plugin_as_installed(self, jelly):
        result, sent = self._install(jelly, failing=3)

        assert result["ok"] is True
        assert result["error"] == "plugin queued but restart failed: 500 boom"
        assert [(s["step"], s["ok"]) for s in result["steps"]] == [
            ("read_repositories", True),
            ("add_repository", True),
            ("queue_install", True),
            ("restart", False),
        ]
        assert sent == self.REQUESTS


class TestApplyFlagValues:
    """apply_flag_values sets flags to explicit values across libraries.

    Symmetric with apply_recommended_settings but accepts explicit
    booleans so disable-toggles on the Previews readiness card work.
    """

    def test_flips_flag_away_from_recommended(self, jelly):
        """Users need to DISABLE flags too — not just flip them to recommended.
        apply_flag_values must accept value=False and forward that."""
        current_options = {
            "EnableTrickplayImageExtraction": True,
            "SaveTrickplayWithMedia": True,
            "ExtractTrickplayImagesDuringLibraryScan": False,
            "EnableRealtimeMonitor": True,
        }
        get_response = MagicMock(
            status_code=200,
            json=MagicMock(return_value=[{"Name": "Movies", "ItemId": "m", "LibraryOptions": current_options}]),
            raise_for_status=MagicMock(),
        )
        post_response = MagicMock(status_code=204, raise_for_status=MagicMock())

        def fake_request(method, url, **kwargs):
            return get_response if method == "GET" else post_response

        targets = [{"flag": "EnableRealtimeMonitor", "value": False, "library_ids": None}]
        with patch.object(JellyfinServer, "_request", side_effect=fake_request) as req:
            results = jelly.apply_flag_values(targets)

        assert results == {"m:EnableRealtimeMonitor": "ok"}
        post_call = next(c for c in req.call_args_list if c.args[0] == "POST")
        sent_options = post_call.kwargs["json_body"]["LibraryOptions"]
        # Explicitly flipped to False — this is the whole point of apply_flag_values.
        assert sent_options["EnableRealtimeMonitor"] is False
        # Other flags preserved (wholesale replace contract).
        assert sent_options["EnableTrickplayImageExtraction"] is True

    def test_scopes_to_specific_library(self, jelly):
        """library_ids=[id] restricts the update to exactly that library."""
        opts = {"EnableRealtimeMonitor": True}
        get_response = MagicMock(
            status_code=200,
            json=MagicMock(
                return_value=[
                    {"Name": "Movies", "ItemId": "m", "LibraryOptions": opts},
                    {"Name": "TV", "ItemId": "t", "LibraryOptions": opts},
                ]
            ),
            raise_for_status=MagicMock(),
        )
        post_response = MagicMock(status_code=204, raise_for_status=MagicMock())

        def fake_request(method, url, **kwargs):
            return get_response if method == "GET" else post_response

        targets = [{"flag": "EnableRealtimeMonitor", "value": False, "library_ids": ["m"]}]
        with patch.object(JellyfinServer, "_request", side_effect=fake_request) as req:
            results = jelly.apply_flag_values(targets)

        # Only Movies got touched.
        assert results == {"m:EnableRealtimeMonitor": "ok"}
        post_calls = [c for c in req.call_args_list if c.args[0] == "POST"]
        assert len(post_calls) == 1
        assert post_calls[0].kwargs["json_body"]["Id"] == "m"

    def test_no_ops_when_flag_already_at_requested_value(self, jelly):
        """Same-value short-circuit — avoids spurious POSTs."""
        opts = {"EnableRealtimeMonitor": False}
        get_response = MagicMock(
            status_code=200,
            json=MagicMock(return_value=[{"Name": "Movies", "ItemId": "m", "LibraryOptions": opts}]),
            raise_for_status=MagicMock(),
        )

        def fake_request(method, url, **kwargs):
            if method == "GET":
                return get_response
            raise AssertionError("POST should NOT be called when state matches")

        with patch.object(JellyfinServer, "_request", side_effect=fake_request):
            targets = [{"flag": "EnableRealtimeMonitor", "value": False, "library_ids": None}]
            results = jelly.apply_flag_values(targets)
        assert results == {}


_GOOD_OPTIONS = {
    "EnableTrickplayImageExtraction": True,
    "SaveTrickplayWithMedia": True,
    "ExtractTrickplayImagesDuringLibraryScan": False,
    "EnableRealtimeMonitor": True,
}
# Extraction during the library scan: the mode that needs no plugin ("Mode B"); the default above is "Mode A".
_SCAN_ON = {"ExtractTrickplayImagesDuringLibraryScan": True}
_GOOD_TRICKPLAY = {"TileWidth": 10, "TileHeight": 10, "Interval": 10000, "WidthResolutions": [320]}


def _folder(options: dict | None = None, *, name: str = "Movies", item_id: str = "m", kind: str | None = None) -> dict:
    """A ``/Library/VirtualFolders`` row with healthy options, ``options`` laid over them."""
    folder = {"Name": name, "ItemId": item_id, "LibraryOptions": {**_GOOD_OPTIONS, **(options or {})}}
    if kind:
        folder["CollectionType"] = kind
    return folder


def _trickplay_task(*, triggers: int = 0, state: str = "Idle") -> dict:
    return {
        "Name": "Generate Trickplay Images",
        "Key": "RefreshTrickplayImages",
        "Id": "sched-trickplay-id",
        "Triggers": [{"Type": "DailyTrigger", "TimeOfDayTicks": 108_000_000_000}] * triggers,
        "State": state,
        "Description": "Creates trickplay previews for videos.",
    }


@pytest.fixture
def fake_jellyfin():
    """Build a ``_request`` stand-in that answers every probe the readiness card makes.

    A request it has no answer for fails the test afterwards: the readiness code swallows the error at the time.
    """
    unexpected: list[str] = []

    def build(
        *,
        plugin_version: str | None = "10.11.0.2",
        trickplay_root: str | None = None,
        folders: list[dict] | None = None,
        tasks: tuple[dict, ...] | list[dict] = (),
        posts: list[dict] | None = None,
    ):
        answers = {
            "/System/Info": {"Version": "10.11.8"},
            "/System/Configuration": {"TrickplayOptions": _GOOD_TRICKPLAY},
            "/Library/VirtualFolders": [_folder()] if folders is None else folders,
            "/ScheduledTasks": list(tasks),
        }
        ping = {"ok": True, "version": plugin_version}
        if trickplay_root:
            ping["trickplayRoot"] = trickplay_root

        def fake_request(method, url, **kwargs):
            if url == "/MediaPreviewBridge/Ping":
                if plugin_version is None:
                    return MagicMock(status_code=404, json=MagicMock(return_value={}))
                return MagicMock(status_code=200, json=MagicMock(return_value=ping))
            if method == "GET" and url in answers:
                return MagicMock(status_code=200, json=MagicMock(return_value=copy.deepcopy(answers[url])))
            if method == "POST" and url == "/Library/VirtualFolders/LibraryOptions" and posts is not None:
                posts.append(kwargs["json_body"])
                return MagicMock(status_code=204)
            unexpected.append(f"{method} {url}")
            raise AssertionError(f"unexpected {method} {url}")

        return fake_request

    yield build
    assert unexpected == []


class TestPreviewsReadinessJellyfin:
    """Unified previews_readiness envelope — shape, overall_ok derivation,
    and per-check ``actions`` metadata (esp. destructive ``confirm``)."""

    @staticmethod
    def _readiness(jelly, fake_request) -> dict:
        with patch.object(JellyfinServer, "_request", side_effect=fake_request):
            return jelly.previews_readiness()

    @staticmethod
    def _section(payload: dict, section_id: str) -> dict:
        return next(s for s in payload["sections"] if s["id"] == section_id)

    def test_unified_envelope_shape(self, jelly, fake_jellyfin):
        payload = self._readiness(jelly, fake_jellyfin(tasks=[_trickplay_task()]))

        assert payload["vendor"] == "jellyfin"
        assert payload["overall_ok"] is True
        section_ids = [s["id"] for s in payload["sections"]]
        # Jellyfin emits: connection, version, plugin, library_settings,
        # server_options, vendor_extraction.
        assert "connection" in section_ids
        assert "version" in section_ids
        assert "plugin" in section_ids
        assert "library_settings" in section_ids
        assert "server_options" in section_ids
        assert "vendor_extraction" in section_ids

        # Every check has the canonical keys the frontend walks.
        for section in payload["sections"]:
            assert "id" in section
            assert "title" in section
            assert "docs_anchor" in section
            assert "ok" in section
            assert "checks" in section
            for check in section["checks"]:
                assert "id" in check
                assert "label" in check
                assert "tooltip" in check
                assert "ok" in check
                assert "severity" in check
                assert "actions" in check

    def test_destructive_flags_carry_confirm_payload(self, jelly, fake_jellyfin):
        """EnableTrickplayImageExtraction=false deletes published tiles.
        The disable action MUST carry a type-confirm blob with the exact
        phrase 'disable trickplay'. Removing the confirm from the code
        would let a click-through footgun into production."""
        # Healthy libraries have EnableTrickplayImageExtraction on, so the disable toggle renders.
        payload = self._readiness(jelly, fake_jellyfin())

        library_section = next(s for s in payload["sections"] if s["id"] == "library_settings")
        # Find the EnableTrickplayImageExtraction row.
        enable_tp_row = next(
            c for c in library_section["checks"] if c["meta"].get("flag") == "EnableTrickplayImageExtraction"
        )
        disable_action = enable_tp_row["actions"]["disable"]
        confirm = disable_action["confirm"]
        assert confirm is not None, (
            "disabling EnableTrickplayImageExtraction is DATA-DESTRUCTIVE "
            "(Jellyfin deletes published tiles) — MUST carry a confirm payload"
        )
        assert confirm["kind"] == "type"
        assert confirm["phrase"] == "disable trickplay"
        # Body must cite the deletion so users understand the risk.
        assert "DELETE" in confirm["body"] or "delete" in confirm["body"].lower()

    def test_plugin_uninstall_carries_confirm_payload(self, jelly, fake_jellyfin):
        """The 'Uninstall plugin' toggle needs a confirm — not type-to-confirm
        (not data-destructive), but a button confirm so an accidental
        click doesn't restart Jellyfin unexpectedly."""
        payload = self._readiness(jelly, fake_jellyfin())

        plugin_section = next(s for s in payload["sections"] if s["id"] == "plugin")
        row = plugin_section["checks"][0]
        disable = row["actions"]["disable"]
        assert disable["action"] == "uninstall_plugin"
        assert disable["confirm"] is not None
        assert disable["confirm"]["kind"] == "button"

    def test_plugin_absent_with_mode_a_library_is_critical(self, jelly, fake_jellyfin):
        """Plugin 404 + any library with ExtractTrickplayImagesDuringLibraryScan=false
        is a hard failure: without the plugin, nothing adopts our tiles and
        scrubbing previews never render. The row MUST be red (ok=False,
        severity=critical)."""
        payload = self._readiness(jelly, fake_jellyfin(plugin_version=None))

        plugin_section = next(s for s in payload["sections"] if s["id"] == "plugin")
        assert plugin_section["ok"] is False, (
            "plugin-absent + Mode A library must fail: the on-disk tiles sit invisible forever"
        )
        assert plugin_section["severity"] == "critical"
        row = plugin_section["checks"][0]
        assert row["ok"] is False
        assert row["severity"] == "critical"
        assert "Movies" in row["reason"]
        assert row["meta"]["plugin_required"] is True
        assert "Movies" in row["meta"]["mode_a_libraries"]
        # overall_ok must fall through — plugin is a real block now.
        assert payload["overall_ok"] is False

    def test_plugin_absent_with_all_mode_b_libraries_is_ok(self, jelly, fake_jellyfin):
        """Plugin 404 is fine when every library has scan-extraction enabled
        (Mode B — Jellyfin adopts tiles on its own next scan). The row
        stays a green tick with info severity."""
        payload = self._readiness(jelly, fake_jellyfin(plugin_version=None, folders=[_folder(_SCAN_ON)]))

        plugin_section = next(s for s in payload["sections"] if s["id"] == "plugin")
        assert plugin_section["ok"] is True
        assert plugin_section["severity"] == "info"
        row = plugin_section["checks"][0]
        assert row["ok"] is True
        assert row["meta"]["plugin_required"] is False

    def test_plugin_absent_with_no_libraries_is_ok(self, jelly, fake_jellyfin):
        """No libraries (a fresh install) means nothing depends on the plugin, so it is optional. An inverted
        plugin-required condition would show this user a red critical row."""
        payload = self._readiness(jelly, fake_jellyfin(plugin_version=None, folders=[]))

        plugin_section = next(s for s in payload["sections"] if s["id"] == "plugin")
        assert plugin_section["ok"] is True
        assert plugin_section["severity"] == "info"
        row = plugin_section["checks"][0]
        assert row["meta"]["plugin_required"] is False
        assert row["meta"]["mode_a_libraries"] == []

    @pytest.mark.parametrize("options", [None, _SCAN_ON], ids=["mode-a", "mode-b"])
    def test_plugin_installed_passes_in_either_library_mode(self, jelly, fake_jellyfin, options):
        payload = self._readiness(jelly, fake_jellyfin(folders=[_folder(options)]))

        plugin_section = self._section(payload, "plugin")
        assert plugin_section["ok"] is True
        assert plugin_section["severity"] == "info"
        assert plugin_section["checks"][0]["ok"] is True

    def test_vendor_extraction_probe_failure_is_not_green(self, jelly, fake_jellyfin):
        """When get_vendor_extraction_status raises, the section MUST report
        ok=False (severity=info — not critical, since a missed probe doesn't
        break playback, but the UI must not claim state it can't read)."""
        with patch.object(JellyfinServer, "get_vendor_extraction_status", side_effect=RuntimeError("boom")):
            payload = self._readiness(jelly, fake_jellyfin())

        vendor = next(s for s in payload["sections"] if s["id"] == "vendor_extraction")
        assert vendor["ok"] is False
        assert vendor["severity"] == "info"
        row = vendor["checks"][0]
        assert row["ok"] is False
        assert row["severity"] == "info"
        assert "boom" in (row["reason"] or "")
        assert row["current"] == "unknown (probe failed)"

    @staticmethod
    def _non_video_folders(options: dict) -> list[dict]:
        kinds = ["music", "musicvideos", "photos", "books", "audiobooks", "boxsets"]
        return [_folder(options, name=kind.title(), item_id=kind, kind=kind) for kind in kinds]

    def test_skips_non_video_collection_types(self, jelly, fake_jellyfin):
        """Music, photo, book and Collections folders have no trickplay flags: a row for them would tell the user
        to change settings Jellyfin doesn't offer for those types."""
        bad_options = {
            "EnableTrickplayImageExtraction": False,
            "SaveTrickplayWithMedia": False,
            "ExtractTrickplayImagesDuringLibraryScan": True,
            "EnableRealtimeMonitor": False,
        }
        folders = [_folder(kind="movies"), *self._non_video_folders(bad_options)]

        payload = self._readiness(jelly, fake_jellyfin(folders=folders, tasks=[_trickplay_task()]))

        library_ids = {
            check["meta"]["library_id"]
            for section in payload["sections"]
            for check in section.get("checks", [])
            if check.get("meta", {}).get("library_id") is not None
        }
        assert library_ids == {"m"}

    def test_non_video_libraries_never_make_the_plugin_required(self, jelly, fake_jellyfin):
        """Scan-time extraction off means "Mode A" only for a library that holds video."""
        folders = [_folder(_SCAN_ON, kind="movies"), *self._non_video_folders({})]

        payload = self._readiness(jelly, fake_jellyfin(plugin_version=None, folders=folders))

        row = self._section(payload, "plugin")["checks"][0]
        assert row["meta"]["plugin_required"] is False
        assert row["meta"]["mode_a_libraries"] == []
        assert row["ok"] is True

    def test_check_settings_health_skips_non_video_collection_types(self, jelly):
        """The legacy ``check_settings_health`` must also skip non-video
        libraries — same reason as ``previews_readiness``.
        """
        folders = [
            {
                "Name": "Movies",
                "ItemId": "m",
                "CollectionType": "movies",
                "LibraryOptions": {
                    "EnableTrickplayImageExtraction": True,
                    "SaveTrickplayWithMedia": True,
                    "ExtractTrickplayImagesDuringLibraryScan": False,
                    "EnableRealtimeMonitor": True,
                },
            },
            {
                "Name": "Music",
                "ItemId": "music",
                "CollectionType": "music",
                "LibraryOptions": {
                    "EnableTrickplayImageExtraction": False,
                    "SaveTrickplayWithMedia": False,
                    "ExtractTrickplayImagesDuringLibraryScan": True,
                    "EnableRealtimeMonitor": False,
                },
            },
        ]
        jelly._media_preview_bridge_installed = True
        with patch.object(JellyfinServer, "_request") as req:
            req.return_value = MagicMock(
                json=MagicMock(return_value=folders),
                raise_for_status=MagicMock(),
            )
            issues = jelly.check_settings_health()
        # Movies row is clean → no issues. Music row is filtered out
        # before per-flag evaluation → zero issues total.
        assert issues == [], f"check_settings_health must not surface issues for music libraries; got {issues}"


class TestScheduledTrickplayTaskReadiness:
    """The scheduled "Generate Trickplay Images" task: its advice flips on the plugin.

      * Plugin installed (Mode A): the daily task duplicates work, so disabling is recommended.
      * No plugin (Mode B): the daily task is the only registration path, so disabled is critical.

    Each test pins severity, current/recommended copy and the action shape.
    """

    @staticmethod
    def _wire(fake_jellyfin, *, plugin_installed: bool, triggers_count: int):
        """The libraries are in the mode that suits the plugin state, so only the task row can fail the card."""
        return fake_jellyfin(
            plugin_version="10.11.0.2" if plugin_installed else None,
            folders=[_folder(None if plugin_installed else _SCAN_ON)],
            tasks=[_trickplay_task(triggers=triggers_count)],
        )

    def test_mode_a_with_triggers_recommends_disable(self, jelly, fake_jellyfin):
        """Plugin installed + task armed → Recommended severity, disable button present."""
        with patch.object(
            JellyfinServer, "_request", side_effect=self._wire(fake_jellyfin, plugin_installed=True, triggers_count=1)
        ):
            payload = jelly.previews_readiness()

        sched = next(s for s in payload["sections"] if s["id"] == "scheduled_trickplay")
        assert sched["severity"] == "recommended", sched
        assert sched["ok"] is False
        check = sched["checks"][0]
        # The disable action MUST exist and carry the right body — a
        # bug-blind ``"disable" in actions`` would pass if a future
        # refactor renamed the args key. Pin the args shape.
        assert check["actions"]["disable"]["action"] == "set_scheduled_trickplay"
        assert check["actions"]["disable"]["args"] == {"enabled": False}
        # Mode A row's recommended copy must mention the plugin so users
        # understand why disabling is safe for them specifically.
        assert "Bridge plugin" in (check["recommended"] or "")
        # The explicit fix_action hint MUST point at "disable" so the
        # JS direction-picker picks the right action key. The truthy
        # string ``recommended`` would otherwise trigger the boolean
        # fallback at the JS side and pick "enable" — silently doing
        # the OPPOSITE of the row's recommendation. Pin the contract
        # so a regression that drops the hint fails this test.
        assert check["fix_action"] == "disable", (
            f"Mode A + armed row must declare fix_action='disable'; got {check.get('fix_action')!r}"
        )

    def test_mode_a_without_triggers_is_all_good(self, jelly, fake_jellyfin):
        """Plugin installed + task disabled → info severity, ok=True."""
        with patch.object(
            JellyfinServer, "_request", side_effect=self._wire(fake_jellyfin, plugin_installed=True, triggers_count=0)
        ):
            payload = jelly.previews_readiness()

        sched = next(s for s in payload["sections"] if s["id"] == "scheduled_trickplay")
        assert sched["severity"] == "info"
        assert sched["ok"] is True
        check = sched["checks"][0]
        # No disable button (already disabled) but enable available
        # for users who plan to uninstall the plugin.
        assert "disable" not in check["actions"]
        assert "enable" in check["actions"]

    def test_mode_b_with_triggers_is_informational(self, jelly, fake_jellyfin):
        """No plugin + task armed → info severity, NO actions (don't
        offer disable because it would break registration)."""
        with patch.object(
            JellyfinServer, "_request", side_effect=self._wire(fake_jellyfin, plugin_installed=False, triggers_count=1)
        ):
            payload = jelly.previews_readiness()

        sched = next(s for s in payload["sections"] if s["id"] == "scheduled_trickplay")
        check = sched["checks"][0]
        assert check["severity"] == "info"
        assert check["ok"] is True
        # CRITICAL: no disable action when plugin is missing — disabling
        # the task in Mode B silently breaks trickplay registration.
        # If this assertion ever fires, the UI has a footgun.
        assert "disable" not in check["actions"], (
            "Mode B (no plugin) MUST NOT offer a disable action — the task is "
            "the only registration path. UI would let users silently break "
            "their trickplay setup."
        )
        assert payload["overall_ok"] is True

    def test_mode_b_without_triggers_is_critical(self, jelly, fake_jellyfin):
        """No plugin + task disabled → critical: trickplay broken silently."""
        with patch.object(
            JellyfinServer, "_request", side_effect=self._wire(fake_jellyfin, plugin_installed=False, triggers_count=0)
        ):
            payload = jelly.previews_readiness()

        sched = next(s for s in payload["sections"] if s["id"] == "scheduled_trickplay")
        check = sched["checks"][0]
        assert check["severity"] == "critical", check
        assert check["ok"] is False
        # The enable action must be present so the user can fix this.
        assert check["actions"]["enable"]["args"] == {"enabled": True}
        # Explicit fix_action hint = re-enable (Mode B + no triggers).
        assert check["fix_action"] == "enable", (
            f"Mode B + disabled row must declare fix_action='enable'; got {check.get('fix_action')!r}"
        )
        assert payload["overall_ok"] is False, (
            "Critical-severity scheduled-task row must trip overall_ok so the badge surfaces the breakage."
        )


class TestVendorExtractionAgreesWithPluginRule:
    """The "Vendor-side preview generation" row must agree with the per-library rule.

    ``_recommended_settings`` makes scan-time extraction plugin-aware: OFF when
    the Media Preview Bridge plugin registers our tiles, ON when it doesn't
    (Jellyfin's scan is then how our tiles get adopted). The vendor row used
    to recommend "stopped" unconditionally and offer a Disable that switched
    scan-time extraction off even without the plugin — so previews never got
    adopted. Matrix: plugin present × absent, scan-time extraction on × off.
    """

    MATRIX = [
        pytest.param(True, True, id="plugin-scan_on"),
        pytest.param(True, False, id="plugin-scan_off"),
        pytest.param(False, True, id="no_plugin-scan_on"),
        pytest.param(False, False, id="no_plugin-scan_off"),
    ]

    @staticmethod
    def _wire(fake_jellyfin, *, plugin_installed: bool, scan_on: bool, posts: list[dict] | None = None):
        return fake_jellyfin(
            plugin_version="10.11.0.2" if plugin_installed else None,
            folders=[_folder({"ExtractTrickplayImagesDuringLibraryScan": scan_on})],
            posts=posts,
        )

    def _rows(self, jelly, fake_jellyfin, *, plugin_installed: bool, scan_on: bool) -> tuple[dict, dict]:
        """Return (library scan-extraction row, vendor-extraction row)."""
        with patch.object(
            JellyfinServer,
            "_request",
            side_effect=self._wire(fake_jellyfin, plugin_installed=plugin_installed, scan_on=scan_on),
        ):
            payload = jelly.previews_readiness()
        library = next(s for s in payload["sections"] if s["id"] == "library_settings")
        library_row = next(
            c for c in library["checks"] if c["meta"].get("flag") == "ExtractTrickplayImagesDuringLibraryScan"
        )
        vendor = next(s for s in payload["sections"] if s["id"] == "vendor_extraction")
        return library_row, vendor["checks"][0]

    @pytest.mark.parametrize(("plugin_installed", "scan_on"), MATRIX)
    def test_library_row_recommends_scan_extraction_only_when_plugin_absent(
        self, jelly, fake_jellyfin, plugin_installed: bool, scan_on: bool
    ) -> None:
        library_row, _ = self._rows(jelly, fake_jellyfin, plugin_installed=plugin_installed, scan_on=scan_on)

        assert library_row["recommended"] is (not plugin_installed)
        assert library_row["current"] is scan_on
        assert library_row["ok"] is (scan_on is not plugin_installed)
        assert library_row["severity"] == ("recommended" if plugin_installed else "critical")

    @pytest.mark.parametrize(("plugin_installed", "scan_on"), MATRIX)
    def test_vendor_row_fix_matches_library_row_when_readiness_probed(
        self, jelly, fake_jellyfin, plugin_installed: bool, scan_on: bool
    ) -> None:
        library_row, vendor_row = self._rows(jelly, fake_jellyfin, plugin_installed=plugin_installed, scan_on=scan_on)

        fix_key = vendor_row.get("fix_action")
        assert fix_key in vendor_row["actions"], f"vendor row names no usable fix action: {fix_key!r}"
        fix = vendor_row["actions"][fix_key]
        assert fix["action"] == "set_vendor_extraction"
        assert fix["args"]["scan_extraction"] is library_row["recommended"], (
            "vendor row's fix contradicts the per-library scan-extraction recommendation"
        )
        assert vendor_row["recommended"].startswith("stopped" if plugin_installed else "running")

    @pytest.mark.parametrize(("plugin_installed", "scan_on"), MATRIX)
    def test_vendor_row_offers_disable_only_when_plugin_installed(
        self, jelly, fake_jellyfin, plugin_installed: bool, scan_on: bool
    ) -> None:
        _, vendor_row = self._rows(jelly, fake_jellyfin, plugin_installed=plugin_installed, scan_on=scan_on)

        disables = [a for a in vendor_row["actions"].values() if a["args"].get("scan_extraction") is False]
        assert bool(disables) is plugin_installed

    @pytest.mark.parametrize(("plugin_installed", "scan_on"), MATRIX)
    def test_vendor_fix_action_writes_library_row_recommendation_when_applied(
        self, jelly, fake_jellyfin, plugin_installed: bool, scan_on: bool
    ) -> None:
        library_row, vendor_row = self._rows(jelly, fake_jellyfin, plugin_installed=plugin_installed, scan_on=scan_on)
        fix = vendor_row["actions"][vendor_row["fix_action"]]
        posts: list[dict] = []

        with patch.object(
            JellyfinServer,
            "_request",
            side_effect=self._wire(fake_jellyfin, plugin_installed=plugin_installed, scan_on=scan_on, posts=posts),
        ):
            results = jelly.set_vendor_extraction(**fix["args"])

        assert results == {"m": "ok"}
        assert len(posts) == 1
        written = posts[0]["LibraryOptions"]
        assert written["ExtractTrickplayImagesDuringLibraryScan"] is library_row["recommended"]
        assert written["EnableTrickplayImageExtraction"] is True
        assert written["SaveTrickplayWithMedia"] is True


class TestOffMediaServerConfig:
    """Off-media (`output.save_with_media=false`) reshapes the Jellyfin
    server's recommended settings, vendor-extraction writes, plugin
    requirement, and adds a config-dir RW-mount readiness check."""

    def test_recommended_save_trickplay_with_media_true_by_default(self):
        jelly = JellyfinServer(_jelly_config())
        rec = {flag: want for flag, _label, want, _sev, _why in jelly._recommended_settings()}
        assert rec["SaveTrickplayWithMedia"] is True

    def test_recommended_save_trickplay_with_media_flips_false_off_media(self):
        jelly = JellyfinServer(_jelly_config(output={"save_with_media": False}))
        rows = {flag: (want, sev) for flag, _label, want, sev, _why in jelly._recommended_settings()}
        # Off-media: Jellyfin must read from <config>/data/trickplay (where the
        # app writes), so the recommended value is the inverse of the default.
        assert rows["SaveTrickplayWithMedia"][0] is False
        assert rows["SaveTrickplayWithMedia"][1] == "critical"

    def test_vendor_status_counts_off_media_library_as_stopped(self):
        jelly = JellyfinServer(_jelly_config(output={"save_with_media": False}))
        folders = [
            {
                "Name": "Movies",
                "ItemId": "m",
                "CollectionType": "movies",
                "LibraryOptions": {
                    "ExtractTrickplayImagesDuringLibraryScan": False,
                    "SaveTrickplayWithMedia": False,  # off-media recommended state
                },
            }
        ]
        with patch.object(
            JellyfinServer,
            "_request",
            return_value=MagicMock(status_code=200, json=MagicMock(return_value=folders), raise_for_status=MagicMock()),
        ):
            status = jelly.get_vendor_extraction_status()
        assert status["stopped_count"] == 1
        assert status["extracting_count"] == 0

    def test_set_vendor_extraction_writes_save_false_when_off_media(self):
        jelly = JellyfinServer(_jelly_config(output={"save_with_media": False}))
        folders = [{"Name": "Movies", "ItemId": "m", "CollectionType": "movies", "LibraryOptions": {}}]
        sent = {}

        def fake_request(method, url, **kwargs):
            if url == "/Library/VirtualFolders" and method == "GET":
                return MagicMock(status_code=200, json=MagicMock(return_value=folders), raise_for_status=MagicMock())
            if url == "/Library/VirtualFolders/LibraryOptions":
                sent.update(kwargs["json_body"]["LibraryOptions"])
                return MagicMock(status_code=204, raise_for_status=MagicMock())
            raise AssertionError(f"unexpected {method} {url}")

        with patch.object(JellyfinServer, "_request", side_effect=fake_request):
            jelly.set_vendor_extraction(scan_extraction=False)
        assert sent["SaveTrickplayWithMedia"] is False
        assert sent["EnableTrickplayImageExtraction"] is True

    def test_set_vendor_extraction_writes_save_true_media_adjacent(self):
        jelly = JellyfinServer(_jelly_config())  # default media-adjacent
        folders = [{"Name": "Movies", "ItemId": "m", "CollectionType": "movies", "LibraryOptions": {}}]
        sent = {}

        def fake_request(method, url, **kwargs):
            if url == "/Library/VirtualFolders" and method == "GET":
                return MagicMock(status_code=200, json=MagicMock(return_value=folders), raise_for_status=MagicMock())
            if url == "/Library/VirtualFolders/LibraryOptions":
                sent.update(kwargs["json_body"]["LibraryOptions"])
                return MagicMock(status_code=204, raise_for_status=MagicMock())
            raise AssertionError(f"unexpected {method} {url}")

        with patch.object(JellyfinServer, "_request", side_effect=fake_request):
            jelly.set_vendor_extraction(scan_extraction=False)
        assert sent["SaveTrickplayWithMedia"] is True

    def test_set_vendor_extraction_leaves_save_with_media_alone_when_jellyfin_generates(self):
        """Handing generation back to Jellyfin keeps whatever the user set, even against the off-media default."""
        jelly = JellyfinServer(_jelly_config(output={"save_with_media": False}))
        folders = [_folder({"SaveTrickplayWithMedia": True})]
        sent = {}

        def fake_request(method, url, **kwargs):
            if method == "POST":
                sent.update(kwargs["json_body"]["LibraryOptions"])
            return MagicMock(status_code=200, json=MagicMock(return_value=folders), raise_for_status=MagicMock())

        with patch.object(JellyfinServer, "_request", side_effect=fake_request):
            jelly.set_vendor_extraction(scan_extraction=True)
        assert sent["ExtractTrickplayImagesDuringLibraryScan"] is True
        assert sent["SaveTrickplayWithMedia"] is True

    def test_check_plugin_installed_caches_trickplay_root(self):
        jelly = JellyfinServer(_jelly_config())
        resp = MagicMock(
            status_code=200,
            json=MagicMock(return_value={"ok": True, "version": "10.11.0.3", "trickplayRoot": "data/trickplay"}),
        )
        with patch.object(JellyfinServer, "_request", return_value=resp):
            jelly.check_plugin_installed()
        assert jelly.offmedia_trickplay_root == "data/trickplay"

    def test_offmedia_trickplay_root_none_when_absent(self):
        jelly = JellyfinServer(_jelly_config())
        resp = MagicMock(status_code=200, json=MagicMock(return_value={"ok": True, "version": "10.11.0.2"}))
        with patch.object(JellyfinServer, "_request", return_value=resp):
            jelly.check_plugin_installed()
        assert jelly.offmedia_trickplay_root is None


class TestRefusedTrickplayRoot:
    """A trickplay folder outside Jellyfin's config folder is refused, never swapped for the default."""

    def test_the_publisher_refuses_it_and_setup_health_says_so(self, tmp_path, fake_jellyfin):
        cfg_dir = tmp_path / "jellyfin-config"
        (cfg_dir / "data").mkdir(parents=True)
        output = {"save_with_media": False, "jellyfin_config_folder": str(cfg_dir)}
        jelly = JellyfinServer(_jelly_config(output=output))
        answers = fake_jellyfin(
            plugin_version="10.11.0.3",
            trickplay_root="../elsewhere",
            folders=[_folder({"SaveTrickplayWithMedia": False}, kind="movies")],
        )
        bundle = BifBundle.for_lookup("/m/Foo.mkv")
        adapter = JellyfinTrickplayAdapter(save_with_media=False, jellyfin_config_folder=str(cfg_dir))

        with patch.object(JellyfinServer, "_request", side_effect=answers):
            payload = jelly.previews_readiness()
            with pytest.raises(ValueError, match="trickplay folder"):
                adapter.compute_output_paths(bundle, jelly, "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d")

        [check] = [c for s in payload["sections"] for c in s["checks"] if c["id"] == "config_folder_writable"]
        assert (check["ok"], check["severity"], check["current"]) == (False, "critical", "wrong trickplay folder")
        assert "'../elsewhere'" in check["reason"]


class TestOffMediaReadiness:
    """Off-media adds a config-dir RW-mount readiness section and makes the
    plugin a hard requirement."""

    @pytest.fixture
    def wire(self, fake_jellyfin):
        def build(*, plugin_ok: bool = True, options: dict | None = None):
            return fake_jellyfin(
                plugin_version="10.11.0.3" if plugin_ok else None,
                trickplay_root="data/trickplay",
                folders=[_folder({"SaveTrickplayWithMedia": False, **(options or {})}, kind="movies")],
            )

        return build

    def _find_check(self, payload, check_id):
        for section in payload["sections"]:
            for check in section["checks"]:
                if check["id"] == check_id:
                    return section, check
        return None, None

    def test_config_folder_writable_section_present_and_ok(self, tmp_path, wire):
        cfg_dir = tmp_path / "jellyfin-config"
        cfg_dir.mkdir()
        (cfg_dir / "data").mkdir()  # the data/ marker — a real Jellyfin config dir
        jelly = JellyfinServer(_jelly_config(output={"save_with_media": False, "jellyfin_config_folder": str(cfg_dir)}))
        with patch.object(JellyfinServer, "_request", side_effect=wire()):
            payload = jelly.previews_readiness()
        _section, check = self._find_check(payload, "config_folder_writable")
        assert check is not None
        assert check["ok"] is True
        assert check["current"] == "writable"

    def test_config_folder_wrong_folder_is_critical(self, tmp_path, wire):
        """Exists + writable but NOT a Jellyfin config dir (no data/, plugins/,
        config/) — e.g. the user pointed it at a media folder or one level too
        deep. Must be caught as critical, mirroring Plex's Media/localhost
        check, instead of silently writing tiles Jellyfin will never read."""
        wrong = tmp_path / "some-media-folder"
        wrong.mkdir()
        (wrong / "Movie.mkv").write_bytes(b"\x00")  # looks like a media dir, not a config dir
        jelly = JellyfinServer(_jelly_config(output={"save_with_media": False, "jellyfin_config_folder": str(wrong)}))
        with patch.object(JellyfinServer, "_request", side_effect=wire()):
            payload = jelly.previews_readiness()
        section, check = self._find_check(payload, "config_folder_writable")
        assert check is not None
        assert check["ok"] is False
        assert check["current"] == "wrong folder"
        assert section["severity"] == "critical"
        assert "doesn't look like" in (check["reason"] or "")

    def test_config_folder_valid_when_only_plugins_marker_present(self, tmp_path, wire):
        """The marker set is lenient — any of data/ | plugins/ | config/ counts,
        so an unusual-but-valid Jellyfin layout isn't falsely flagged."""
        cfg_dir = tmp_path / "jf-cfg-plugins"
        cfg_dir.mkdir()
        (cfg_dir / "plugins").mkdir()  # no data/ yet, but plugins/ proves it's Jellyfin's config
        jelly = JellyfinServer(_jelly_config(output={"save_with_media": False, "jellyfin_config_folder": str(cfg_dir)}))
        with patch.object(JellyfinServer, "_request", side_effect=wire()):
            payload = jelly.previews_readiness()
        _section, check = self._find_check(payload, "config_folder_writable")
        assert check["ok"] is True
        assert check["current"] == "writable"

    def test_config_folder_missing_is_critical(self, tmp_path, wire):
        missing = tmp_path / "does-not-exist"
        jelly = JellyfinServer(_jelly_config(output={"save_with_media": False, "jellyfin_config_folder": str(missing)}))
        with patch.object(JellyfinServer, "_request", side_effect=wire()):
            payload = jelly.previews_readiness()
        section, check = self._find_check(payload, "config_folder_writable")
        assert check is not None
        assert check["ok"] is False
        assert section["severity"] == "critical"

    def test_no_config_folder_section_when_media_adjacent(self, tmp_path, wire):
        jelly = JellyfinServer(_jelly_config())  # default media-adjacent
        with patch.object(JellyfinServer, "_request", side_effect=wire()):
            payload = jelly.previews_readiness()
        _section, check = self._find_check(payload, "config_folder_writable")
        assert check is None

    @pytest.mark.skipif(
        hasattr(os, "geteuid") and os.geteuid() == 0,
        reason="root bypasses filesystem write permission checks (os.access W_OK always True)",
    )
    def test_config_folder_read_only_mount_is_critical(self, tmp_path, wire):
        """A :ro Docker mount is the most common real failure for this feature —
        the probe must catch it as read-only/critical without a test write."""
        cfg_dir = tmp_path / "jellyfin-config-ro"
        cfg_dir.mkdir()
        os.chmod(cfg_dir, 0o555)  # readable + executable, NOT writable
        try:
            jelly = JellyfinServer(
                _jelly_config(output={"save_with_media": False, "jellyfin_config_folder": str(cfg_dir)})
            )
            with patch.object(JellyfinServer, "_request", side_effect=wire()):
                payload = jelly.previews_readiness()
        finally:
            os.chmod(cfg_dir, 0o755)  # restore so tmp cleanup can remove it
        section, check = self._find_check(payload, "config_folder_writable")
        assert check is not None
        assert check["ok"] is False
        assert check["current"] == "read-only"
        assert section["severity"] == "critical"

    def test_config_folder_unset_is_critical(self, tmp_path, wire):
        """Off-media on but no config folder configured is an incomplete setup —
        surface it as critical so Setup Health guides the user to set it."""
        jelly = JellyfinServer(_jelly_config(output={"save_with_media": False}))
        with patch.object(JellyfinServer, "_request", side_effect=wire()):
            payload = jelly.previews_readiness()
        section, check = self._find_check(payload, "config_folder_writable")
        assert check is not None
        assert check["ok"] is False
        assert check["current"] == "unset"
        assert section["severity"] == "critical"

    def test_plugin_required_when_off_media(self, tmp_path, wire):
        """With scan-time extraction on, being off-media is the only thing that can require the plugin."""
        cfg_dir = tmp_path / "jellyfin-config"
        cfg_dir.mkdir()
        jelly = JellyfinServer(_jelly_config(output={"save_with_media": False, "jellyfin_config_folder": str(cfg_dir)}))
        with patch.object(JellyfinServer, "_request", side_effect=wire(plugin_ok=False, options=_SCAN_ON)):
            payload = jelly.previews_readiness()
        _section, check = self._find_check(payload, "plugin_installed")
        assert check["ok"] is False
        assert check["severity"] == "critical"
        assert check["meta"]["plugin_required"] is True
        assert check["meta"]["mode_a_libraries"] == []
        assert "Jellyfin's data folder" in check["reason"]


class TestPathMappedItemResolution:
    """Off-media trickplay REQUIRES the item id; on path-mapped Jellyfin the
    dispatcher passes the LOCAL canonical path, so the resolver must translate
    it to Jellyfin's own path space before the plugin's FindByPath."""

    def test_resolver_translates_local_path_to_remote_for_plugin(self):
        cfg = _jelly_config()
        cfg.path_mappings = [{"remote_prefix": "/jf-media", "local_prefix": "/mnt/media"}]
        jelly = JellyfinServer(cfg)

        seen = {}

        def fake_request(method, path, **kwargs):
            seen["path_param"] = (kwargs.get("params") or {}).get("path")
            return MagicMock(status_code=200, json=MagicMock(return_value={"itemId": "abc123"}))

        with patch.object(JellyfinServer, "_request", side_effect=fake_request):
            item_id = jelly._uncached_resolve_remote_path_to_item_id("/mnt/media/Movies/Foo/Foo.mkv")

        assert item_id == "abc123"
        # The plugin must be queried with the path JELLYFIN indexed, not the local mount.
        assert seen["path_param"] == "/jf-media/Movies/Foo/Foo.mkv"

    def test_resolver_passes_through_when_mappings_present_but_none_match(self):
        # Mappings configured but the path is under none of them → verbatim.
        cfg = _jelly_config()
        cfg.path_mappings = [{"remote_prefix": "/jf-media", "local_prefix": "/mnt/media"}]
        jelly = JellyfinServer(cfg)
        seen = {}

        def fake_request(method, path, **kwargs):
            seen["path_param"] = (kwargs.get("params") or {}).get("path")
            return MagicMock(status_code=200, json=MagicMock(return_value={"itemId": "q"}))

        with patch.object(JellyfinServer, "_request", side_effect=fake_request):
            jelly._uncached_resolve_remote_path_to_item_id("/other/place/Foo.mkv")
        assert seen["path_param"] == "/other/place/Foo.mkv"

    def test_resolver_tries_every_candidate_not_just_first(self):
        """Overlapping mounts yield multiple server-side candidates; the resolver
        must try each (a regression of taking only [0] would miss the indexed one)."""
        cfg = _jelly_config()
        # Both local_prefixes match /mnt/X → two candidates: /jf-a/... then /jf-b/...
        cfg.path_mappings = [
            {"remote_prefix": "/jf-a", "local_prefix": "/mnt"},
            {"remote_prefix": "/jf-b", "local_prefix": "/mnt"},
        ]
        jelly = JellyfinServer(cfg)
        queried = []

        def fake_request(method, path, **kwargs):
            p = (kwargs.get("params") or {}).get("path")
            queried.append(p)
            # First candidate isn't indexed (404); second resolves.
            if p == "/jf-b/Movies/Foo.mkv":
                return MagicMock(status_code=200, json=MagicMock(return_value={"itemId": "found"}))
            return MagicMock(status_code=404, json=MagicMock(return_value={}))

        # The 404 candidate falls through to the base resolver; stub it to None
        # so the loop cleanly advances to the next candidate.
        with (
            patch.object(JellyfinServer, "_request", side_effect=fake_request),
            patch(
                "media_preview_generator.servers._embyish.EmbyApiClient._uncached_resolve_remote_path_to_item_id",
                return_value=None,
            ),
        ):
            item_id = jelly._uncached_resolve_remote_path_to_item_id("/mnt/Movies/Foo.mkv")

        assert item_id == "found"
        assert queried == ["/jf-a/Movies/Foo.mkv", "/jf-b/Movies/Foo.mkv"]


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


def _bridge_resp(status, body=None, *, json_error=False):
    resp = MagicMock(status_code=status)
    if json_error:
        resp.json.side_effect = ValueError("no JSON")
    else:
        resp.json.return_value = body
    return resp


class TestBridgeInfo:
    """``get_bridge_info``: installed/outdated vs not installed vs unreachable (drives the markers capability)."""

    def test_ping_ok_reports_version_and_features(self, make_server):
        server = make_server()
        server._request = MagicMock(
            return_value=_bridge_resp(
                200,
                {
                    "plugin": "MediaPreviewBridge",
                    "version": "10.11.1.0",
                    "ok": True,
                    "features": ["trickplay", "markers"],
                },
            )
        )
        assert server.get_bridge_info() == {
            "installed": True,
            "version": "10.11.1.0",
            "features": ["trickplay", "markers"],
        }
        server._request.assert_called_once_with("GET", "/MediaPreviewBridge/Ping", timeout=10)

    def test_old_plugin_without_features_reports_empty_features(self, make_server):
        server = make_server()
        server._request = MagicMock(return_value=_bridge_resp(200, {"version": "10.11.0.3", "ok": True}))
        assert server.get_bridge_info() == {"installed": True, "version": "10.11.0.3", "features": []}

    @pytest.mark.parametrize(
        ("resp", "expected_installed"),
        [
            pytest.param(_bridge_resp(404, None, json_error=True), False, id="404-no-plugin"),
            pytest.param(_bridge_resp(200, None, json_error=True), False, id="200-not-json"),
            pytest.param(_bridge_resp(200, ["not", "a", "dict"]), False, id="200-json-list"),
            pytest.param(
                _bridge_resp(200, {"version": "x", "ok": False, "features": ["markers"]}), False, id="ok-false"
            ),
        ],
    )
    def test_not_installed_shapes(self, make_server, resp, expected_installed):
        server = make_server()
        server._request = MagicMock(return_value=resp)
        info = server.get_bridge_info()
        assert info is not None
        assert info["installed"] is expected_installed

    def test_features_not_a_list_is_empty(self, make_server):
        server = make_server()
        server._request = MagicMock(return_value=_bridge_resp(200, {"version": "1", "ok": True, "features": "markers"}))
        assert server.get_bridge_info()["features"] == []

    @pytest.mark.parametrize(
        ("side_effect", "status"),
        [
            pytest.param(requests.ConnectionError("refused"), None, id="connection-error"),
            pytest.param(requests.Timeout("slow"), None, id="timeout"),
            # Jellyfin answers 503 to every route while it starts up: that's "can't reach", not "no plugin".
            pytest.param(None, 503, id="503-starting-up"),
            pytest.param(None, 500, id="500"),
        ],
    )
    def test_unreachable_is_none(self, make_server, side_effect, status):
        server = make_server()
        server._request = MagicMock(side_effect=side_effect, return_value=_bridge_resp(status, None, json_error=True))
        assert server.get_bridge_info() is None


class TestBridgeMarkers:
    """Marker push/read/delete against the Bridge plugin, and the core /MediaSegments read."""

    def test_get_bridge_markers_returns_stored_segments(self, make_server):
        server = make_server()
        body = {
            "itemId": "abc",
            "fileSize": 123,
            # Stale segments are still returned, served or not.
            "stale": True,
            "segments": [{"type": "Intro", "startTicks": 1, "endTicks": 2}, "junk"],
        }
        server._request = MagicMock(return_value=_bridge_resp(200, body))
        assert server.get_bridge_markers("abc") == [{"type": "Intro", "startTicks": 1, "endTicks": 2}]
        server._request.assert_called_once_with("GET", "/MediaPreviewBridge/Markers/abc")

    def test_get_bridge_markers_route_missing_means_nothing_stored(self, make_server):
        # A plugin without the markers feature (or none at all) can't have stored anything for us.
        server = make_server()
        server._request = MagicMock(return_value=_bridge_resp(404, None, json_error=True))
        assert server.get_bridge_markers("abc") == []

    @pytest.mark.parametrize(
        ("side_effect", "resp"),
        [
            pytest.param(None, _bridge_resp(404, {"error": "item not found"}), id="item-not-found"),
            pytest.param(None, _bridge_resp(500, None, json_error=True), id="500"),
            pytest.param(None, _bridge_resp(401, None, json_error=True), id="401"),
            pytest.param(None, _bridge_resp(200, None, json_error=True), id="200-not-json"),
            pytest.param(None, _bridge_resp(200, ["x"]), id="200-json-list"),
            pytest.param(None, _bridge_resp(200, {"segments": "x"}), id="segments-not-a-list"),
            pytest.param(requests.ConnectionError("x"), None, id="connection-error"),
        ],
    )
    def test_get_bridge_markers_unknown_is_none(self, make_server, side_effect, resp):
        server = make_server()
        server._request = MagicMock(side_effect=side_effect, return_value=resp)
        assert server.get_bridge_markers("abc") is None
        assert server.get_bridge_marker_state("abc") is None

    @pytest.mark.parametrize(
        ("body", "expected"),
        [
            pytest.param(
                {"itemId": "abc", "fileSize": 655778272, "stale": True, "segments": [{"type": "Intro"}, 3]},
                {"segments": [{"type": "Intro"}], "fileSize": 655778272, "stale": True},
                id="stale-with-size",
            ),
            # Jellyfin drops null values from JSON, so a push without a size has no fileSize key at all.
            pytest.param(
                {"itemId": "abc", "stale": False, "segments": []},
                {"segments": [], "fileSize": None, "stale": False},
                id="no-size",
            ),
            pytest.param(
                {"segments": [], "fileSize": "12", "stale": "true"},
                {"segments": [], "fileSize": None, "stale": False},
                id="odd-types",
            ),
        ],
    )
    def test_get_bridge_marker_state(self, make_server, body, expected):
        server = make_server()
        server._request = MagicMock(return_value=_bridge_resp(200, body))
        assert server.get_bridge_marker_state("abc") == expected
        server._request.assert_called_once_with("GET", "/MediaPreviewBridge/Markers/abc")

    def test_get_bridge_marker_state_route_missing_is_empty(self, make_server):
        server = make_server()
        server._request = MagicMock(return_value=_bridge_resp(404, None, json_error=True))
        assert server.get_bridge_marker_state("abc") == {"segments": [], "fileSize": None, "stale": False}

    def test_put_bridge_markers_sends_segments_and_file_size(self, make_server):
        server = make_server()
        ok = MagicMock(status_code=200)
        server._request = MagicMock(return_value=ok)
        segments = [{"type": "Intro", "startTicks": 1, "endTicks": 2}]
        assert server.put_bridge_markers("abc", segments, file_size=987654321) is ok
        server._request.assert_called_once_with(
            "POST", "/MediaPreviewBridge/Markers/abc", json_body={"segments": segments, "fileSize": 987654321}
        )

    def test_put_bridge_markers_omits_unknown_file_size(self, make_server):
        server = make_server()
        server._request = MagicMock(return_value=MagicMock(status_code=200))
        segments = [{"type": "Outro", "startTicks": 3, "endTicks": 4}]
        server.put_bridge_markers("abc", segments)
        server._request.assert_called_once_with(
            "POST", "/MediaPreviewBridge/Markers/abc", json_body={"segments": segments}
        )

    def test_delete_bridge_markers(self, make_server):
        server = make_server()
        gone = MagicMock(status_code=204)
        server._request = MagicMock(return_value=gone)
        assert server.delete_bridge_markers("abc") is gone
        server._request.assert_called_once_with("DELETE", "/MediaPreviewBridge/Markers/abc")

    def test_get_media_segments(self, make_server):
        server = make_server()
        body = {"Items": [{"Type": "Intro", "StartTicks": 1, "EndTicks": 2}, 7], "TotalRecordCount": 1}
        server._request = MagicMock(return_value=_bridge_resp(200, body))
        assert server.get_media_segments("abc") == [{"Type": "Intro", "StartTicks": 1, "EndTicks": 2}]
        server._request.assert_called_once_with("GET", "/MediaSegments/abc")

    @pytest.mark.parametrize(
        ("side_effect", "resp"),
        [
            pytest.param(None, _bridge_resp(404, None, json_error=True), id="404"),
            pytest.param(None, _bridge_resp(200, None, json_error=True), id="200-not-json"),
            pytest.param(None, _bridge_resp(200, ["x"]), id="200-json-list"),
            pytest.param(None, _bridge_resp(200, {"Items": {}}), id="items-not-a-list"),
            pytest.param(requests.Timeout("x"), None, id="timeout"),
        ],
    )
    def test_get_media_segments_unknown_is_none(self, make_server, side_effect, resp):
        server = make_server()
        server._request = MagicMock(side_effect=side_effect, return_value=resp)
        assert server.get_media_segments("abc") is None

    @pytest.mark.parametrize(
        ("call_it", "request_args"),
        [
            pytest.param(lambda s, i: s.get_bridge_marker_state(i), ("GET", "/MediaPreviewBridge/Markers/{q}"), id="get"),
            pytest.param(lambda s, i: s.put_bridge_markers(i, []), ("POST", "/MediaPreviewBridge/Markers/{q}"), id="post"),
            pytest.param(lambda s, i: s.delete_bridge_markers(i), ("DELETE", "/MediaPreviewBridge/Markers/{q}"), id="delete"),
            pytest.param(lambda s, i: s.get_media_segments(i), ("GET", "/MediaSegments/{q}"), id="segments"),
        ],
    )  # fmt: skip
    def test_item_ids_are_quoted_into_the_url(self, make_server, call_it, request_args):
        # Ids arrive from webhook hints and API callers: "../" or "?" must not reach another Jellyfin route.
        server = make_server()
        server._request = MagicMock(return_value=_bridge_resp(200, {"segments": [], "Items": []}))
        call_it(server, "../System/Restart?x=")
        method, path = request_args
        assert server._request.call_args.args == (method, path.format(q="..%2FSystem%2FRestart%3Fx%3D"))

    @pytest.mark.parametrize(
        ("side_effect", "resp", "raises"),
        [
            pytest.param(requests.Timeout("x"), None, True, id="timeout"),
            pytest.param(requests.ConnectionError("x"), None, True, id="refused"),
            pytest.param(None, _bridge_resp(404, None, json_error=True), False, id="404"),
            pytest.param(None, _bridge_resp(200, None, json_error=True), False, id="200-not-json"),
        ],
    )
    def test_raise_no_answer_raises_only_when_jellyfin_gave_no_http_answer(
        self, make_server, side_effect, resp, raises
    ):
        server = make_server()
        server._request = MagicMock(side_effect=side_effect, return_value=resp)
        if raises:
            with pytest.raises(type(side_effect)):
                server.get_media_segments("abc", raise_no_answer=True)
        else:
            assert server.get_media_segments("abc", raise_no_answer=True) is None


class TestPluginNames:
    """``get_plugin_names`` on Jellyfin (``GET /Plugins`` needs an administrator there)."""

    def test_lists_the_installed_plugin_names(self, make_server):
        server = make_server()
        body = [{"Name": "Intro Skipper", "Version": "1.10.11.4"}, {"Name": "TheIntroDB", "Version": "1.1.0.1"}]
        server._request = MagicMock(return_value=_bridge_resp(200, body))
        assert server.get_plugin_names() == ["Intro Skipper", "TheIntroDB"]
        server._request.assert_called_once_with("GET", "/Plugins", timeout=10)

    @pytest.mark.parametrize(
        ("side_effect", "resp"),
        [
            pytest.param(None, _bridge_resp(403, None, json_error=True), id="403-not-admin"),
            pytest.param(None, _bridge_resp(503, None, json_error=True), id="503-starting"),
            pytest.param(requests.ConnectionError("x"), None, id="unreachable"),
        ],
    )
    def test_unknown_is_none(self, make_server, side_effect, resp):
        server = make_server()
        server._request = MagicMock(side_effect=side_effect, return_value=resp)
        assert server.get_plugin_names() is None


class TestBridgeAccess:
    """Markers capability input: whether our credentials may use the admin-only Bridge markers routes."""

    @pytest.mark.parametrize(
        ("side_effect", "resp", "expected"),
        [
            pytest.param(None, _bridge_resp(404, {"error": "item not found"}), "ok", id="authorised-404"),
            pytest.param(None, _bridge_resp(200, {"segments": []}), "ok", id="authorised-200"),
            pytest.param(None, _bridge_resp(403, None, json_error=True), "forbidden", id="403-not-admin"),
            pytest.param(None, _bridge_resp(401, None, json_error=True), "unauthorized", id="401-bad-credentials"),
            pytest.param(None, _bridge_resp(404, None, json_error=True), None, id="bare-404-no-route"),
            pytest.param(None, _bridge_resp(404, {"title": "Not Found"}), None, id="404-problem-details"),
            pytest.param(None, _bridge_resp(500, None, json_error=True), None, id="500"),
            pytest.param(requests.Timeout("x"), None, None, id="timeout"),
        ],
    )
    def test_get_bridge_markers_access(self, make_server, side_effect, resp, expected):
        server = make_server()
        server._request = MagicMock(side_effect=side_effect, return_value=resp)
        assert server.get_bridge_markers_access() == expected
        server._request.assert_called_once_with(
            "GET", "/MediaPreviewBridge/Markers/ffffffffffffffffffffffffffffffff", timeout=10
        )


class TestJellyfinMarkersReadiness:
    """Intro & Credits on Jellyfin's Setup Health card.

    Jellyfin already has a plugin row and the install controls key on ``section.id === 'plugin'`` reading its
    FIRST check's ``current``. So the feature escalates that row rather than adding a second one, and only
    "the plugin is too old" is a new row.
    """

    MARKERS_ON = {"enabled": True, "library_ids": None}
    MARKERS_OFF = {"enabled": False, "library_ids": None}

    @pytest.fixture(autouse=True)
    def _use_fake_jellyfin(self, fake_jellyfin):
        self._fake_jellyfin = fake_jellyfin

    def _wire(self, *, plugin_installed: bool, mode_a: bool | None = None):
        """Every probe previews_readiness makes, with the plugin and the library mode as asked.

        ``mode_a`` defaults to the mode this app recommends for the plugin state, so a test that says
        nothing about libraries gets healthy library rows and an ``overall_ok`` that means the markers rows.
        """
        if mode_a is None:
            mode_a = plugin_installed
        return self._fake_jellyfin(
            plugin_version="10.11.0.3" if plugin_installed else None,
            folders=[_folder(None if mode_a else _SCAN_ON)],
        )

    def _readiness(
        self,
        markers: dict,
        capability: dict,
        *,
        plugin_installed: bool,
        mode_a: bool | None = None,
        calls: list | None = None,
        server=None,
    ):
        def status_payload(live, config):
            if calls is not None:
                calls.append((live, config.id))
            return {
                "server_id": config.id,
                "server_type": "jellyfin",
                "enabled": True,
                "settings": {},
                "capability": capability,
                "can_show": ["intro", "credits", "recap", "preview"],
                "libraries": [],
            }

        jelly = server if server is not None else JellyfinServer(_jelly_config(markers=markers))
        with (
            patch.object(
                JellyfinServer, "_request", side_effect=self._wire(plugin_installed=plugin_installed, mode_a=mode_a)
            ),
            patch("media_preview_generator.markers.inspect.server_status_payload", status_payload),
        ):
            return jelly.previews_readiness()

    @staticmethod
    def _capability(state: str, **details) -> dict:
        return {"state": state, "message": "", "details": details, "warning": ""}

    @staticmethod
    def _plugin_section(payload: dict) -> dict:
        sections = [s for s in payload["sections"] if s["id"] == "plugin"]
        assert len(sections) == 1, f"expected exactly one plugin section, got {len(sections)}"
        return sections[0]

    def test_feature_off_leaves_the_plugin_row_alone_and_adds_the_one_row(self):
        """P-R6 + "no second plugin row": the off state changes nothing about the previews plugin row."""
        payload = self._readiness(self.MARKERS_OFF, self._capability("ready"), plugin_installed=True)

        section = self._plugin_section(payload)
        assert [c["id"] for c in section["checks"]] == ["plugin_installed"]
        # Untouched: previews-only severity, and the previews wording.
        assert section["checks"][0]["severity"] == "info"
        assert section["checks"][0]["tooltip"] == "Optional plugin for instant preview activation"
        markers = next(s for s in payload["sections"] if s["id"] == "markers")
        assert [c["id"] for c in markers["checks"]] == ["markers_off"]
        assert markers["checks"][0]["severity"] == "recommended"
        assert markers["checks"][0]["ok"] is True

    def test_feature_on_escalates_the_existing_row_instead_of_adding_one(self):
        """Plugin missing on a Mode B server: advisory for previews, a blocker once markers are on."""
        calls: list = []
        jelly = JellyfinServer(_jelly_config(markers=self.MARKERS_ON))

        payload = self._readiness(
            self.MARKERS_ON, self._capability("needs_plugin"), plugin_installed=False, calls=calls, server=jelly
        )

        # The status is asked for THIS live client and THIS server's config — passing None would take
        # ``_preview_capability``'s "couldn't set up a connection" branch and mis-word the row below.
        assert calls == [(jelly, "jelly-1")]
        section = self._plugin_section(payload)
        assert [c["id"] for c in section["checks"]] == ["plugin_installed"]
        row = section["checks"][0]
        assert row["severity"] == "critical"
        assert row["ok"] is False
        # The install controls read this exact value off the section's FIRST check.
        assert row["current"] == "not installed"
        assert row["recommended"] == "installed"
        assert row["label"] == "Plugin required: not installed"
        assert row["reason"].startswith("Without it, nothing can send markers to this server.")
        assert row["tooltip"] == (
            "Jellyfin takes intro and credits markers only through this plugin. Installing it restarts Jellyfin."
        )
        assert row["actions"]["enable"]["action"] == "install_plugin"
        # ...and it is this row that fails the card, not some other probe in the wiring.
        failing = [
            c["id"]
            for s in payload["sections"]
            for c in s["checks"]
            if c["ok"] is False and c["severity"] == "critical"
        ]
        assert failing == ["plugin_installed"]
        assert payload["overall_ok"] is False
        # No second plugin row, and no "off" row on a server that has the feature on.
        assert [s["id"] for s in payload["sections"] if s["id"] == "markers"] == []

    def test_feature_off_with_plugin_missing_stays_advisory(self):
        """The same Mode B server without markers keeps today's behaviour exactly."""
        payload = self._readiness(self.MARKERS_OFF, self._capability("ready"), plugin_installed=False)

        row = self._plugin_section(payload)["checks"][0]
        assert row["severity"] == "info"
        assert row["ok"] is True
        assert row["label"] == "Activates on next scan"
        assert row["recommended"] == "installed (optional)"
        assert payload["overall_ok"] is True

    def test_markers_reason_is_added_to_the_previews_reason_not_instead_of_it(self):
        """A Mode A server with markers on has two reasons to install the plugin; it must read both."""
        payload = self._readiness(
            self.MARKERS_ON, self._capability("needs_plugin"), plugin_installed=False, mode_a=True
        )

        reason = self._plugin_section(payload)["checks"][0]["reason"]
        assert reason.startswith("Without it, nothing can send markers to this server.")
        assert "scan-time extraction is off on: Movies" in reason

    def test_installed_plugin_with_markers_support_passes_as_a_required_row(self):
        payload = self._readiness(
            self.MARKERS_ON, self._capability("ready", plugin_version="10.11.0.3"), plugin_installed=True
        )

        section = self._plugin_section(payload)
        assert [c["id"] for c in section["checks"]] == ["plugin_installed"]
        row = section["checks"][0]
        assert row["ok"] is True
        # Critical + ok renders as a passing "Required" row; info would be dropped by _partitionChecks.
        assert row["severity"] == "critical"
        assert row["current"] == "10.11.0.3"
        assert payload["overall_ok"] is True

    def test_outdated_plugin_adds_a_recommended_row_and_leaves_the_first_check_intact(self):
        payload = self._readiness(
            self.MARKERS_ON,
            self._capability("plugin_outdated", plugin_version="1.2.0"),
            plugin_installed=True,
        )

        checks = self._plugin_section(payload)["checks"]
        assert [c["id"] for c in checks] == ["plugin_installed", "markers_plugin_outdated"]
        # The install controls' convention: first check, ``current`` is a version (not "not installed").
        assert checks[0]["current"] == "10.11.0.3"
        assert checks[0]["ok"] is True
        outdated = checks[1]
        assert outdated["label"] == "The plugin is too old for intro and credits markers"
        assert outdated["severity"] == "recommended"
        assert outdated["ok"] is False
        assert (outdated["current"], outdated["recommended"]) == ("1.2.0", "newest")
        assert outdated["reason"] == "Previews still work. Markers wait until it's updated."
        assert outdated["tooltip"] == (
            "This version of the plugin can't take intro and credits markers. Updating installs the newest version."
        )
        # Not "install_plugin": the plugin IS installed, so the card's install-convergence poll would report
        # success on its first read, while Jellyfin is still restarting.
        assert outdated["actions"]["enable"]["action"] == "update_plugin"
        # Pinned, not inferred: the recommended value is a word, and servers.js would guess from truthiness.
        assert outdated["fix_action"] == "enable"
        # A recommendation never turns the card's header red.
        assert payload["overall_ok"] is True

    def test_outdated_plugin_without_a_version_says_so(self):
        payload = self._readiness(self.MARKERS_ON, self._capability("plugin_outdated"), plugin_installed=True)

        outdated = self._plugin_section(payload)["checks"][1]
        assert outdated["current"] == "unknown"

    @pytest.mark.parametrize("state", ["unreachable", "misconfigured", "unknown"])
    def test_an_unreadable_capability_adds_no_markers_row(self, state):
        """The plugin row still escalates (the feature is on), but nothing is claimed about the build."""
        payload = self._readiness(self.MARKERS_ON, self._capability(state), plugin_installed=True)

        checks = self._plugin_section(payload)["checks"]
        assert [c["id"] for c in checks] == ["plugin_installed"]
        assert checks[0]["severity"] == "critical"

    @pytest.mark.parametrize(
        ("state", "installed", "marker_rows"),
        [
            ("needs_plugin", False, []),
            ("ready", True, []),
            ("plugin_outdated", True, ["markers_plugin_outdated"]),
            ("unknown", True, []),
        ],
    )
    def test_no_marker_row_is_ever_severity_info(self, state, installed, marker_rows):
        payload = self._readiness(
            self.MARKERS_ON, self._capability(state, plugin_version="1.2.0"), plugin_installed=installed
        )

        rows = [c for s in payload["sections"] for c in s["checks"] if c["id"].startswith("markers_")]
        assert [row["id"] for row in rows] == marker_rows
        assert [row["severity"] for row in rows] == ["recommended"] * len(marker_rows)
        # With the feature on, the plugin row is required — never an info row the card would drop.
        assert self._plugin_section(payload)["checks"][0]["severity"] == "critical"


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
