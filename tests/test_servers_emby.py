"""Tests for the Emby server client."""

from __future__ import annotations

import json
import re
from unittest.mock import MagicMock, call, patch

import pytest
import requests

from media_preview_generator.servers import (
    ConnectionResult,
    EmbyServer,
    JellyfinServer,
    Library,
    MediaItem,
    ServerConfig,
    ServerType,
    WebhookEvent,
)

_DEFAULT_AUTH = {"method": "api_key", "api_key": "k"}
_SENTINEL = object()


def _emby_config(
    *,
    server_id: str = "emby-1",
    name: str = "Test Emby",
    auth=_SENTINEL,
    libraries: list[Library] | None = None,
    url: str = "http://emby:8096",
    markers: dict | None = None,
) -> ServerConfig:
    """Build a ServerConfig with a sensible default auth dict.

    ``auth=_SENTINEL`` means "use the populated default"; passing an
    explicit ``{}`` is honoured so tests can assert behaviour with
    no credentials.
    """
    if auth is _SENTINEL:
        auth = dict(_DEFAULT_AUTH)
    return ServerConfig(
        id=server_id,
        type=ServerType.EMBY,
        name=name,
        enabled=True,
        url=url,
        auth=auth,
        libraries=libraries or [],
        markers=markers or {},
    )


@pytest.fixture
def emby():
    return EmbyServer(_emby_config())


@pytest.fixture
def make_server():
    """Build an :class:`EmbyServer` with an explicit ``token``/``user_id`` auth shape.

    ``user_id=None`` exercises the ``/Items?Ids=`` fallback path; a truthy
    ``user_id`` exercises the per-user ``/Users/{id}/Items/{id}`` endpoint.
    """

    def _make(*, user_id=None):
        return EmbyServer(_emby_config(auth={"token": "t", "user_id": user_id}))

    return _make


@pytest.fixture(params=["emby", "jellyfin"])
def family(request):
    """Build an Emby or a Jellyfin server; the two share ``EmbyApiClient``, so the behaviour they inherit is
    checked on both.

    Call it with ``auth=...``, ``url=...``, ``libraries=...`` or ``user_id=...`` (which sets a ``token``/``user_id``
    auth shape); any other argument goes to ``ServerConfig``.
    ``family.cls`` is the server class.
    """
    server_cls, server_type = (
        (EmbyServer, ServerType.EMBY) if request.param == "emby" else (JellyfinServer, ServerType.JELLYFIN)
    )

    def build(*, auth=_SENTINEL, url="http://media:8096", user_id=_SENTINEL, libraries=(), **config):
        if user_id is not _SENTINEL:
            auth = {"token": "t", "user_id": user_id}
        elif auth is _SENTINEL:
            auth = dict(_DEFAULT_AUTH)
        return server_cls(
            ServerConfig(
                id=f"{request.param}-1",
                type=server_type,
                name=f"Test {request.param}",
                enabled=True,
                url=url,
                auth=auth,
                libraries=list(libraries),
                **config,
            )
        )

    build.cls = server_cls
    return build


class TestTokenExtraction:
    def test_api_key(self, family):
        s = family(auth={"method": "api_key", "api_key": "abc"})
        assert s._token() == "abc"

    def test_access_token_from_password_flow(self):
        s = EmbyServer(_emby_config(auth={"method": "password", "access_token": "tok", "user_id": "u"}))
        assert s._token() == "tok"
        assert s._user_id() == "u"

    def test_legacy_token_field(self):
        s = EmbyServer(_emby_config(auth={"token": "legacy"}))
        assert s._token() == "legacy"

    def test_no_auth_returns_empty_string(self, family):
        s = family(auth={})
        assert s._token() == ""


class TestScheduledTrickplayState:
    """The readiness card reads every key of the answer, so each way the probe can come up empty returns them all."""

    NOT_FOUND = {"found": False, "task_id": "", "triggers_count": 0, "state": "", "description": ""}

    @pytest.mark.parametrize(
        ("answer", "error"),
        [
            pytest.param(requests.ConnectionError("refused"), "ConnectionError: refused", id="no-answer"),
            pytest.param(MagicMock(status_code=404), "HTTP 404", id="http-error"),
            pytest.param(
                MagicMock(status_code=200, json=MagicMock(side_effect=ValueError("cut off"))),
                "bad JSON: cut off",
                id="bad-json",
            ),
            pytest.param(
                MagicMock(status_code=200, json=MagicMock(return_value={"Items": []})),
                "unexpected /ScheduledTasks shape",
                id="not-a-list",
            ),
            pytest.param(
                MagicMock(status_code=200, json=MagicMock(return_value=[{"Key": "Another"}])), "", id="no-such-task"
            ),
        ],
    )
    def test_an_empty_probe_says_why(self, family, answer, error):
        server = family()
        with patch.object(family.cls, "_request", side_effect=[answer]):
            assert server.get_scheduled_trickplay_state() == {**self.NOT_FOUND, "error": error}


class TestRequestUrlConstruction:
    """_request builds the HTTP URL by
    concatenating ``url.rstrip('/') + path``. Every test in TestTestConnection
    / TestListLibraries / TestResolveItemToRemotePath mocks _request itself,
    so a URL-construction bug inside _request (e.g. doubled prefix, missing
    slash, dropped path segment) would slip through every other test in this
    file. Mock at the next layer down — ``requests.request`` — and assert the
    URL we actually send.
    """

    def _capture_request(self, emby):
        """Patch the Session.request the client uses and return the call list.

        The client now goes through ``self._get_session().request(...)`` for
        HTTP keep-alive across the dozens of round-trips a single scan makes,
        so the patch target is the per-client Session, not the module-level
        ``requests.request``.
        """
        captured: list[dict] = []

        def fake_request(method, url, **kwargs):
            captured.append({"method": method, "url": url, **kwargs})
            response = MagicMock()
            response.json.return_value = {"Items": []}
            response.raise_for_status.return_value = None
            return response

        # Force the lazy session init now so we have a concrete object to
        # patch — _get_session() is otherwise called inside _request and
        # we'd be patching after the call.
        session = emby._get_session()
        return captured, patch.object(session, "request", side_effect=fake_request)

    def test_url_is_base_plus_path_no_doubled_prefix(self, emby):
        """url='http://emby:8096' + path='/System/Info' → exact base+path."""
        captured, ctx = self._capture_request(emby)
        with ctx:
            emby._request("GET", "/System/Info")
        assert len(captured) == 1
        assert captured[0]["url"] == "http://emby:8096/System/Info", (
            f"URL was {captured[0]['url']!r}; doubled-prefix or rstrip regression"
        )
        assert "//" not in captured[0]["url"].split("://", 1)[1]

    def test_url_strips_trailing_slash_on_base(self):
        """url='http://emby:8096/' (trailing slash) must NOT produce '//' in path."""
        from media_preview_generator.servers.emby import EmbyServer

        srv = EmbyServer(_emby_config(url="http://emby:8096/"))
        captured, ctx = self._capture_request(srv)
        with ctx:
            srv._request("GET", "/Items")
        assert captured[0]["url"] == "http://emby:8096/Items", (
            f"trailing-slash url produced {captured[0]['url']!r} — strip regression"
        )

    def test_x_emby_token_header_is_set_from_config_token(self, emby):
        """The X-Emby-Token header MUST be present and equal to the configured token.
        A regression that drops the header would silently fail every authed call."""
        captured, ctx = self._capture_request(emby)
        with ctx:
            emby._request("GET", "/System/Info")
        headers = captured[0].get("headers") or {}
        assert headers.get("X-Emby-Token") == emby._token(), f"X-Emby-Token missing/wrong in headers: {headers!r}"
        assert headers.get("Accept") == "application/json"

    def test_modern_authorization_header_carries_token(self, emby):
        """Every authed call MUST also send the modern ``Authorization: MediaBrowser
        Token="..."`` header. Jellyfin 12.0 disables the legacy X-Emby-Token, so an
        X-Emby-Token-only request 401s there — the #282 regression. The token value
        must appear inside the header, not just the scheme."""
        captured, ctx = self._capture_request(emby)
        with ctx:
            emby._request("GET", "/System/Info")
        headers = captured[0].get("headers") or {}
        auth = headers.get("Authorization", "")
        assert auth.startswith("MediaBrowser "), f"Authorization not MediaBrowser scheme: {auth!r}"
        assert f'Token="{emby._token()}"' in auth, f"token not carried in Authorization: {auth!r}"
        assert 'DeviceId="' in auth, f"DeviceId component missing: {auth!r}"

    @pytest.mark.parametrize("verify_ssl", [True, False])
    def test_the_ssl_verification_setting_reaches_the_request(self, family, verify_ssl):
        """Off: a server with a self-signed certificate still works. On: a wrong certificate must stop the request."""
        server = family(url="https://media:8920", verify_ssl=verify_ssl)
        captured, ctx = self._capture_request(server)
        with ctx:
            server._request("GET", "/System/Info")
        assert captured[0]["verify"] is verify_ssl

    @pytest.mark.parametrize(("override", "sent"), [(None, 45), (60, 60)])
    def test_the_configured_timeout_is_used_unless_the_call_brings_its_own(self, family, override, sent):
        server = family(timeout=45)
        captured, ctx = self._capture_request(server)
        with ctx:
            server._request("GET", "/Items", timeout=override)
        assert captured[0]["timeout"] == sent

    def test_session_is_reused_across_calls(self, emby):
        """All requests share one Session so HTTP keep-alive amortises the
        TCP+TLS handshake across the dozens of /Items round-trips a single
        scan makes. A regression that reverted to per-call ``requests.request``
        would silently re-handshake every call and add seconds of dead wall
        time to a 500-item scan."""
        first = emby._get_session()
        second = emby._get_session()
        assert first is second, "Session must be reused across calls"

    def test_get_session_is_thread_safe_under_concurrent_cold_hits(self, emby):
        """N parallel workers cold-hitting ``_get_session`` MUST get
        the same Session — task #50.

        Pre-fix the lazy ``if self._session is None: self._session =
        requests.Session()`` guard had no lock, so 16 concurrent
        workers all saw ``None`` and all created their own Session.
        Less impactful than Plex (Sessions don't reach out at
        construction) but still wrong, and the lock is virtually free
        on the hot path via double-checked locking.

        Pin: across 16 concurrent ``_get_session`` calls, exactly ONE
        Session object is constructed and every caller gets the same
        instance.
        """
        import threading

        # Force a cold-start state for this test.
        emby._session = None
        sessions: list[object] = []
        ready = threading.Event()

        def grab_session():
            ready.wait(timeout=2)
            sessions.append(emby._get_session())

        threads = [threading.Thread(target=grab_session) for _ in range(16)]
        for t in threads:
            t.start()
        ready.set()
        for t in threads:
            t.join(timeout=5)

        # Exactly one Session instance should be visible across all
        # threads — id() comparison rules out value-equal-but-distinct
        # objects which would still leak.
        unique_ids = {id(s) for s in sessions}
        assert len(unique_ids) == 1, (
            f"Expected exactly 1 Session across 16 concurrent cold-hits; "
            f"got {len(unique_ids)} distinct instances. The lazy-init lock regressed."
        )


class TestTestConnection:
    def test_success(self, family):
        with patch.object(family.cls, "_request") as req:
            response = MagicMock()
            response.json.return_value = {"Id": "abc123", "ServerName": "Office Server", "Version": "4.9.0"}
            response.raise_for_status.return_value = None
            req.return_value = response

            result = family().test_connection()

        assert isinstance(result, ConnectionResult)
        assert result.ok is True
        assert result.server_id == "abc123"
        assert result.server_name == "Office Server"
        assert result.version == "4.9.0"

    def test_missing_url(self, family):
        s = family(url="")
        # Patch _request so we can prove the short-circuit didn't pay
        # for a network call before bailing.
        with patch.object(family.cls, "_request") as req:
            result = s.test_connection()

        # Production format: "<Vendor> URL is required".
        assert not result.ok
        req.assert_not_called()
        assert re.search(r"\bURL\b", result.message), (
            f"missing-URL error must mention 'URL' as a word, got {result.message!r}"
        )
        assert "required" in result.message.lower()

    def test_missing_token(self, family):
        s = family(auth={})
        with patch.object(family.cls, "_request") as req:
            result = s.test_connection()

        # Production format: "<Vendor> access token / API key is required".
        assert not result.ok
        req.assert_not_called()
        assert re.search(r"\b(token|API key)\b", result.message, re.IGNORECASE), (
            f"missing-token error must mention 'token' or 'API key', got {result.message!r}"
        )
        assert "required" in result.message.lower()

    def test_unauthorized(self, family):
        with patch.object(family.cls, "_request") as req:
            err_response = MagicMock(status_code=401)
            err = requests.exceptions.HTTPError(response=err_response)
            response = MagicMock()
            response.raise_for_status.side_effect = err
            req.return_value = response

            result = family().test_connection()

        # Production format: "<Vendor> rejected the access token (401)".
        assert not result.ok
        assert req.call_count == 1, "401 path must hit _request once"
        assert re.search(r"\b401\b", result.message), f"expected '401' as a standalone token in {result.message!r}"
        assert "rejected" in result.message.lower(), f"401 must say the token was rejected, got {result.message!r}"

    def test_timeout(self, family):
        with patch.object(family.cls, "_request") as req:
            req.side_effect = requests.exceptions.Timeout()

            result = family().test_connection()

        # Production format: "Connection to <url> timed out".
        assert not result.ok
        assert req.call_count == 1, "timeout path must have hit _request"
        assert re.search(r"\btimed out\b", result.message, re.IGNORECASE), (
            f"timeout message must contain 'timed out' as a phrase, got {result.message!r}"
        )


class TestListLibraries:
    def test_maps_virtual_folders_to_library_objects(self, emby):
        with patch.object(EmbyServer, "_request") as req:
            response = MagicMock()
            response.json.return_value = [
                {
                    "Name": "Movies",
                    "ItemId": "1",
                    "Locations": ["/em-media/Movies"],
                    "CollectionType": "movies",
                },
                {
                    "Name": "TV Shows",
                    "ItemId": "2",
                    "Locations": ["/em-media/TV"],
                    "CollectionType": "tvshows",
                },
            ]
            response.raise_for_status.return_value = None
            req.return_value = response

            libs = emby.list_libraries()

        assert len(libs) == 2
        assert libs[0].name == "Movies"
        assert libs[0].kind == "movies"
        assert libs[0].remote_paths == ("/em-media/Movies",)
        assert all(isinstance(lib, Library) for lib in libs)

    def test_preserves_existing_enabled_toggles(self):
        emby = EmbyServer(
            _emby_config(
                libraries=[
                    Library(id="1", name="Movies", remote_paths=("/m",), enabled=False),
                ]
            )
        )

        with patch.object(EmbyServer, "_request") as req:
            response = MagicMock()
            response.json.return_value = [
                {"Name": "Movies", "ItemId": "1", "Locations": ["/em-media/Movies"]},
                {"Name": "TV Shows", "ItemId": "2", "Locations": ["/em-media/TV"]},
            ]
            response.raise_for_status.return_value = None
            req.return_value = response

            libs = emby.list_libraries()

        by_id = {lib.id: lib for lib in libs}
        # Existing user toggle preserved.
        assert by_id["1"].enabled is False
        # New library defaults to enabled.
        assert by_id["2"].enabled is True

    def test_a_server_without_libraries_answers_none(self, family):
        with patch.object(family.cls, "_request") as req:
            req.return_value.json.return_value = []
            assert family().list_libraries() == []

    def test_a_failure_is_not_a_server_without_libraries(self, family):
        with (
            patch.object(family.cls, "_request", side_effect=RuntimeError("boom")),
            pytest.raises(RuntimeError, match="boom"),
        ):
            family().list_libraries()

    def test_an_answer_that_is_no_list_is_a_failure(self, family):
        with patch.object(family.cls, "_request") as req:
            req.return_value.json.return_value = {"not": "a list"}
            with pytest.raises(ValueError, match="library list"):
                family().list_libraries()


class TestListItems:
    def test_yields_movies_and_episodes(self, emby):
        with patch.object(EmbyServer, "_request") as req:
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

            items = list(emby.list_items("lib-1"))

        assert len(items) == 2
        assert all(isinstance(i, MediaItem) for i in items)
        titles = [i.title for i in items]
        assert "Test Movie" in titles
        assert any("S01E01" in t for t in titles)

    def test_a_movies_original_title_is_listed_when_it_differs(self, emby):
        with patch.object(EmbyServer, "_request") as req:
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
                    {"Id": "2", "Type": "Movie", "Name": "Same", "OriginalTitle": "same", "Path": "/m/b.mkv"},
                    {"Id": "3", "Type": "Movie", "Name": "None", "Path": "/m/c.mkv"},
                    {"Id": "4", "Type": "Episode", "Name": "Pilot", "OriginalTitle": "Pilote", "Path": "/m/d.mkv"},
                ]
            }
            response.raise_for_status.return_value = None
            req.return_value = response

            items = list(emby.list_items("lib-1"))

        assert [i.original_title for i in items] == ["PREZIDENTKA", None, None, None]
        assert "OriginalTitle" in req.call_args.kwargs["params"]["Fields"]

    def test_skips_items_without_paths(self, emby):
        with patch.object(EmbyServer, "_request") as req:
            response = MagicMock()
            response.json.return_value = {
                "Items": [
                    {"Id": "100", "Type": "Movie", "Name": "No Path"},
                    {"Id": "200", "Type": "Movie", "Name": "Good", "Path": "/m/g.mkv"},
                ]
            }
            response.raise_for_status.return_value = None
            req.return_value = response

            items = list(emby.list_items("lib-1"))

        assert [i.title for i in items] == ["Good"]

    def test_pages_through_items_when_first_page_is_full(self, emby):
        """Same pagination contract as Jellyfin — same shared base class."""
        from media_preview_generator.servers._embyish import _LIST_ITEMS_PAGE_SIZE

        page1 = [
            {"Id": str(i), "Type": "Movie", "Name": f"Movie {i}", "Path": f"/m/{i}.mkv"}
            for i in range(_LIST_ITEMS_PAGE_SIZE)
        ]
        page2 = [
            {"Id": f"p2-{i}", "Type": "Movie", "Name": f"Movie p2-{i}", "Path": f"/m/p2-{i}.mkv"} for i in range(7)
        ]
        with patch.object(EmbyServer, "_request") as req:
            resp1 = MagicMock()
            resp1.json.return_value = {"Items": page1, "TotalRecordCount": _LIST_ITEMS_PAGE_SIZE + 7}
            resp1.raise_for_status.return_value = None
            resp2 = MagicMock()
            resp2.json.return_value = {"Items": page2, "TotalRecordCount": _LIST_ITEMS_PAGE_SIZE + 7}
            resp2.raise_for_status.return_value = None
            req.side_effect = [resp1, resp2]

            items = list(emby.list_items("lib-1"))

        assert req.call_count == 2
        first_params = req.call_args_list[0].kwargs.get("params", {})
        second_params = req.call_args_list[1].kwargs.get("params", {})
        assert first_params.get("StartIndex", 0) == 0
        assert second_params.get("StartIndex") == _LIST_ITEMS_PAGE_SIZE
        # Asserting Limit too — if a future refactor only updates one
        # vendor's code path, the asymmetric coverage between
        # Jellyfin/Emby tests would let a regression slip through.
        assert first_params.get("Limit") == _LIST_ITEMS_PAGE_SIZE
        assert second_params.get("Limit") == _LIST_ITEMS_PAGE_SIZE
        assert len(items) == _LIST_ITEMS_PAGE_SIZE + 7

    def test_emby_multi_version_already_lists_each_version_separately(self, emby):
        """Emby needs no per-version fan-out — verified live (Emby 4.9.5).

        Unlike Jellyfin (which hides alternate versions behind ONE merged
        ``/Items`` row), Emby's scan view — ``/Items`` *without* a ``UserId``,
        exactly how ``list_items`` queries — returns each version as its OWN
        item row (the merge into a single poster is a per-user *display* concern
        only). So both versions are already enumerated; each row carries no
        ``MediaSourceCount`` and ``media_item_versions`` yields exactly one
        MediaItem per row with no extra round-trip. The #268 fan-out is a
        no-op on Emby, and Emby was never affected by the bug.
        """
        resp = MagicMock()
        resp.json.return_value = {
            "Items": [
                {"Id": "513286", "Type": "Movie", "Name": "Multi", "Path": "/m/Multi (2020) - 2160p.mkv"},
                {"Id": "513287", "Type": "Movie", "Name": "Multi", "Path": "/m/Multi (2020) - 1080p.mkv"},
            ]
        }
        resp.raise_for_status.return_value = None

        with patch.object(EmbyServer, "_request", return_value=resp) as req:
            items = list(emby.list_items("lib-1"))

        assert len(items) == 2, "Emby lists each version as its own row; both must enumerate"
        assert {i.remote_path for i in items} == {
            "/m/Multi (2020) - 2160p.mkv",
            "/m/Multi (2020) - 1080p.mkv",
        }
        assert {i.id for i in items} == {"513286", "513287"}
        assert req.call_count == 1, "no per-item PlaybackInfo/MediaSources fetch — versions are already separate rows"

    def test_single_version_item_does_not_fetch_media_sources(self, emby):
        """The common case (one version) must NOT pay an extra round-trip —
        a 100k-item library can't afford a MediaSources fetch per item."""
        resp = MagicMock()
        resp.json.return_value = {
            "Items": [{"Id": "100", "Type": "Movie", "Name": "Solo", "Path": "/m/s.mkv", "MediaSourceCount": 1}]
        }
        resp.raise_for_status.return_value = None

        with patch.object(EmbyServer, "_request", return_value=resp) as req:
            items = list(emby.list_items("lib-1"))

        assert len(items) == 1
        assert items[0].id == "100"
        assert req.call_count == 1, "single-version item must not trigger a MediaSources follow-up"

    def test_list_items_uses_extended_per_request_timeout(self, emby):
        """``list_items`` lives in the shared ``_embyish.EmbyApiClient``
        base — Emby and Jellyfin both inherit it. The extended /Items
        timeout has to apply to Emby too. Pin the same contract on
        this side so a future refactor that special-cases one vendor
        breaks symmetrically.
        """
        from media_preview_generator.servers._embyish import _LIST_ITEMS_TIMEOUT_S

        good_response = MagicMock()
        good_response.json.return_value = {"Items": [], "TotalRecordCount": 0}
        good_response.raise_for_status.return_value = None

        with patch.object(EmbyServer, "_request", return_value=good_response) as req:
            list(emby.list_items("lib-1"))

        assert req.call_count >= 1
        assert req.call_args_list[0].kwargs.get("timeout") == _LIST_ITEMS_TIMEOUT_S


class TestResolveItemToRemotePath:
    """The default fixture uses api_key auth (no user_id) → the
    client hits ``/Items?Ids={id}`` which returns ``{"Items": [...]}``.
    """

    def test_prefers_media_sources_path(self, emby):
        with patch.object(EmbyServer, "_request") as req:
            response = MagicMock()
            response.json.return_value = {
                "Items": [{"Path": "/top.mkv", "MediaSources": [{"Path": "/media-source.mkv"}]}]
            }
            response.raise_for_status.return_value = None
            req.return_value = response

            assert emby.resolve_item_to_remote_path("42") == "/media-source.mkv"

            # Verify the URL — without user_id the universal /Items?Ids endpoint
            # is used (bare /Items/{id} returns 404 on Emby without user context).
            call_args = req.call_args
            assert call_args.args[0] == "GET"
            assert call_args.args[1] == "/Items"
            assert call_args.kwargs.get("params", {}).get("Ids") == "42"

    def test_falls_back_to_top_level_path(self, emby):
        with patch.object(EmbyServer, "_request") as req:
            response = MagicMock()
            response.json.return_value = {"Items": [{"Path": "/top.mkv", "MediaSources": []}]}
            response.raise_for_status.return_value = None
            req.return_value = response

            assert emby.resolve_item_to_remote_path("42") == "/top.mkv"

    def test_returns_none_on_failure(self, family):
        with patch.object(family.cls, "_request", side_effect=RuntimeError("404")):
            assert family().resolve_item_to_remote_path("42") is None

    def test_returns_none_when_no_path_anywhere(self, emby):
        with patch.object(EmbyServer, "_request") as req:
            response = MagicMock()
            response.json.return_value = {"Items": [{"MediaSources": [{"Type": "stream"}]}]}
            response.raise_for_status.return_value = None
            req.return_value = response

            assert emby.resolve_item_to_remote_path("42") is None

    def test_per_user_endpoint_when_user_id_present(self):
        """Password auth (with user_id) uses /Users/{id}/Items/{id}."""
        config = _emby_config(auth={"method": "password", "access_token": "tok", "user_id": "u-1"})
        emby_with_user = EmbyServer(config)
        with patch.object(EmbyServer, "_request") as req:
            response = MagicMock()
            # /Users/{userId}/Items/{itemId} returns the item directly,
            # NOT wrapped in {"Items": [...]}.
            response.json.return_value = {"Path": "/per-user.mkv"}
            response.raise_for_status.return_value = None
            req.return_value = response

            result = emby_with_user.resolve_item_to_remote_path("42")
            assert result == "/per-user.mkv"
            # Verify the call hit the per-user endpoint.
            call_args = req.call_args
            assert call_args.args[1] == "/Users/u-1/Items/42", call_args


@pytest.mark.parametrize(
    ("user_id", "expected_path", "expected_params"),
    [
        (None, "/Items", {"Ids": "1/../../System", "Fields": "ProviderIds"}),
        ("u-1", "/Users/u-1/Items/1%2F..%2F..%2FSystem", {"Fields": "ProviderIds"}),
    ],
)
def test_item_field_lookup_quotes_the_item_id_in_the_url_path(make_server, user_id, expected_path, expected_params):
    server = make_server(user_id=user_id)
    resp = MagicMock(status_code=200)
    resp.json.return_value = {"Items": [{"Id": "1"}]} if user_id is None else {"Id": "1"}
    server._request = MagicMock(return_value=resp)
    assert server._fetch_item_fields("1/../../System", "ProviderIds") == {"Id": "1"}
    server._request.assert_called_once_with("GET", expected_path, params=expected_params)


class TestResolveWithMarkersLibraryScope:
    """Intro & Credits passes the libraries holding the file. Emby resolves by exact path, so the
    preview opt-in never mattered; the answer is the same with or without the scope."""

    PATH = "/tv/Show/Season 01/Show S01E01.mkv"

    @pytest.mark.parametrize("previews", [False, True], ids=["previews-off", "previews-on"])
    @pytest.mark.parametrize("library_ids", [None, ["2"]], ids=["preview-caller", "markers-caller"])
    def test_found_whatever_the_preview_opt_in(self, previews, library_ids):
        server = EmbyServer(_emby_config(libraries=[Library("2", "TV Shows", ("/tv",), enabled=previews)]))
        path_resp = MagicMock()
        path_resp.json.return_value = {"Items": [{"Id": "1234", "Path": self.PATH}]}
        path_resp.raise_for_status.return_value = None
        with patch.object(EmbyServer, "_request", return_value=path_resp) as req:
            assert server.resolve_remote_path_to_item_id(self.PATH, library_ids=library_ids) == "1234"
        assert req.call_args.args == ("GET", "/Items")
        assert req.call_args.kwargs["params"]["Path"] == self.PATH


class TestResolveRemotePathToItemIdViaExactPath:
    """Emby override that uses the native ``GET /Items?Path=<exact>``
    filter (single indexed-column lookup, ~1 ms) before falling back
    to the public ``searchTerm`` API. Confirmed working on Emby per
    https://emby.media/community/index.php?/topic/70680-search-item-by-file-path/
    — Jellyfin does not support this param (it was lost in the .NET
    Core rewrite of ItemsController), which is why only EmbyServer
    overrides this method, not Jellyfin's.
    """

    def test_uses_exact_path_filter_when_item_found(self, emby):
        path_resp = MagicMock()
        path_resp.json.return_value = {"Items": [{"Id": "abc-123", "Path": "/m/movie.mkv"}]}
        path_resp.raise_for_status.return_value = None
        with patch.object(EmbyServer, "_request", return_value=path_resp) as req:
            got = emby._uncached_resolve_remote_path_to_item_id("/m/movie.mkv")
            assert got == "abc-123"
            # Single network call — the exact-Path query, not the legacy
            # two-pass searchTerm path.
            assert req.call_count == 1
            args, kwargs = req.call_args
            assert args == ("GET", "/Items")
            assert kwargs["params"]["Path"] == "/m/movie.mkv"
            # Don't accidentally hit a slow full-enumeration cap here.
            assert kwargs["params"].get("Limit") == 1
            # Scope to Movie,Episode so a non-video item
            # (audiobook misclassified as Audio with overlapping
            # path layout) can't return a non-preview-worthy item id.
            # Pre-fix: no IncludeItemTypes filter → any item type
            # could match → wrong id flowed downstream → publisher
            # would compute output paths against a non-video item.
            assert kwargs["params"].get("IncludeItemTypes") == "Movie,Episode", (
                f"Emby exact-Path query must scope to Movie,Episode; got params={kwargs['params']!r}. "
                "Without this, a non-video item at the same Path can be returned."
            )

    def test_falls_back_to_search_when_exact_path_returns_empty(self, emby):
        empty_path_resp = MagicMock()
        empty_path_resp.json.return_value = {"Items": []}
        empty_path_resp.raise_for_status.return_value = None
        # Base class's Pass-1 + Pass-2 also miss for this test.
        empty_search_resp = MagicMock()
        empty_search_resp.json.return_value = {"Items": []}
        empty_search_resp.raise_for_status.return_value = None
        with patch.object(
            EmbyServer,
            "_request",
            side_effect=[empty_path_resp, empty_search_resp, empty_search_resp],
        ) as req:
            got = emby._uncached_resolve_remote_path_to_item_id("/missing.mkv")
            assert got is None
            assert req.call_count >= 2
            # First call was the exact-Path fast path.
            assert req.call_args_list[0].kwargs["params"]["Path"] == "/missing.mkv"
            # Pass 2 enumerates the library, so it must list collection movies rather than their BoxSet.
            pass2 = req.call_args_list[2].kwargs["params"]
            assert "searchTerm" not in pass2
            assert pass2["CollapseBoxSetItems"] == "false"


class TestFindOwningLibraryId:
    """Coverage gap closer (mutation #1 sweep) — pre-fix this function
    had ZERO direct tests. Mutation testing on ``_embyish.py`` showed
    surviving mutations on the prefix-match boolean (line 463) and
    the basename-check chain inside the resolver — meaning a
    regression to the library-scoping logic would have shipped silent.

    The function is the load-bearing fast-path for Pass-0: it returns
    the ``ParentId`` so the NameStartsWith query gets scoped to one
    library (~150ms cold) instead of unscoped against every library
    on the server (~30s cold on a 200K-item index). A bug here =
    every Emby/Jellyfin reverse-lookup falls back to the slow path.
    """

    def _emby_with_libs(self, *libs):
        return EmbyServer(_emby_config(libraries=list(libs)))

    def test_exact_match_returns_library_id(self):
        emby = self._emby_with_libs(
            Library(id="lib-tv", name="TV", remote_paths=("/data/TV",), kind="tvshows"),
        )
        # rp == loc_norm branch (the exact-equality side of the OR).
        assert emby._find_owning_library_id("/data/TV") == "lib-tv"

    def test_prefix_match_returns_library_id(self):
        emby = self._emby_with_libs(
            Library(id="lib-tv", name="TV", remote_paths=("/data/TV",), kind="tvshows"),
        )
        # rp.startswith(loc_norm + "/") branch — the OTHER half of
        # the OR. Mutation testing showed this branch was not
        # exercised pre-sweep.
        assert emby._find_owning_library_id("/data/TV/Show/Season 01/X.mkv") == "lib-tv"

    def test_partial_overlap_does_not_match(self):
        # Critical contract: ``/data/TV-Archive`` must NOT match
        # location ``/data/TV`` — startswith would say yes without
        # the trailing-slash discriminator.
        emby = self._emby_with_libs(
            Library(id="lib-tv", name="TV", remote_paths=("/data/TV",), kind="tvshows"),
        )
        assert emby._find_owning_library_id("/data/TV-Archive/X.mkv") is None

    def test_first_matching_library_wins_when_paths_overlap(self):
        # Multi-library setup with overlapping prefixes — first library
        # in iteration order wins (current contract). If a future
        # change reverses that order, this test fires loud.
        emby = self._emby_with_libs(
            Library(id="lib-tv-narrow", name="TV", remote_paths=("/data/TV/Special",), kind="tvshows"),
            Library(id="lib-tv-wide", name="TV", remote_paths=("/data/TV",), kind="tvshows"),
        )
        # Both libraries match /data/TV/Special/X.mkv via different
        # rules; first-listed wins.
        assert emby._find_owning_library_id("/data/TV/Special/X.mkv") == "lib-tv-narrow"

    def test_empty_remote_paths_skipped(self):
        # ``loc_norm and ...`` short-circuit — if remote_paths is
        # empty/None, the and-clause stops the prefix check from
        # matching anything (otherwise startswith("") would match
        # every path).
        emby = self._emby_with_libs(
            Library(id="lib-empty", name="Empty", remote_paths=(), kind="movies"),
            Library(id="lib-tv", name="TV", remote_paths=("/data/TV",), kind="tvshows"),
        )
        # The empty-paths library doesn't claim anything; the TV
        # library still matches its own location.
        assert emby._find_owning_library_id("/data/TV/X.mkv") == "lib-tv"
        # And a path no library claims returns None (NOT lib-empty).
        assert emby._find_owning_library_id("/orphan/X.mkv") is None

    def test_no_libraries_configured_returns_none(self):
        # Cold-start contract: when libraries cache is empty, return
        # None so the caller falls back to the legacy unscoped
        # search instead of incorrectly short-circuiting.
        emby = EmbyServer(_emby_config(libraries=[]))
        assert emby._find_owning_library_id("/data/TV/X.mkv") is None

    def test_empty_path_returns_none(self):
        emby = self._emby_with_libs(
            Library(id="lib-tv", name="TV", remote_paths=("/data/TV",), kind="tvshows"),
        )
        assert emby._find_owning_library_id("") is None

    def test_normalises_backslashes_and_trailing_slash(self):
        # Path normalisation: backslashes → forward, trailing slash
        # stripped. Catches a regression that drops either step and
        # silently fails to match Windows-style paths or paths with
        # trailing slashes (which Sonarr/Radarr sometimes send).
        emby = self._emby_with_libs(
            Library(id="lib-tv", name="TV", remote_paths=("/data/TV",), kind="tvshows"),
        )
        assert emby._find_owning_library_id("/data/TV/Show/X.mkv\\") == "lib-tv"
        assert emby._find_owning_library_id("/data/TV/Show/X.mkv/") == "lib-tv"


class TestEmbyApiClientConfigProperty:
    """Coverage gap closer — mutation testing showed `return self._config`
    on EmbyApiClient.config (line 88) survives `return X -> return None`
    because no test asserts on the property's return value.

    Closing here so a future refactor that breaks the property-vs-attr
    contract is caught loudly.
    """

    def test_config_property_returns_underlying_server_config(self):
        cfg = _emby_config()
        emby = EmbyServer(cfg)
        # Identity check: the property must return the SAME ServerConfig
        # instance, not a copy. Some downstream code (registry rebuilds,
        # multi-server dispatch) holds the ServerConfig by identity.
        assert emby.config is cfg


class TestExtractTitlePrefix:
    """Unit tests for ``EmbyApiClient._extract_title_prefix``.

    NameStartsWith filter on /Items matches against ``SortName``, not
    ``Name``. SortName strips leading English articles
    ("The 'Burbs" → "'Burbs"). The extractor must therefore drop
    "The "/"A "/"An " before sending the prefix, otherwise the fast
    path misses every "The …" / "A …" title.

    Empirically verified on a live Emby 4.9 instance: the legacy stem
    extractor that did NOT strip the article missed item 13504
    ("The 'Burbs") — the only miss across 22 paths until this regex
    was added.
    """

    def test_tv_returns_first_word_and_episode_kind(self, emby):
        prefix, is_episode = emby._extract_title_prefix(
            "/library/TV/DMV (2025) [imdb-tt33078075]/Season 01/DMV - S01E03 - Title.mkv"
        )
        assert prefix == "DMV"
        assert is_episode is True

    def test_movie_returns_first_word_and_movie_kind(self, emby):
        prefix, is_episode = emby._extract_title_prefix(
            "/library/Movies/Spy (2015)/Spy (2015) [imdb-tt3079380][Bluray-1080p].mkv"
        )
        assert prefix == "Spy"
        assert is_episode is False

    @pytest.mark.parametrize("folder", ["Specials", "S01", "Series 1", "Staffel 1"])
    def test_non_season_named_folders_resolve_to_the_show(self, emby, folder):
        prefix, is_episode = emby._extract_title_prefix(f"/library/TV/Therapy (2020)/{folder}/Therapy - S01E01.mkv")
        assert prefix == "Therapy"
        assert is_episode is True

    def test_strips_leading_article_the(self, emby):
        prefix, _ = emby._extract_title_prefix("/library/Movies/The Matrix (1999)/The Matrix.mkv")
        assert prefix == "Matrix"

    def test_returns_none_when_the_first_word_starts_with_punctuation(self, emby):
        # Emby keeps the apostrophe in SortName and Jellyfin drops it, so neither "'Burbs" nor "Burbs" is safe.
        assert emby._extract_title_prefix("/library/Movies/The 'Burbs (1989)/The 'Burbs.mkv") is None

    def test_strips_leading_article_a(self, emby):
        prefix, _ = emby._extract_title_prefix("/library/Movies/A Quiet Place (2018)/A Quiet Place.mkv")
        assert prefix == "Quiet"

    def test_strips_leading_article_an(self, emby):
        prefix, _ = emby._extract_title_prefix("/library/Movies/An American Tail (1986)/An American Tail.mkv")
        assert prefix == "American"

    def test_article_stripping_is_case_insensitive(self, emby):
        prefix, _ = emby._extract_title_prefix("/library/Movies/the Matrix (1999)/the Matrix.mkv")
        assert prefix == "Matrix"

    def test_article_only_stripped_when_followed_by_space(self, emby):
        # "Therapy" should NOT have "The" stripped — it doesn't start with "The ".
        prefix, _ = emby._extract_title_prefix("/library/TV/Therapy/Season 01/Therapy - S01E01.mkv")
        assert prefix == "Therapy"

    def test_normalises_unicode_accents(self, emby):
        # SortName for "Pokémon" is "Pokemon" (accent stripped). The
        # prefix must be sent without the accent so NameStartsWith matches.
        # Empirical: NameStartsWith="Pokémon"→0 results,
        # NameStartsWith="Pokemon"→2 results on a real Emby instance.
        prefix, _ = emby._extract_title_prefix("/library/TV/Pokémon (1997)/Season 17/Pokémon - S17E22.mkv")
        assert prefix == "Pokemon", "Unicode combining marks must be stripped to match Emby SortName"

    def test_uses_first_word_when_full_title_would_mismatch_internal_punctuation(self, emby):
        # Path "TRON Legacy" but Emby Name "TRON: Legacy" — the colon
        # difference would make a full-title NameStartsWith miss.
        # Returning just "TRON" matches via SortName and the local
        # basename match still narrows down to the right movie.
        prefix, _ = emby._extract_title_prefix(
            "/library/Movies/TRON Legacy (2010)/TRON Legacy (2010) [Bluray-2160p].mkv"
        )
        assert prefix == "TRON"

    def test_detects_episode_in_flat_tv_layout(self, emby):
        # Some users keep episodes flat under the show folder (no Season
        # subdirectory). Detect by S01E… pattern in basename so we still
        # query Series + per-series enumerate.
        prefix, is_episode = emby._extract_title_prefix(
            "/library/TV/Bewitched (1964)/Bewitched (1964) - S05E17 - One Touch of Midas.mkv"
        )
        assert prefix == "Bewitched"
        assert is_episode is True, (
            "Flat-TV layout (no Season folder) must still be detected as episode "
            "via the S\\d+E\\d+ pattern in basename — otherwise we query Movie "
            "type and miss every Series+Episode."
        )

    def test_detects_episode_with_lowercase_pattern(self, emby):
        prefix, is_episode = emby._extract_title_prefix("/library/TV/Show/show.s01e01.mkv")
        assert prefix == "Show"
        assert is_episode is True

    def test_detects_episode_with_NxNN_pattern(self, emby):
        # Older naming convention: 1x05 instead of S01E05.
        prefix, is_episode = emby._extract_title_prefix("/library/TV/Show/Show 1x05.mkv")
        assert prefix == "Show"
        assert is_episode is True

    def test_returns_none_for_too_short_after_cleaning(self, emby):
        # "(2024)" alone would clean to empty string.
        assert emby._extract_title_prefix("/library/Movies/(2024)/foo.mkv") is None

    def test_returns_none_for_path_without_parent(self, emby):
        assert emby._extract_title_prefix("foo.mkv") is None
        assert emby._extract_title_prefix("") is None

    def test_strips_brackets(self, emby):
        prefix, _ = emby._extract_title_prefix(
            "/library/Movies/Movie Title [imdb-x][Bluray-1080p][AAC]/Movie Title.mkv"
        )
        assert prefix == "Movie"  # First word after bracket strip


class TestPass0NameStartsWithFastPath:
    """Pass 0 — NameStartsWith fast path before the slow Pass 1+2.

    Pass 1's full-stem ``searchTerm`` query was the dominant cost (30-76 s
    per call on a 117K-episode library because Emby ran full-text
    scoring across every item). Pass 0 swaps to ``NameStartsWith=<short
    title>`` (B-tree on the indexed Name/SortName column, ~10 ms) +
    a per-Series enumerate of just the matching Series (~5 ms).

    Empirical: 4173× total speedup across 22 real paths with 22/22 Id
    agreement against the legacy strategy.

    These tests pin both the happy path AND the safe-fallback contract:
    Pass 0 returning None must always fall through to Pass 1 and Pass 2,
    so a regression that stops sending searchTerm can't lose recall.
    """

    @pytest.fixture
    def emby_with_tv_lib(self):
        # Library cache populated so library scoping computes a parent_id —
        # Pass 0 only fires when parent_id resolves.
        return EmbyServer(
            _emby_config(
                libraries=[
                    Library(
                        id="tv-1",
                        name="TV Shows",
                        remote_paths=("/library/TV",),
                        kind="tvshows",
                    )
                ]
            )
        )

    @pytest.fixture
    def emby_with_movie_lib(self):
        return EmbyServer(
            _emby_config(
                libraries=[
                    Library(
                        id="movies-1",
                        name="Movies",
                        remote_paths=("/library/Movies",),
                        kind="movies",
                    )
                ]
            )
        )

    @staticmethod
    def _resp(payload):
        r = MagicMock()
        r.json.return_value = payload
        r.raise_for_status.return_value = None
        return r

    def test_tv_episode_resolves_via_pass0(self, emby_with_tv_lib):
        """Happy path: NameStartsWith→Series → enumerate→episode.

        Asserts:
        - Pass 0 finds the episode id.
        - Only TWO ``/Items`` requests are made AFTER Emby's exact-Path
          fallthrough (1 NameStartsWith + 1 episode enumerate). No
          ``searchTerm`` round-trip.
        """
        path = "/library/TV/DMV (2025) [imdb-x]/Season 01/DMV - S01E03 - Title.mkv"
        path_empty = self._resp({"Items": []})  # Emby Path= miss
        ns_series = self._resp(
            {
                "TotalRecordCount": 1,
                "Items": [{"Id": "ser-1", "Name": "DMV"}],
            }
        )
        ep_enum = self._resp(
            {
                "Items": [{"Id": "ep-3", "Path": path}],
            }
        )
        with patch.object(EmbyServer, "_request", side_effect=[path_empty, ns_series, ep_enum]) as req:
            got = emby_with_tv_lib._uncached_resolve_remote_path_to_item_id(path)
            assert got == "ep-3"
            # Verify the SUT's contract — kwargs we control, not just call count.
            ns_call = req.call_args_list[1]
            # First-word-only prefix (see _extract_title_prefix docstring).
            assert ns_call.kwargs["params"]["NameStartsWith"] == "DMV"
            assert ns_call.kwargs["params"]["IncludeItemTypes"] == "Series"
            assert ns_call.kwargs["params"]["ParentId"] == "tv-1"
            ep_call = req.call_args_list[2]
            assert ep_call.kwargs["params"]["ParentId"] == "ser-1"
            assert ep_call.kwargs["params"]["IncludeItemTypes"] == "Episode"
            # Pass 1 (searchTerm) MUST NOT have run.
            assert not any("searchTerm" in (c.kwargs.get("params") or {}) for c in req.call_args_list), (
                "searchTerm path must not run when Pass 0 succeeds"
            )

    def test_movie_resolves_via_pass0_direct_match(self, emby_with_movie_lib):
        """Movies don't enumerate per-series — direct match on candidates."""
        path = "/library/Movies/Quiet Place (2018)/A Quiet Place (2018).mkv"
        path_empty = self._resp({"Items": []})
        ns_movies = self._resp(
            {
                "TotalRecordCount": 1,
                "Items": [{"Id": "mov-99", "Name": "A Quiet Place", "Path": path}],
            }
        )
        with patch.object(EmbyServer, "_request", side_effect=[path_empty, ns_movies]) as req:
            got = emby_with_movie_lib._uncached_resolve_remote_path_to_item_id(path)
            assert got == "mov-99"
            ns_call = req.call_args_list[1]
            # Article stripped + first-word-only: "A Quiet Place" → "Quiet".
            assert ns_call.kwargs["params"]["NameStartsWith"] == "Quiet"
            assert ns_call.kwargs["params"]["IncludeItemTypes"] == "Movie"
            # A movie in a collection only comes back as itself, not its BoxSet, when collapsing is off.
            assert ns_call.kwargs["params"]["CollapseBoxSetItems"] == "false"

    def test_short_circuits_pass1_when_namestartswith_returns_zero(self, emby_with_tv_lib):
        """perf #44 — when Pass 0 ran with a cleanly-extracted prefix
        scoped to ``ParentId`` AND ``NameStartsWith`` returned zero
        candidates, the file is definitively NOT in this library.

        Skip the slow Pass 1 ``searchTerm`` query (30s scoring loop on
        a big library) — that's the dominant cost of multi-server
        webhook setups where one server simply doesn't own the path.

        Recall risk is bounded: the only false-negative shape is
        "show IS in Emby but its stored Name's first word differs
        completely from the folder name's first word" (~1% rate per
        the live audit in commit f211dd7). Those still resolve via
        the next webhook fire or scheduled scan — far cheaper than
        burning 30s × every webhook × every non-owning server.
        """
        path = "/library/TV/Unknown Show (2099)/Season 01/episode.mkv"
        path_empty = self._resp({"Items": []})
        ns_empty = self._resp({"TotalRecordCount": 0, "Items": []})
        # No Pass 1+2 mocks — they MUST NOT run.
        with patch.object(
            EmbyServer,
            "_request",
            side_effect=[path_empty, ns_empty],
        ) as req:
            got = emby_with_tv_lib._uncached_resolve_remote_path_to_item_id(path)
            assert got is None
            # Pass 1's searchTerm MUST NOT have run.
            assert not any("searchTerm" in (c.kwargs.get("params") or {}) for c in req.call_args_list), (
                "Pass 0 with cleanly-extracted prefix + ParentId-scoped 0-candidate result is a "
                "definitive miss. Pass 1's slow scoring loop must be skipped (perf #44)."
            )
            # Exactly two requests: Path= filter, then Pass 0 NameStartsWith.
            assert req.call_count == 2, (
                f"Expected 2 requests (Path=, NameStartsWith); got {req.call_count}: "
                f"{[(c.args, c.kwargs.get('params')) for c in req.call_args_list]}"
            )

    def test_short_circuits_when_all_candidate_series_walked_without_match(self, emby_with_tv_lib):
        """perf #44 (live follow-up) — when Pass 0 finds N candidate
        Series matching the prefix and walks every one of them via
        per-series episode enumerate without finding the basename, the
        file is definitively NOT in this library (under any candidate
        series). Skip Pass 1+2.

        Live evidence: Boy Band Confidential webhook fired against an
        EmbyTest where 23 other ``Boy*`` shows exist. Pre-fix Pass 0
        walked all 23 series, found no match, then fell through to
        Pass 1's 30s scoring loop just to confirm what Pass 0 already
        proved.

        Recall trade: ~1% of items actually in Emby live under a
        series Name whose first word fundamentally differs from the
        folder name. Those miss on this webhook and recover via the
        next webhook fire / scheduled scan. The 30s × every-non-owning-
        server tax on multi-server installs is the dominant cost
        otherwise.
        """
        path = "/library/TV/Show/Season 01/Show - S01E99 - Brand New.mkv"
        path_empty = self._resp({"Items": []})
        ns_series = self._resp({"TotalRecordCount": 1, "Items": [{"Id": "ser-9"}]})
        ep_no_match = self._resp({"Items": [{"Id": "ep-1", "Path": "/library/TV/Show/Season 01/Show - S01E01.mkv"}]})
        # No Pass 1+2 mocks — they MUST NOT run.
        with patch.object(
            EmbyServer,
            "_request",
            side_effect=[path_empty, ns_series, ep_no_match],
        ) as req:
            got = emby_with_tv_lib._uncached_resolve_remote_path_to_item_id(path)
            assert got is None
            # Pass 1's searchTerm MUST NOT have run.
            assert not any("searchTerm" in (c.kwargs.get("params") or {}) for c in req.call_args_list), (
                "Pass 0 walked every candidate series and found no match → definitive miss. "
                "Pass 1's slow scoring loop must be skipped (perf #44 live follow-up)."
            )
            # Exactly three: Path=, NameStartsWith, per-series enumerate.
            assert req.call_count == 3, (
                f"Expected 3 requests (Path=, NameStartsWith, episode enumerate); "
                f"got {req.call_count}: {[(c.args, c.kwargs.get('params')) for c in req.call_args_list]}"
            )

    def test_specials_folder_resolves_via_the_show_not_a_false_miss(self, emby_with_tv_lib):
        path = "/library/TV/DMV (2025)/Specials/DMV - S00E01 - Pilot.mkv"
        path_empty = self._resp({"Items": []})
        ns_series = self._resp({"TotalRecordCount": 1, "Items": [{"Id": "ser-1", "Name": "DMV"}]})
        ep_enum = self._resp({"Items": [{"Id": "ep-0", "Path": path}]})
        with patch.object(EmbyServer, "_request", side_effect=[path_empty, ns_series, ep_enum]) as req:
            assert emby_with_tv_lib._uncached_resolve_remote_path_to_item_id(path) == "ep-0"
            assert req.call_args_list[1].kwargs["params"]["NameStartsWith"] == "DMV"

    def test_pass2_pages_past_the_first_thousand_items(self, emby_with_tv_lib):
        path = "/library/TV/Zzz/Season 01/Zzz - S01E01.mkv"
        empty = self._resp({"Items": []})
        page1 = self._resp({"Items": [{"Id": f"x{i}", "Path": f"/library/TV/Other/{i}.mkv"} for i in range(1000)]})
        page2 = self._resp({"Items": [{"Id": "target", "Path": path}]})
        # Path= miss, Pass 0 NameStartsWith miss (indeterminate via cap-bust), Pass 1 miss, then two Pass 2 pages.
        ns_busted = self._resp({"TotalRecordCount": 9999, "Items": [{"Id": "s"}]})
        with patch.object(EmbyServer, "_request", side_effect=[empty, ns_busted, empty, page1, page2]) as req:
            assert emby_with_tv_lib._uncached_resolve_remote_path_to_item_id(path) == "target"
            assert req.call_args_list[-1].kwargs["params"]["StartIndex"] == 1000

    def test_falls_through_when_series_enumerate_errors(self, emby_with_tv_lib):
        """Recall safety net for perf #44 episode-walk short-circuit:
        if any per-series episode enumerate raised an exception, the
        file MIGHT have been in that series — Pass 0's miss is
        indeterminate. Fall through to Pass 1+2.

        Without this distinction, a transient 5xx on one of the
        candidate series silently turns into a permanent ``not found``
        until the next scheduled scan.
        """
        path = "/library/TV/Show/Season 01/Show - S01E99 - Brand New.mkv"
        path_empty = self._resp({"Items": []})
        ns_series = self._resp({"TotalRecordCount": 2, "Items": [{"Id": "ser-9"}, {"Id": "ser-10"}]})
        # First series enumerate ERRORS, second succeeds with no match.
        ep_error = MagicMock()
        ep_error.raise_for_status.side_effect = RuntimeError("transient 5xx from emby")
        ep_no_match = self._resp({"Items": [{"Id": "ep-1", "Path": "/library/TV/Other Show/E01.mkv"}]})
        pass1_empty = self._resp({"Items": []})
        pass2_empty = self._resp({"Items": []})
        with patch.object(
            EmbyServer,
            "_request",
            side_effect=[path_empty, ns_series, ep_error, ep_no_match, pass1_empty, pass2_empty],
        ) as req:
            got = emby_with_tv_lib._uncached_resolve_remote_path_to_item_id(path)
            assert got is None
            # Pass 1 MUST run because we couldn't fully verify Pass 0's miss.
            assert any("searchTerm" in (c.kwargs.get("params") or {}) for c in req.call_args_list), (
                "Per-series enumerate error makes Pass 0 miss indeterminate; Pass 1+2 must run for recall."
            )

    def test_aborts_when_namestartswith_returns_too_many_candidates(self, emby_with_tv_lib):
        """Cap busted (e.g. NameStartsWith="A" matches 100+ shows on a
        big library). Fast path aborts immediately and falls through to
        Pass 1's scoring, which is more selective. Without the cap
        the per-series enumerate would walk hundreds of Series and
        defeat the speedup.
        """
        path = "/library/TV/A Show/Season 01/A Show - S01E01.mkv"
        path_empty = self._resp({"Items": []})
        # Show only 2 items but report TotalRecordCount > cap to trigger abort.
        ns_too_many = self._resp(
            {
                "TotalRecordCount": 999,
                "Items": [{"Id": "ser-a"}, {"Id": "ser-b"}],
            }
        )
        pass1_empty = self._resp({"Items": []})
        pass2_empty = self._resp({"Items": []})
        with patch.object(
            EmbyServer,
            "_request",
            side_effect=[path_empty, ns_too_many, pass1_empty, pass2_empty],
        ) as req:
            got = emby_with_tv_lib._uncached_resolve_remote_path_to_item_id(path)
            assert got is None
            # Confirm Pass 0 did NOT enumerate either candidate's episodes
            # (cap-busted abort happens before episode round-trips).
            assert not any(
                (c.kwargs.get("params") or {}).get("ParentId") in ("ser-a", "ser-b") for c in req.call_args_list
            ), "Cap-busted Pass 0 must abort before per-series enumerate"
            # Pass 1 did run.
            assert any("searchTerm" in (c.kwargs.get("params") or {}) for c in req.call_args_list)

    def test_falls_through_to_pass1_when_no_extractable_title(self, emby_with_tv_lib):
        """No usable first-word prefix (parent dir cleans down to a
        single character) → Pass 0 returns ``(None, indeterminate)``
        → Pass 1+2 still run.

        This is the recall safety net for the perf #44 short-circuit:
        we only skip Pass 1+2 when Pass 0 actually QUERIED Emby and
        got 0 results back. If we couldn't even form a meaningful
        NameStartsWith query, we fall through to legacy behaviour.
        """
        # parent dir "A" → cleaned first-word len 1 → _extract_title_prefix
        # returns None → Pass 0 short-circuits before any NameStartsWith call.
        path = "/library/TV/A/Season 01/A.mkv"
        path_empty = self._resp({"Items": []})
        pass1_empty = self._resp({"Items": []})
        pass2_empty = self._resp({"Items": []})
        with patch.object(
            EmbyServer,
            "_request",
            side_effect=[path_empty, pass1_empty, pass2_empty],
        ) as req:
            got = emby_with_tv_lib._uncached_resolve_remote_path_to_item_id(path)
            assert got is None
            # Pass 0 must NOT have issued a NameStartsWith request.
            assert not any("NameStartsWith" in (c.kwargs.get("params") or {}) for c in req.call_args_list)
            # Pass 1's searchTerm DID run — recall preserved.
            assert any("searchTerm" in (c.kwargs.get("params") or {}) for c in req.call_args_list)


class TestTriggerRefresh:
    def test_uses_library_media_updated_when_path_known(self, emby):
        with patch.object(EmbyServer, "_request") as req:
            response = MagicMock()
            response.raise_for_status.return_value = None
            req.return_value = response

            emby.trigger_refresh(item_id=None, remote_path="/m/foo.mkv")

            req.assert_called_once_with(
                "POST",
                "/Library/Media/Updated",
                json_body={"Updates": [{"Path": "/m/foo.mkv", "UpdateType": "Modified"}]},
            )

    def test_falls_back_to_item_refresh_when_only_id(self, emby):
        with patch.object(EmbyServer, "_request") as req:
            response = MagicMock()
            response.raise_for_status.return_value = None
            req.return_value = response

            emby.trigger_refresh(item_id="42", remote_path=None)

            req.assert_called_once_with("POST", "/Items/42/Refresh")

    def test_item_refresh_quotes_the_item_id(self, emby):
        # Ids arrive from webhook payloads: "../" or "?" must not reach another Emby route.
        with patch.object(EmbyServer, "_request") as req:
            req.return_value.raise_for_status.return_value = None
            emby.trigger_refresh(item_id="../System/Restart?x=", remote_path=None)

        req.assert_called_once_with("POST", "/Items/..%2FSystem%2FRestart%3Fx%3D/Refresh")

    def test_swallows_exceptions_for_path_refresh(self, emby):
        """Path-refresh must call _request AND swallow exceptions.

        Originally only asserted "didn't raise" — a regression that
        early-returned before calling _request would have passed silently
        and the user would never know their refresh hadn't fired.
        Audit fix: assert the call WAS attempted.
        """
        with patch.object(EmbyServer, "_request", side_effect=RuntimeError("boom")) as req:
            emby.trigger_refresh(item_id=None, remote_path="/m/foo.mkv")
            assert req.call_count >= 1, (
                "trigger_refresh must call _request even when it raises — "
                "otherwise a regression that early-returns would silently no-op"
            )


class TestParseWebhook:
    def test_library_new_event(self, emby):
        payload = {
            "Event": "library.new",
            "Item": {"Id": "12345", "Type": "Movie"},
            "Server": {"Id": "abc"},
        }
        ev = emby.parse_webhook(payload, headers={})
        assert isinstance(ev, WebhookEvent)
        assert ev.event_type == "library.new"
        assert ev.item_id == "12345"
        assert ev.remote_path is None

    def test_library_new_event_captures_path_when_present(self, emby):
        """Audit fix — Emby's library.new payload includes ``Item.Path``.
        Capturing it lets the dispatcher skip the reverse lookup.
        """
        payload = {
            "Event": "library.new",
            "Item": {"Id": "12345", "Type": "Movie", "Path": "/media/movies/Foo.mkv"},
            "Server": {"Id": "abc"},
        }
        ev = emby.parse_webhook(payload, headers={})
        assert ev is not None
        assert ev.item_id == "12345"
        assert ev.remote_path == "/media/movies/Foo.mkv", (
            "Emby's Item.Path was silently dropped — dispatcher will pay "
            "for an extra reverse-lookup roundtrip on every webhook"
        )

    def test_itemadded_event(self, emby):
        payload = {"Event": "ItemAdded", "Item": {"Id": "999"}}
        ev = emby.parse_webhook(payload, headers={})
        assert ev is not None
        assert ev.event_type == "ItemAdded", "event_type must be captured for downstream filtering"
        assert ev.item_id == "999"

    def test_irrelevant_events_return_none(self, emby):
        for event in ["media.play", "media.stop", "PlaybackStart"]:
            payload = {"Event": event, "Item": {"Id": "1"}}
            assert emby.parse_webhook(payload, headers={}) is None

    def test_accepts_raw_bytes(self, emby):
        body = json.dumps({"Event": "library.new", "Item": {"Id": "7"}}).encode("utf-8")
        ev = emby.parse_webhook(body, headers={})
        assert ev is not None
        assert ev.item_id == "7"

    def test_invalid_json_returns_none(self, family):
        assert family().parse_webhook(b"not-json{", headers={}) is None

    def test_missing_item_id_yields_none_item_id(self, emby):
        ev = emby.parse_webhook({"Event": "library.new", "Item": {}}, headers={})
        assert ev is not None
        assert ev.item_id is None


class TestEmbySettingsHealth:
    """Mirror of TestSettingsHealth in test_servers_jellyfin — Emby uses the
    same VirtualFolders endpoint with a slightly different flag set."""

    def test_no_issues_when_recommended(self, emby):
        # ExtractTrickplayImagesDuringLibraryScan is Emby 4.8+; if the
        # field isn't present the audit must NOT flag it (older Emby
        # uses ExtractChapterImagesDuringLibraryScan instead).
        good = {
            "ExtractChapterImagesDuringLibraryScan": False,
            "EnableRealtimeMonitor": True,
        }
        with patch.object(EmbyServer, "_request") as req:
            req.return_value = MagicMock(
                json=MagicMock(return_value=[{"Name": "Movies", "ItemId": "1", "LibraryOptions": good}]),
                raise_for_status=MagicMock(),
            )
            assert emby.check_settings_health() == []

    def test_reports_misset_flags_per_library(self, emby):
        # Emby 4.8+ shape: trickplay flag present and wrongly on; both
        # other flags also wrong → 3 issues for the single library.
        bad = {
            "ExtractTrickplayImagesDuringLibraryScan": True,
            "ExtractChapterImagesDuringLibraryScan": True,
            "EnableRealtimeMonitor": False,
        }
        with patch.object(EmbyServer, "_request") as req:
            req.return_value = MagicMock(
                json=MagicMock(return_value=[{"Name": "Movies", "ItemId": "1", "LibraryOptions": bad}]),
                raise_for_status=MagicMock(),
            )
            issues = emby.check_settings_health()
        flags = {i.flag for i in issues}
        assert flags == {
            "ExtractTrickplayImagesDuringLibraryScan",
            "ExtractChapterImagesDuringLibraryScan",
            "EnableRealtimeMonitor",
        }
        assert all(i.library_id == "1" and i.fixable for i in issues)

    def test_skips_trickplay_flag_on_older_emby(self, emby):
        # Older Emby's LibraryOptions doesn't include
        # ExtractTrickplayImagesDuringLibraryScan at all. The audit
        # must NOT surface a "false != False" issue from a missing key.
        legacy_bad = {
            "ExtractChapterImagesDuringLibraryScan": True,  # only this is wrong
            "EnableRealtimeMonitor": True,
        }
        with patch.object(EmbyServer, "_request") as req:
            req.return_value = MagicMock(
                json=MagicMock(return_value=[{"Name": "Movies", "ItemId": "1", "LibraryOptions": legacy_bad}]),
                raise_for_status=MagicMock(),
            )
            issues = emby.check_settings_health()
        flags = {i.flag for i in issues}
        assert flags == {"ExtractChapterImagesDuringLibraryScan"}


class TestEmbyApplyFlagValues:
    """apply_flag_values: explicit per-flag value setting."""

    def test_flips_flag_to_explicit_false(self, emby):
        """Users can DISABLE flags via the Previews readiness card's
        per-check disable toggle — apply_flag_values must forward
        value=False verbatim."""
        current = {
            "ExtractTrickplayImagesDuringLibraryScan": True,
            "ExtractChapterImagesDuringLibraryScan": True,
            "EnableRealtimeMonitor": True,
        }
        get_resp = MagicMock(
            status_code=200,
            json=MagicMock(return_value=[{"Name": "Movies", "ItemId": "m", "LibraryOptions": current}]),
            raise_for_status=MagicMock(),
        )
        post_resp = MagicMock(status_code=204, raise_for_status=MagicMock())

        def fake_request(method, url, **kwargs):
            return get_resp if method == "GET" else post_resp

        with patch.object(EmbyServer, "_request", side_effect=fake_request) as req:
            targets = [{"flag": "EnableRealtimeMonitor", "value": False, "library_ids": None}]
            results = emby.apply_flag_values(targets)

        assert results == {"m:EnableRealtimeMonitor": "ok"}
        post_call = next(c for c in req.call_args_list if c.args[0] == "POST")
        assert post_call.kwargs["json_body"]["LibraryOptions"]["EnableRealtimeMonitor"] is False

    def test_empty_targets_returns_empty(self, family):
        assert family().apply_flag_values([]) == {}


class TestEmbyPreviewsReadiness:
    """Unified previews_readiness envelope for Emby."""

    def test_unified_envelope_shape(self, emby):
        good_options = {
            "ExtractTrickplayImagesDuringLibraryScan": False,
            "ExtractChapterImagesDuringLibraryScan": False,
            "EnableRealtimeMonitor": True,
        }

        def fake_request(method, url, **kwargs):
            if url == "/System/Info":
                return MagicMock(
                    status_code=200,
                    json=MagicMock(return_value={"Version": "4.8.0.0"}),
                    raise_for_status=MagicMock(),
                )
            if url == "/Library/VirtualFolders":
                return MagicMock(
                    status_code=200,
                    json=MagicMock(return_value=[{"Name": "Movies", "ItemId": "m", "LibraryOptions": good_options}]),
                    raise_for_status=MagicMock(),
                )
            if url == "/ScheduledTasks":
                # Healthy Emby: task armed with default daily trigger.
                # On Emby (no Bridge plugin), the recommendation is
                # ALWAYS "keep enabled" because the task is the only
                # registration path for sidecar tiles this app writes.
                return MagicMock(
                    status_code=200,
                    json=MagicMock(
                        return_value=[
                            {
                                "Name": "Generate Trickplay Images",
                                "Key": "RefreshTrickplayImages",
                                "Id": "sched-trickplay-id",
                                "Triggers": [{"Type": "DailyTrigger", "TimeOfDayTicks": 108_000_000_000}],
                                "State": "Idle",
                                "Description": "Creates trickplay previews for videos.",
                            }
                        ]
                    ),
                    raise_for_status=MagicMock(),
                )
            raise AssertionError(f"unexpected {method} {url}")

        with patch.object(EmbyServer, "_request", side_effect=fake_request):
            payload = emby.previews_readiness()

        assert payload["vendor"] == "emby"
        # Emby has no plugin, no server trickplay geometry — those sections MUST NOT appear.
        section_ids = [s["id"] for s in payload["sections"]]
        assert "plugin" not in section_ids
        assert "server_options" not in section_ids
        # Must emit connection, version, library_settings, vendor_extraction.
        for required in ("connection", "version", "library_settings", "vendor_extraction"):
            assert required in section_ids

        # Emby is always overall_ok when reachable — library issues are advisory.
        assert payload["overall_ok"] is True

    def test_misset_flags_emit_actionable_rows(self, emby):
        """Matrix coverage: walk the ok=False branch. When a library has
        a flag mis-set, `library_section_ok` must be False and the
        row's `actions.enable.args` must carry {flag, value: True,
        library_ids: [that_lib_id]} — so the UI toggle dispatches to
        the right library, not a wildcard server-wide flip.

        Regression would be: row emits no actions, or emits wildcard
        library_ids=null, silently flipping every library when the
        user meant just one."""
        # Emby has EnableRealtimeMonitor recommended=True.
        # Sim: Movies has it on, TV has it off.
        folders = [
            {
                "Name": "Movies",
                "ItemId": "m",
                "LibraryOptions": {
                    "ExtractTrickplayImagesDuringLibraryScan": False,
                    "ExtractChapterImagesDuringLibraryScan": False,
                    "EnableRealtimeMonitor": True,
                },
            },
            {
                "Name": "TV",
                "ItemId": "t",
                "LibraryOptions": {
                    "ExtractTrickplayImagesDuringLibraryScan": False,
                    "ExtractChapterImagesDuringLibraryScan": False,
                    "EnableRealtimeMonitor": False,  # mis-set
                },
            },
        ]

        def fake_request(method, url, **kwargs):
            if url == "/System/Info":
                return MagicMock(
                    status_code=200,
                    json=MagicMock(return_value={"Version": "4.8.0.0"}),
                    raise_for_status=MagicMock(),
                )
            if url == "/Library/VirtualFolders":
                return MagicMock(
                    status_code=200,
                    json=MagicMock(return_value=folders),
                    raise_for_status=MagicMock(),
                )
            raise AssertionError(f"unexpected {method} {url}")

        with patch.object(EmbyServer, "_request", side_effect=fake_request):
            payload = emby.previews_readiness()

        library_section = next(s for s in payload["sections"] if s["id"] == "library_settings")
        # Section rolls up to NOT-ok because at least one row is mis-set.
        assert library_section["ok"] is False

        # Find the mis-set row and assert its action shape.
        bad_row = next(
            c
            for c in library_section["checks"]
            if c["meta"].get("flag") == "EnableRealtimeMonitor" and c["meta"].get("library_id") == "t"
        )
        assert bad_row["ok"] is False
        enable = bad_row["actions"]["enable"]
        # The exact contract the dispatcher relies on — if this drifts,
        # the toggle either does nothing or touches wrong libraries.
        assert enable["action"] == "apply_flag"
        assert enable["args"] == {
            "flag": "EnableRealtimeMonitor",
            "value": True,
            "library_ids": ["t"],
        }

    def test_skips_non_video_collection_types(self, emby):
        """Issue #237: music / musicvideos / photos / books / audiobooks
        libraries and the Collections folder (boxsets) must NOT appear in the readiness card. They don't have
        the trickplay/chapter/realtime-monitor preview flags, so emitting
        per-library rows for them tells users to disable settings that
        the host UI doesn't expose.

        Matrix coverage: each non-video CollectionType is paired with a
        movies library that DOES emit a row, proving the filter is
        type-specific and not a global suppression.
        """
        good_movie_options = {
            "ExtractTrickplayImagesDuringLibraryScan": False,
            "ExtractChapterImagesDuringLibraryScan": False,
            "EnableRealtimeMonitor": True,
        }
        # Use mis-set options on the non-video libraries to PROVE the
        # filter runs before the per-flag check — a buggy implementation
        # that emits rows for non-video libraries would surface these.
        bad_options = {
            "ExtractTrickplayImagesDuringLibraryScan": True,
            "ExtractChapterImagesDuringLibraryScan": True,
            "EnableRealtimeMonitor": False,
        }
        folders = [
            {"Name": "Movies", "ItemId": "m", "CollectionType": "movies", "LibraryOptions": good_movie_options},
            {"Name": "Music", "ItemId": "music", "CollectionType": "music", "LibraryOptions": bad_options},
            {"Name": "MV", "ItemId": "mv", "CollectionType": "musicvideos", "LibraryOptions": bad_options},
            {"Name": "Photos", "ItemId": "p", "CollectionType": "photos", "LibraryOptions": bad_options},
            {"Name": "Books", "ItemId": "b", "CollectionType": "books", "LibraryOptions": bad_options},
            {"Name": "AB", "ItemId": "ab", "CollectionType": "audiobooks", "LibraryOptions": bad_options},
            {"Name": "Collections", "ItemId": "c", "CollectionType": "boxsets", "LibraryOptions": bad_options},
        ]

        def fake_request(method, url, **kwargs):
            if url == "/System/Info":
                return MagicMock(
                    status_code=200,
                    json=MagicMock(return_value={"Version": "4.8.0.0"}),
                    raise_for_status=MagicMock(),
                )
            if url == "/Library/VirtualFolders":
                return MagicMock(
                    status_code=200,
                    json=MagicMock(return_value=folders),
                    raise_for_status=MagicMock(),
                )
            if url == "/ScheduledTasks":
                return MagicMock(
                    status_code=200,
                    json=MagicMock(
                        return_value=[
                            {
                                "Name": "Generate Trickplay Images",
                                "Key": "RefreshTrickplayImages",
                                "Id": "sched-trickplay-id",
                                "Triggers": [{"Type": "DailyTrigger", "TimeOfDayTicks": 108_000_000_000}],
                                "State": "Idle",
                            }
                        ]
                    ),
                    raise_for_status=MagicMock(),
                )
            raise AssertionError(f"unexpected {method} {url}")

        with patch.object(EmbyServer, "_request", side_effect=fake_request):
            payload = emby.previews_readiness()

        # Every per-library check must reference ONLY the movies library.
        # If a non-video library leaks into a row, library_id == "music"
        # / "p" / etc. would appear and this assertion fails loudly.
        for section in payload["sections"]:
            for check in section.get("checks", []):
                lib_id = check.get("meta", {}).get("library_id")
                if lib_id is None:
                    continue
                assert lib_id == "m", (
                    f"Non-video library {lib_id!r} leaked into readiness section "
                    f"{section['id']}; check id={check['id']!r}"
                )

    def test_check_settings_health_skips_non_video_collection_types(self, emby):
        """The legacy ``check_settings_health`` audit must also skip
        non-video libraries — same reason as ``previews_readiness``.
        """
        folders = [
            {
                "Name": "Movies",
                "ItemId": "m",
                "CollectionType": "movies",
                "LibraryOptions": {
                    "ExtractChapterImagesDuringLibraryScan": False,
                    "EnableRealtimeMonitor": True,
                },
            },
            {
                "Name": "Music",
                "ItemId": "music",
                "CollectionType": "music",
                "LibraryOptions": {
                    "ExtractChapterImagesDuringLibraryScan": True,
                    "EnableRealtimeMonitor": False,
                },
            },
        ]
        with patch.object(EmbyServer, "_request") as req:
            req.return_value = MagicMock(
                json=MagicMock(return_value=folders),
                raise_for_status=MagicMock(),
            )
            issues = emby.check_settings_health()
        # Movies row is recommended-clean → no issue. Music row is
        # filtered out before per-flag evaluation. Result: zero issues.
        assert issues == [], f"check_settings_health must not surface issues for music libraries; got {issues}"


class TestEmbyScheduledTrickplayReadiness:
    """Emby has no Bridge-plugin equivalent — the daily Generate Trickplay
    Images task is always the registration path for sidecar tiles this
    app publishes. So the readiness check on Emby never offers a disable
    button, and a disabled-no-triggers state is Critical (not Recommended
    like on Jellyfin-with-plugin).
    """

    def _wire(self, emby, *, triggers_count: int):
        good_options = {
            "ExtractTrickplayImagesDuringLibraryScan": False,
            "ExtractChapterImagesDuringLibraryScan": False,
            "EnableRealtimeMonitor": True,
        }
        triggers = [{"Type": "DailyTrigger", "TimeOfDayTicks": 108_000_000_000}] * triggers_count

        def fake_request(method, url, **kwargs):
            if url == "/System/Info":
                return MagicMock(
                    status_code=200,
                    json=MagicMock(return_value={"Version": "4.8.0.0"}),
                    raise_for_status=MagicMock(),
                )
            if url == "/Library/VirtualFolders":
                return MagicMock(
                    status_code=200,
                    json=MagicMock(return_value=[{"Name": "Movies", "ItemId": "m", "LibraryOptions": good_options}]),
                    raise_for_status=MagicMock(),
                )
            if url == "/ScheduledTasks":
                return MagicMock(
                    status_code=200,
                    json=MagicMock(
                        return_value=[
                            {
                                "Name": "Generate Trickplay Images",
                                "Key": "RefreshTrickplayImages",
                                "Id": "sched-trickplay-id",
                                "Triggers": triggers,
                                "State": "Idle",
                            }
                        ]
                    ),
                    raise_for_status=MagicMock(),
                )
            raise AssertionError(f"unexpected {method} {url}")

        return fake_request

    def test_with_triggers_is_informational_no_disable_action(self, emby):
        """Pin the no-footgun contract: Emby NEVER offers a disable button
        for this task because doing so silently breaks trickplay (no plugin
        fallback path exists)."""
        with patch.object(EmbyServer, "_request", side_effect=self._wire(emby, triggers_count=1)):
            payload = emby.previews_readiness()

        sched = next(s for s in payload["sections"] if s["id"] == "scheduled_trickplay")
        check = sched["checks"][0]
        assert check["severity"] == "info"
        assert check["ok"] is True
        assert "disable" not in check["actions"], (
            "Emby has no plugin path — disabling the scheduled task breaks trickplay. "
            "The readiness card must NEVER offer that button."
        )

    def test_without_triggers_is_critical(self, emby):
        """Disabled task on Emby = trickplay never works."""
        with patch.object(EmbyServer, "_request", side_effect=self._wire(emby, triggers_count=0)):
            payload = emby.previews_readiness()

        sched = next(s for s in payload["sections"] if s["id"] == "scheduled_trickplay")
        check = sched["checks"][0]
        assert check["severity"] == "critical"
        assert check["ok"] is False
        assert check["actions"]["enable"]["args"] == {"enabled": True}
        # Explicit fix_action hint so the JS direction-picker doesn't
        # rely on lucky truthiness of the descriptive ``recommended``
        # string. The fix on Emby is always re-enable.
        assert check["fix_action"] == "enable", (
            f"Emby disabled-task row must declare fix_action='enable'; got {check.get('fix_action')!r}"
        )
        # The critical severity must bubble up to overall_ok so the badge
        # shows the breakage prominently. Without this, a user could have
        # trickplay totally broken and see a green Setup Health badge.
        assert payload["overall_ok"] is False


class TestEmbyApplyRecommended:
    def test_writes_only_misset_flags(self, emby):
        bad = {
            "ExtractTrickplayImagesDuringLibraryScan": True,
            "ExtractChapterImagesDuringLibraryScan": False,  # already correct
            "EnableRealtimeMonitor": False,
        }
        get_resp = MagicMock(
            json=MagicMock(return_value=[{"Name": "Movies", "ItemId": "1", "LibraryOptions": bad}]),
            raise_for_status=MagicMock(),
        )
        post_resp = MagicMock(raise_for_status=MagicMock())

        def fake(method, url, **kwargs):
            return get_resp if method == "GET" else post_resp

        with patch.object(EmbyServer, "_request", side_effect=fake) as req:
            results = emby.apply_recommended_settings()

        assert set(results.keys()) == {
            "1:ExtractTrickplayImagesDuringLibraryScan",
            "1:EnableRealtimeMonitor",
        }
        assert all(v == "ok" for v in results.values())
        sent_options = next(c for c in req.call_args_list if c.args[0] == "POST").kwargs["json_body"]["LibraryOptions"]
        assert sent_options["ExtractTrickplayImagesDuringLibraryScan"] is False
        assert sent_options["EnableRealtimeMonitor"] is True
        # Already-correct field stays at its original value.
        assert sent_options["ExtractChapterImagesDuringLibraryScan"] is False


@pytest.mark.parametrize(
    ("user_id", "item_path", "item_params", "series_path", "series_params"),
    [
        (
            None,
            "/Items",
            {
                "Ids": "ep-1",
                "Fields": "ProviderIds,ParentIndexNumber,IndexNumber,IndexNumberEnd,SeriesId,OriginalTitle",
            },
            "/Items",
            {"Ids": "series-9", "Fields": "ProviderIds,DisplayOrder"},
        ),
        (
            "u1",
            "/Users/u1/Items/ep-1",
            {"Fields": "ProviderIds,ParentIndexNumber,IndexNumber,IndexNumberEnd,SeriesId,OriginalTitle"},
            "/Users/u1/Items/series-9",
            {"Fields": "ProviderIds,DisplayOrder"},
        ),
    ],
)
def test_get_external_ids_episode_fetches_series_provider_ids(
    make_server, user_id, item_path, item_params, series_path, series_params
):
    """Mocks `_request` (not `_fetch_item_fields`) so both the item AND series

    HTTP calls — path and params — are asserted for both the API-key
    (no user_id) and user-login (with user_id) auth shapes."""
    server = make_server(user_id=user_id)
    episode = {
        "Type": "Episode",
        "ParentIndexNumber": 1,
        "IndexNumber": 2,
        "SeriesId": "series-9",
        "ProviderIds": {"Imdb": "tt7777777"},
    }
    series = {"Type": "Series", "ProviderIds": {"Tmdb": "60625", "Imdb": "tt2861424", "Tvdb": "275274"}}

    def _resp(body):
        return MagicMock(status_code=200, json=MagicMock(return_value=body))

    item_body = {"Items": [episode]} if user_id is None else episode
    series_body = {"Items": [series]} if user_id is None else series
    server._request = MagicMock(side_effect=[_resp(item_body), _resp(series_body)])

    assert server.get_external_ids("ep-1") == {
        "kind": "episode",
        "tmdb": "60625",
        "imdb": "tt2861424",
        "tvdb": "275274",
        "season": 1,
        "episode": 2,
        "episode_tvdb": None,
        "episode_order": None,
        "multi_episode": False,
    }
    assert server._request.call_args_list == [
        call("GET", item_path, params=item_params),
        call("GET", series_path, params=series_params),
    ]


@pytest.mark.parametrize(
    ("user_id", "expected_path", "expected_params"),
    [
        (None, "/Items", {"Ids": "x", "Fields": "ProviderIds"}),
        ("u1", "/Users/u1/Items/x", {"Fields": "ProviderIds"}),
    ],
)
def test_fetch_item_fields_endpoint_by_auth_shape(make_server, user_id, expected_path, expected_params):
    server = make_server(user_id=user_id)
    resp = MagicMock(status_code=200)
    resp.json.return_value = {"Items": [{"Id": "x"}]} if user_id is None else {"Id": "x"}
    server._request = MagicMock(return_value=resp)
    assert server._fetch_item_fields("x", "ProviderIds") == {"Id": "x"}
    server._request.assert_called_once_with("GET", expected_path, params=expected_params)


class TestGetExternalIdsEdgeCases:
    """Cover every branch cell: movie / episode / unknown kind, and failure paths, on Emby and on Jellyfin."""

    def test_movie_uses_own_provider_ids_with_single_fetch(self, family):
        server = family()
        movie = {
            "Type": "Movie",
            "Name": "Toy Story",
            "OriginalTitle": "Toy Story Original",
            "ProductionYear": 1995,
            "ProviderIds": {"Tmdb": "862", "Imdb": "tt0114709"},
        }
        server._fetch_item_fields = MagicMock(return_value=movie)
        # The movie's own title and year come with its ids (the Intro & Credits job log names it by them).
        assert server.get_external_ids("m-1") == {
            "kind": "movie",
            "tmdb": "862",
            "imdb": "tt0114709",
            "tvdb": None,
            "season": None,
            "episode": None,
            "title": "Toy Story",
            "year": 1995,
            "original_title": "Toy Story Original",
        }
        server._fetch_item_fields.assert_called_once_with(
            "m-1", "ProviderIds,ParentIndexNumber,IndexNumber,IndexNumberEnd,SeriesId,OriginalTitle"
        )

    def test_movie_never_reports_season_episode_even_if_fields_present(self, family):
        server = family()
        movie = {"Type": "Movie", "ParentIndexNumber": 1, "IndexNumber": 2, "ProviderIds": {"Tmdb": "1"}}
        server._fetch_item_fields = MagicMock(return_value=movie)
        result = server.get_external_ids("m")
        assert result["season"] is None
        assert result["episode"] is None

    def test_movie_never_reports_tvdb_even_if_present(self, family):
        # Movies never report a tvdb id — different id space.
        server = family()
        movie = {"Type": "Movie", "ProviderIds": {"Tmdb": "862", "Tvdb": "999"}}
        server._fetch_item_fields = MagicMock(return_value=movie)
        result = server.get_external_ids("m")
        assert result["tvdb"] is None
        assert result["tmdb"] == "862"

    def test_unknown_type_maps_to_unknown_kind_with_no_ids(self, family):
        # An unrecognised kind reports NO ids at
        # all, not just kind="unknown" with the item's own ProviderIds leaking through.
        server = family()
        item = {"Type": "MusicVideo", "ProviderIds": {"Tmdb": "1"}}
        server._fetch_item_fields = MagicMock(return_value=item)
        result = server.get_external_ids("x")
        assert result == {"kind": "unknown", "tmdb": None, "imdb": None, "tvdb": None, "season": None, "episode": None}
        server._fetch_item_fields.assert_called_once()  # no series re-fetch for an unrecognised kind

    def test_trailer_item_type_not_treated_as_movie(self, family):
        # A server-reported "Trailer" item type must fall to the unknown-kind
        # default, not be silently added to the Movie/Episode mapping.
        server = family()
        item = {"Type": "Trailer", "ProviderIds": {"Tmdb": "1"}}
        server._fetch_item_fields = MagicMock(return_value=item)
        result = server.get_external_ids("x")
        assert result["kind"] == "unknown"
        assert result["tmdb"] is None

    def test_returns_none_when_item_fetch_fails(self, family):
        server = family()
        server._fetch_item_fields = MagicMock(return_value=None)
        assert server.get_external_ids("x") is None

    def test_series_id_missing_keeps_season_episode_no_ids(self, family):
        # No SeriesId at all must not fall back
        # to the episode's own ProviderIds, and must not attempt a series re-fetch.
        server = family()
        episode = {
            "Type": "Episode",
            "ParentIndexNumber": 1,
            "IndexNumber": 1,
            "ProviderIds": {"Imdb": "tt1111111"},
        }
        server._fetch_item_fields = MagicMock(return_value=episode)
        result = server.get_external_ids("ep")
        assert result == {
            "kind": "episode",
            "tmdb": None,
            "imdb": None,
            "tvdb": None,
            "season": 1,
            "episode": 1,
            "episode_tvdb": None,
            "episode_order": None,
            "multi_episode": False,
        }
        server._fetch_item_fields.assert_called_once()

    def test_series_fetch_failure_keeps_season_episode_no_ids(self, family):
        # Verified on a real Jellyfin: a failed/empty
        # series re-fetch must NEVER fall back to the episode's own (wrong,
        # per-episode) ProviderIds — that leaks an episode id into the series-id
        # slot. kind/season/episode are still reported; ids stay None.
        server = family()
        episode = {
            "Type": "Episode",
            "ParentIndexNumber": 1,
            "IndexNumber": 1,
            "SeriesId": "s1",
            "ProviderIds": {"Imdb": "tt1111111"},
        }
        server._fetch_item_fields = MagicMock(side_effect=[episode, None])
        result = server.get_external_ids("ep")
        assert result == {
            "kind": "episode",
            "tmdb": None,
            "imdb": None,
            "tvdb": None,
            "season": 1,
            "episode": 1,
            "episode_tvdb": None,
            "episode_order": "?",
            "multi_episode": False,
        }

    def test_season_episode_always_read_from_the_episode_item_not_the_series(self, family):
        # Season/episode numbers must come from the episode's own fields even
        # if the series dict happens to define same-named fields too.
        server = family()
        episode = {"Type": "Episode", "ParentIndexNumber": 1, "IndexNumber": 2, "SeriesId": "s1", "ProviderIds": {}}
        series = {"Type": "Series", "ParentIndexNumber": 99, "IndexNumber": 99, "ProviderIds": {"Tmdb": "1"}}
        server._fetch_item_fields = MagicMock(side_effect=[episode, series])
        result = server.get_external_ids("ep")
        assert result["season"] == 1
        assert result["episode"] == 2

    def test_empty_provider_value_treated_as_missing(self, family):
        server = family()
        movie = {"Type": "Movie", "ProviderIds": {"Tmdb": "", "Imdb": "tt1"}}
        server._fetch_item_fields = MagicMock(return_value=movie)
        result = server.get_external_ids("m")
        assert result["tmdb"] is None
        assert result["imdb"] == "tt1"


class TestFetchItemFieldsEdgeCases:
    @pytest.mark.parametrize("user_id", [None, "u1"])
    def test_returns_none_on_http_error(self, family, user_id):
        # Parametrised over both auth shapes: raise_for_status is called
        # separately on each branch's response, so a mutant that drops it
        # from only one branch must still be caught.
        server = family(user_id=user_id)
        resp = MagicMock()
        resp.raise_for_status.side_effect = requests.HTTPError("404")
        # A truthy, dict-shaped body proves the None comes from raise_for_status
        # being honoured, not just from an unconfigured mock falling through
        # the "not a dict" guard.
        resp.json.return_value = {"Id": "x"} if user_id else {"Items": [{"Id": "x"}]}
        server._request = MagicMock(return_value=resp)
        assert server._fetch_item_fields("x", "ProviderIds") is None

    @pytest.mark.parametrize("user_id", [None, "u1"])
    @pytest.mark.parametrize(
        ("failure", "raises"),
        [
            (requests.Timeout("read timed out"), True),
            (requests.ConnectionError("refused"), True),
            (requests.HTTPError("500"), False),
            (ValueError("not json"), False),
        ],
        ids=["timeout", "refused", "http-error", "not-json"],
    )
    def test_raise_no_answer_raises_only_when_the_server_gave_no_http_answer(self, family, user_id, failure, raises):
        # A caller that would ask the same server again (the read-back's "is the item gone?") skips that on no answer.
        server = family(user_id=user_id)
        if raises:
            server._request = MagicMock(side_effect=failure)
        else:
            resp = MagicMock(status_code=200)
            resp.raise_for_status.side_effect = failure if isinstance(failure, requests.HTTPError) else None
            resp.json.side_effect = failure if isinstance(failure, ValueError) else None
            server._request = MagicMock(return_value=resp)
        assert server._fetch_item_fields("x", "Chapters") is None
        if raises:
            with pytest.raises(type(failure)):
                server._fetch_item_fields("x", "Chapters", raise_no_answer=True)
        else:
            assert server._fetch_item_fields("x", "Chapters", raise_no_answer=True) is None

    def test_empty_items_list_returns_none(self, family):
        server = family(user_id=None)
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"Items": []}
        server._request = MagicMock(return_value=resp)
        assert server._fetch_item_fields("x", "ProviderIds") is None

    def test_non_dict_response_returns_none(self, family):
        server = family(user_id="u1")
        resp = MagicMock(status_code=200)
        resp.json.return_value = ["not", "a", "dict"]
        server._request = MagicMock(return_value=resp)
        assert server._fetch_item_fields("x", "ProviderIds") is None


class TestChapterMarkers:
    """``get_chapter_markers``: Emby's intro/credits markers live in the item's Chapters."""

    def test_maps_chapters_to_marker_rows(self, make_server):
        server = make_server()
        server._fetch_item_fields = MagicMock(
            return_value={
                "Chapters": [
                    {"StartPositionTicks": 1_267_710_000, "MarkerType": "IntroStart", "Name": "Intro"},
                    {"StartPositionTicks": 0, "Name": "Chapter 1"},
                    {"StartPositionTicks": 12_950_004_999, "MarkerType": "CreditsStart"},
                ]
            }
        )
        assert server.get_chapter_markers("42") == [
            {"marker_type": "IntroStart", "start_ms": 126_771, "name": "Intro"},
            {"marker_type": "Chapter", "start_ms": 0, "name": "Chapter 1"},
            {"marker_type": "CreditsStart", "start_ms": 1_295_000, "name": ""},
        ]
        server._fetch_item_fields.assert_called_once_with("42", "Chapters", raise_no_answer=False)
        server.get_chapter_markers("42", raise_no_answer=True)
        assert server._fetch_item_fields.call_args == call("42", "Chapters", raise_no_answer=True)

    def test_lookup_failure_is_none(self, make_server):
        server = make_server()
        server._fetch_item_fields = MagicMock(return_value=None)
        assert server.get_chapter_markers("42") is None

    def test_no_chapters_is_empty(self, make_server):
        server = make_server()
        server._fetch_item_fields = MagicMock(return_value={"Chapters": None})
        assert server.get_chapter_markers("42") == []

    def test_malformed_rows_are_skipped(self, make_server):
        server = make_server()
        server._fetch_item_fields = MagicMock(
            return_value={
                "Chapters": [
                    "junk",
                    {"MarkerType": "IntroStart", "Name": "no start"},
                    {"StartPositionTicks": "abc", "MarkerType": "IntroEnd"},
                    {"StartPositionTicks": True, "MarkerType": "IntroEnd"},
                    {"StartPositionTicks": 20_000, "MarkerType": "IntroEnd", "Name": "ok"},
                ]
            }
        )
        assert server.get_chapter_markers("42") == [{"marker_type": "IntroEnd", "start_ms": 2, "name": "ok"}]


class TestRuntime:
    """``get_runtime_ms``: the Inspector's timeline scale for a file whose own length isn't stored yet."""

    def test_ticks_become_milliseconds(self, make_server):
        server = make_server()
        server._fetch_item_fields = MagicMock(return_value={"RunTimeTicks": 13_220_004_999})
        assert server.get_runtime_ms("42") == 1_322_000
        server._fetch_item_fields.assert_called_once_with("42", "Path")

    @pytest.mark.parametrize(
        ("user_id", "path", "params", "body"),
        [
            ("u1", "/Users/u1/Items/42", {"Fields": "Path"}, {"Id": "42", "RunTimeTicks": 26_400_000_000}),
            (
                None,
                "/Items",
                {"Ids": "42", "Fields": "Path"},
                {"Items": [{"Id": "42", "RunTimeTicks": 26_400_000_000}]},
            ),
        ],
        ids=["per-user", "api-key"],
    )
    def test_reads_the_length_on_either_route(self, make_server, user_id, path, params, body):
        server = make_server(user_id=user_id)
        resp = MagicMock(status_code=200)
        resp.json.return_value = body
        server._request = MagicMock(return_value=resp)
        assert server.get_runtime_ms("42") == 2_640_000
        server._request.assert_called_once_with("GET", path, params=params)

    @pytest.mark.parametrize(
        "item",
        [None, {}, {"RunTimeTicks": None}, {"RunTimeTicks": 0}, {"RunTimeTicks": "123"}, {"RunTimeTicks": True}],
        ids=["unfetched", "missing", "null", "zero", "text", "bool"],
    )
    def test_no_usable_length_is_none(self, make_server, item):
        server = make_server()
        server._fetch_item_fields = MagicMock(return_value=item)
        assert server.get_runtime_ms("42") is None


def _json_resp(status, body=None, *, json_error=False):
    resp = MagicMock(status_code=status)
    if json_error:
        resp.json.side_effect = ValueError("no JSON")
    else:
        resp.json.return_value = body
    return resp


class TestPluginNames:
    """``get_plugin_names``: which plugins are installed (an intro-DB importer makes the server's markers crowd copies)."""

    def test_lists_the_installed_plugin_names(self, make_server):
        server = make_server()
        body = [{"Name": "TheIntroDB", "Version": "1.1.0.1"}, {"Name": "Trakt"}, {"Version": "no name"}, "junk"]
        server._request = MagicMock(return_value=_json_resp(200, body))
        assert server.get_plugin_names() == ["TheIntroDB", "Trakt"]
        server._request.assert_called_once_with("GET", "/Plugins", timeout=10)

    @pytest.mark.parametrize(
        ("side_effect", "resp"),
        [
            pytest.param(None, _json_resp(401, None, json_error=True), id="401"),
            pytest.param(None, _json_resp(403, None, json_error=True), id="403-not-admin"),
            pytest.param(None, _json_resp(500, None, json_error=True), id="500"),
            pytest.param(None, _json_resp(200, None, json_error=True), id="200-not-json"),
            pytest.param(None, _json_resp(200, {"Items": []}), id="200-not-a-list"),
            pytest.param(requests.Timeout("x"), None, id="timeout"),
        ],
    )
    def test_unknown_is_none(self, make_server, side_effect, resp):
        server = make_server()
        server._request = MagicMock(side_effect=side_effect, return_value=resp)
        assert server.get_plugin_names() is None


class TestEmbyMarkersReadiness:
    """Intro & Credits on Emby's Setup Health card.

    Emby's previews need no plugin, so both rows are new here. They use the section id ``plugin`` and the
    first-check ``current`` convention ("not installed" or a version) that the shipped install controls read.
    """

    MARKERS_ON = {"enabled": True, "library_ids": None, "emby": {"on_emby_redetect": "restore"}}
    MARKERS_OFF = {"enabled": False, "library_ids": None, "emby": {"on_emby_redetect": "restore"}}

    def _wire(self):
        good_options = {
            "ExtractTrickplayImagesDuringLibraryScan": False,
            "ExtractChapterImagesDuringLibraryScan": False,
            "EnableRealtimeMonitor": True,
        }

        def fake_request(method, url, **kwargs):
            if url == "/System/Info":
                return MagicMock(
                    status_code=200,
                    json=MagicMock(return_value={"Version": "4.10.0.40"}),
                    raise_for_status=MagicMock(),
                )
            if url == "/Library/VirtualFolders":
                return MagicMock(
                    status_code=200,
                    json=MagicMock(return_value=[{"Name": "Movies", "ItemId": "m", "LibraryOptions": good_options}]),
                    raise_for_status=MagicMock(),
                )
            if url == "/ScheduledTasks":
                return MagicMock(
                    status_code=200,
                    json=MagicMock(
                        return_value=[
                            {
                                "Name": "Generate Trickplay Images",
                                "Key": "RefreshTrickplayImages",
                                "Id": "sched-trickplay-id",
                                "Triggers": [{"Type": "DailyTrigger", "TimeOfDayTicks": 108_000_000_000}],
                                "State": "Idle",
                                "Description": "Creates trickplay previews for videos.",
                            }
                        ]
                    ),
                    raise_for_status=MagicMock(),
                )
            raise AssertionError(f"unexpected {method} {url}")

        return fake_request

    def _readiness(
        self,
        markers: dict,
        capability: dict,
        *,
        catalog_listed=_SENTINEL,
        calls: list | None = None,
        server=None,
    ):
        def status_payload(live, config):
            if calls is not None:
                calls.append((live, config.id))
            return {
                "server_id": config.id,
                "server_type": "emby",
                "enabled": True,
                "settings": {},
                "capability": capability,
                "can_show": ["intro", "credits"],
                "libraries": [],
            }

        emby = server if server is not None else EmbyServer(_emby_config(markers=markers))
        # ``catalog_listed`` unset means the client's own catalogue read must never be reached.
        listed = patch.object(
            EmbyServer,
            "bridge_catalog_listed",
            return_value=catalog_listed,
            side_effect=None if catalog_listed is not _SENTINEL else AssertionError("catalogue read not expected"),
        )
        with (
            patch.object(EmbyServer, "_request", side_effect=self._wire()),
            patch("media_preview_generator.markers.inspect.server_status_payload", status_payload),
            listed,
        ):
            return emby.previews_readiness()

    @staticmethod
    def _capability(state: str, **details) -> dict:
        return {"state": state, "message": "", "details": details, "warning": ""}

    @staticmethod
    def _plugin_section(payload: dict) -> dict:
        sections = [s for s in payload["sections"] if s["id"] == "plugin"]
        assert len(sections) == 1, f"expected exactly one plugin section, got {len(sections)}"
        return sections[0]

    def test_feature_off_emits_the_one_row_and_no_plugin_section(self):
        """P-R6, and the badge: an Emby that isn't sent markers must not grow a plugin section at all.

        ``servers.js _deriveBadgeState`` reads the plugin section's first check to label the card "ready
        (instant)" / "ready (next scan)" — emitting one for a user who never asked for markers would relabel
        every Emby card.
        """
        calls: list = []

        payload = self._readiness(self.MARKERS_OFF, self._capability("ready"), calls=calls)

        assert [s["id"] for s in payload["sections"] if s["id"] == "plugin"] == []
        section = next(s for s in payload["sections"] if s["id"] == "markers")
        assert section["title"] == "Intro & Credits"
        row = section["checks"][0]
        assert row["id"] == "markers_off"
        assert row["label"] == "Intro & Credits is off for this server"
        assert row["severity"] == "recommended"
        assert row["ok"] is True
        assert row["current"] is None and row["recommended"] is None
        assert calls == [], "the capability of a server with the feature off must never be probed"
        assert payload["overall_ok"] is True

    def test_plugin_missing_and_listed_in_the_catalogue_offers_the_install(self):
        calls: list = []
        emby = EmbyServer(_emby_config(markers=self.MARKERS_ON))

        payload = self._readiness(
            self.MARKERS_ON, self._capability("needs_plugin", catalog_listed=True), calls=calls, server=emby
        )

        # The status is asked for THIS live client and THIS server's config — passing None would take
        # ``_preview_capability``'s "couldn't set up a connection" branch and the rows below would vanish.
        assert calls == [(emby, "emby-1")]
        section = self._plugin_section(payload)
        assert [c["id"] for c in section["checks"]] == ["markers_plugin_installed"]
        # The subheading the card prints over the rows; the plugin's name is the row's own label.
        assert section["title"] == "Plugin"
        row = section["checks"][0]
        assert row["label"] == "Media Preview Bridge for Emby plugin"
        assert row["severity"] == "critical"
        assert row["ok"] is False
        # The install controls read this exact value off the section's FIRST check.
        assert row["current"] == "not installed"
        assert row["recommended"] == "installed"
        assert row["reason"] == "Without it, nothing can send markers to this server."
        assert row["tooltip"] == "Emby takes intro and credits markers only through this plugin."
        assert row["actions"]["enable"]["action"] == "install_plugin"
        assert row["fix_action"] == "enable"
        assert payload["overall_ok"] is False
        assert [s["id"] for s in payload["sections"] if s["id"] == "markers"] == []

    def test_plugin_missing_and_not_in_the_catalogue_has_no_button(self):
        """No action → the shipped "Change in Emby UI" badge, and the manual-install reason."""
        payload = self._readiness(self.MARKERS_ON, self._capability("needs_plugin", catalog_listed=False))

        row = self._plugin_section(payload)["checks"][0]
        assert row["actions"] == {}
        assert "fix_action" not in row
        assert row["reason"] == (
            "This Emby's plugin catalog doesn't list it. Install it by hand. The guide is in the Intro & Credits tab."
        )
        assert payload["overall_ok"] is False

    def test_an_unreadable_catalogue_offers_no_button_but_claims_nothing(self):
        """Same rule as the Edit tab: only a confirmed listing offers the button.

        A catalogue that couldn't be read is not a catalogue that doesn't list the plugin — saying so would
        make the card contradict the Intro & Credits tab, which stays quiet about it.
        """
        payload = self._readiness(self.MARKERS_ON, self._capability("needs_plugin", catalog_listed=None))

        row = self._plugin_section(payload)["checks"][0]
        assert row["actions"] == {}
        assert row["reason"] == (
            "Couldn't read this Emby's plugin catalog. Install it by hand. The guide is in the Intro & Credits tab."
        )

    def test_installed_plugin_with_markers_support_passes(self):
        payload = self._readiness(self.MARKERS_ON, self._capability("ready", plugin_version="1.4.0"))

        section = self._plugin_section(payload)
        assert [c["id"] for c in section["checks"]] == ["markers_plugin_installed"]
        row = section["checks"][0]
        assert row["ok"] is True
        assert row["severity"] == "critical"
        assert row["current"] == "1.4.0"
        assert row["actions"] == {}
        assert payload["overall_ok"] is True

    def test_installed_plugin_without_a_version_still_reads_as_installed(self):
        """The install controls only ask "is it the string 'not installed'" — never emit that when it is."""
        payload = self._readiness(self.MARKERS_ON, self._capability("ready"))

        assert self._plugin_section(payload)["checks"][0]["current"] == "installed"

    def test_outdated_plugin_adds_a_recommended_row_with_an_update(self):
        payload = self._readiness(
            self.MARKERS_ON, self._capability("plugin_outdated", plugin_version="1.2.0"), catalog_listed=True
        )

        checks = self._plugin_section(payload)["checks"]
        assert [c["id"] for c in checks] == ["markers_plugin_installed", "markers_plugin_outdated"]
        assert checks[0]["current"] == "1.2.0"
        assert checks[0]["ok"] is True
        outdated = checks[1]
        assert outdated["label"] == "The plugin is too old for intro and credits markers"
        assert outdated["severity"] == "recommended"
        assert outdated["ok"] is False
        assert (outdated["current"], outdated["recommended"]) == ("1.2.0", "newest")
        assert outdated["reason"] == "Previews still work. Markers wait until it's updated."
        # Not "install_plugin" — see the Jellyfin twin: an update can't wait on "the plugin appeared".
        assert outdated["actions"]["enable"]["action"] == "update_plugin"
        assert outdated["fix_action"] == "enable"
        # A recommendation never turns the card's header red.
        assert payload["overall_ok"] is True

    def test_outdated_plugin_not_in_the_catalogue_has_no_update_button(self):
        payload = self._readiness(
            self.MARKERS_ON, self._capability("plugin_outdated", plugin_version="1.2.0"), catalog_listed=False
        )

        outdated = self._plugin_section(payload)["checks"][1]
        assert outdated["actions"] == {}
        assert "fix_action" not in outdated

    @pytest.mark.parametrize("state", ["unreachable", "misconfigured", "unknown"])
    def test_a_capability_that_knows_nothing_emits_no_section(self, state):
        payload = self._readiness(self.MARKERS_ON, self._capability(state))

        assert [s["id"] for s in payload["sections"] if s["id"] in ("plugin", "markers")] == []
        assert payload["overall_ok"] is True

    @pytest.mark.parametrize(
        ("state", "extra"),
        [
            ("needs_plugin", {"catalog_listed": True}),
            ("needs_plugin", {"catalog_listed": False}),
            ("plugin_outdated", {"plugin_version": "1.2.0"}),
            ("ready", {"plugin_version": "1.4.0"}),
        ],
    )
    def test_no_marker_row_is_ever_severity_info(self, state, extra):
        """``servers.js _partitionChecks`` drops every ``info`` row, so one here would never render."""
        payload = self._readiness(self.MARKERS_ON, self._capability(state, **extra), catalog_listed=True)

        rows = [c for s in payload["sections"] for c in s["checks"] if c["id"].startswith("markers_")]
        assert rows, "expected at least one Intro & Credits row"
        assert all(row["severity"] in ("critical", "recommended") for row in rows)


class TestSetVendorExtraction:
    def test_skips_music_libraries_and_absent_trickplay_key(self, emby):
        folders = [
            {"ItemId": "m1", "Name": "Movies", "CollectionType": "movies", "LibraryOptions": {}},
            {"ItemId": "mu", "Name": "Music", "CollectionType": "music", "LibraryOptions": {}},
        ]
        get_resp = MagicMock()
        get_resp.json.return_value = folders
        post_resp = MagicMock()
        with patch.object(EmbyServer, "_request", side_effect=[get_resp, post_resp]) as req:
            result = emby.set_vendor_extraction(scan_extraction=False)

        assert result == {"m1": "ok"}
        posted = req.call_args_list[1].kwargs["json_body"]
        assert posted["Id"] == "m1"
        assert posted["LibraryOptions"] == {"ExtractChapterImagesDuringLibraryScan": False}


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
