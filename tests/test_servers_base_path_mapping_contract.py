"""Contract tests for ``MediaServer`` path-mapping handling.

The base class centralises path-mapping translation so every subclass
(Plex, Emby, Jellyfin) handles webhook paths the same way:

* ``resolve_remote_path_to_item_id(canonical_path)`` expands the
  canonical path through ``expand_path_mapping_candidates`` and calls
  the subclass hook ``_resolve_one_path(server_view_path)`` for each
  candidate. First non-None hit wins.
* ``trigger_refresh(item_id=..., remote_path=...)`` does the same
  expansion and calls ``_trigger_path_refresh`` once per candidate
  (multi-mount nudge fan-out — Plex, Emby, Jellyfin all do this
  identically). When ``item_id`` is supplied it ALSO calls
  ``_trigger_item_refresh`` once.

The tests below run against a deterministic in-memory stub subclass so
the contract surface is asserted without HTTP. Subclass-specific
behaviour (the actual API call inside each hook) is covered by the
existing per-vendor test modules.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
import requests

from media_preview_generator.servers import EmbyServer, JellyfinServer, PlexServer
from media_preview_generator.servers.base import (
    ConnectionResult,
    ItemLookupError,
    Library,
    MediaItem,
    MediaServer,
    MediaSuggestion,
    ServerConfig,
    ServerNoAnswerError,
    ServerType,
    WebhookEvent,
)


class _StubServer(MediaServer):
    """Records the calls to the hooks the base class delegates to, so its
    behaviour is observable without any HTTP interaction.
    """

    def __init__(
        self,
        path_mappings: list[dict[str, Any]] | None = None,
        resolve_returns: dict[str, str] | None = None,
        path_refresh_raises: dict[str, Exception] | None = None,
    ) -> None:
        super().__init__(server_id="stub-1", name="Stub")
        self._mappings = path_mappings or []
        self._resolve_returns = resolve_returns or {}
        self._path_refresh_raises = path_refresh_raises or {}
        self.resolve_calls: list[str] = []
        self.resolve_scopes: list[Any] = []
        self.path_refresh_calls: list[str] = []
        self.path_deleted_calls: list[str] = []
        self.item_refresh_calls: list[str] = []

    # ------------------------------------------------------------------
    # Required abstract MediaServer surface (irrelevant to these tests
    # but must exist for instantiation).
    @property
    def type(self) -> ServerType:
        return ServerType.PLEX

    @property
    def path_mappings(self) -> list[dict[str, Any]]:
        return self._mappings

    def test_connection(self) -> ConnectionResult:
        return ConnectionResult(ok=True, message="stub")

    def list_libraries(self) -> list[Library]:
        return []

    def list_items(self, library_id: str) -> Iterator[MediaItem]:
        return iter(())

    def search_items(self, query: str, limit: int = 50) -> list[MediaItem]:
        return []

    def search_suggestions(self, query: str, limit: int = 20) -> list[MediaSuggestion]:
        return []

    def resolve_item_to_remote_path(self, item_id: str) -> str | None:
        return None

    def parse_webhook(self, payload: dict[str, Any] | bytes, headers: dict[str, str]) -> WebhookEvent | None:
        return None

    # ------------------------------------------------------------------
    # The hooks the base class delegates to.
    def _resolve_one_path(self, server_view_path: str, *, library_ids=None) -> str | None:
        self.resolve_calls.append(server_view_path)
        self.resolve_scopes.append(library_ids)
        answer = self._resolve_returns.get(server_view_path)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def _trigger_path_refresh(self, server_view_path: str) -> None:
        self.path_refresh_calls.append(server_view_path)
        if server_view_path in self._path_refresh_raises:
            raise self._path_refresh_raises[server_view_path]

    def _trigger_path_deleted(self, server_view_path: str) -> None:
        self.path_deleted_calls.append(server_view_path)

    def _trigger_item_refresh(self, item_id: str) -> None:
        self.item_refresh_calls.append(item_id)


# ---------------------------------------------------------------------------
# resolve_remote_path_to_item_id contract
# ---------------------------------------------------------------------------


class TestResolveBaseClassContract:
    """The base class wraps ``_resolve_one_path`` with path-mapping
    translation, so a server that stores a file under another path is
    asked about that path too.
    """

    def test_walks_every_mapped_candidate_when_first_misses(self):
        """A file the server holds under the untranslated path is still found, after the server's own form."""
        srv = _StubServer(
            path_mappings=[{"plex_prefix": "/mnt", "local_prefix": "/data"}],
            resolve_returns={"/data/x.mkv": "found-via-data"},
        )
        assert srv.resolve_remote_path_to_item_id("/data/x.mkv") == "found-via-data"
        assert srv.resolve_calls == ["/mnt/x.mkv", "/data/x.mkv"]

    def test_a_hit_on_the_servers_own_form_takes_one_request(self):
        """The usual case on a mapped server: it stores the translated path."""
        srv = _StubServer(
            path_mappings=[{"plex_prefix": "/mnt", "local_prefix": "/data"}],
            resolve_returns={"/mnt/x.mkv": "found"},
        )
        assert srv.resolve_remote_path_to_item_id("/data/x.mkv") == "found"
        assert srv.resolve_calls == ["/mnt/x.mkv"]

    def test_with_no_mappings_calls_once_with_canonical(self):
        """No path_mappings configured → exactly one call with the raw
        canonical path.
        """
        srv = _StubServer(path_mappings=[])
        srv.resolve_remote_path_to_item_id("/data/x.mkv")
        assert srv.resolve_calls == ["/data/x.mkv"]

    def test_returns_none_when_all_candidates_miss(self):
        srv = _StubServer(
            path_mappings=[{"plex_prefix": "/mnt", "local_prefix": "/data"}],
            resolve_returns={},  # nobody knows this path
        )
        assert srv.resolve_remote_path_to_item_id("/data/x.mkv") is None
        assert srv.resolve_calls == ["/mnt/x.mkv", "/data/x.mkv"]

    def test_empty_remote_path_returns_none_without_calling_hook(self):
        srv = _StubServer()
        assert srv.resolve_remote_path_to_item_id("") is None
        assert srv.resolve_calls == []

    @pytest.mark.parametrize("library_ids", [None, ["2", "3"]])
    def test_library_scope_reaches_every_candidate(self, library_ids):
        srv = _StubServer(path_mappings=[{"plex_prefix": "/mnt", "local_prefix": "/data"}])
        assert srv.resolve_remote_path_to_item_id("/data/x.mkv", library_ids=library_ids) is None
        assert srv.resolve_calls == ["/mnt/x.mkv", "/data/x.mkv"]
        assert srv.resolve_scopes == [library_ids, library_ids]

    @pytest.mark.parametrize(
        "row",
        [
            pytest.param({"remote_prefix": "/mnt", "local_prefix": "/data"}, id="remote_prefix_only"),
            pytest.param({"plex_prefix": "/mnt", "local_prefix": "/data"}, id="plex_prefix_only"),
            pytest.param(
                {"remote_prefix": "/mnt", "plex_prefix": "/stale", "local_prefix": "/data"},
                id="both_remote_wins",
            ),
        ],
    )
    def test_mapped_candidate_comes_from_remote_prefix_or_legacy_plex_prefix(self, row):
        """The documented ``remote_prefix`` key maps paths for item lookup, like legacy ``plex_prefix``."""
        srv = _StubServer(path_mappings=[row], resolve_returns={"/mnt/x.mkv": "item-1"})
        assert srv.resolve_remote_path_to_item_id("/data/x.mkv") == "item-1"
        assert srv.resolve_calls == ["/mnt/x.mkv"]


# ---------------------------------------------------------------------------
# trigger_refresh contract — multi-mount nudge fan-out
# ---------------------------------------------------------------------------


class TestTriggerRefreshBaseClassContract:
    """``trigger_refresh`` calls ``_trigger_path_refresh`` once per
    mapped candidate, so a multi-disk install nudges every disk the file
    might be on.
    """

    def test_fires_one_nudge_per_mapped_candidate(self):
        """Two mappings of one folder and the path itself are three nudges."""
        srv = _StubServer(
            path_mappings=[
                {"plex_prefix": "/mnt/a", "local_prefix": "/data"},
                {"plex_prefix": "/mnt/b", "local_prefix": "/data"},
            ],
        )
        srv.trigger_refresh(item_id=None, remote_path="/data/x.mkv")
        # 3 candidates: original /data/x.mkv + 2 mapped expansions.
        assert sorted(srv.path_refresh_calls) == sorted(
            [
                "/data/x.mkv",
                "/mnt/a/x.mkv",
                "/mnt/b/x.mkv",
            ]
        ), f"Expected one nudge per candidate; got {srv.path_refresh_calls!r}"

    def test_swallows_per_candidate_exceptions(self):
        """One candidate raises (transient HTTP error, plugin 404) →
        the others still get nudged. Best-effort contract — the goal is
        for the file to be picked up by ANY mapped path's scan, so a
        single failure shouldn't block the rest.
        """
        srv = _StubServer(
            path_mappings=[{"plex_prefix": "/mnt", "local_prefix": "/data"}],
            path_refresh_raises={"/data/x.mkv": RuntimeError("connection refused")},
        )
        # Must not raise.
        srv.trigger_refresh(item_id=None, remote_path="/data/x.mkv")
        # Both candidates were attempted (the failing one was logged + skipped).
        assert sorted(srv.path_refresh_calls) == sorted(["/data/x.mkv", "/mnt/x.mkv"])

    def test_fires_item_refresh_only_when_item_id_present(self):
        srv = _StubServer()
        srv.trigger_refresh(item_id=None, remote_path=None)
        assert srv.item_refresh_calls == []
        assert srv.path_refresh_calls == []

        srv.trigger_refresh(item_id="abc-123", remote_path=None)
        assert srv.item_refresh_calls == ["abc-123"]
        assert srv.path_refresh_calls == []

    def test_fires_both_path_and_item_refresh_when_both_present(self):
        srv = _StubServer()
        srv.trigger_refresh(item_id="abc-123", remote_path="/data/x.mkv")
        assert srv.item_refresh_calls == ["abc-123"]
        assert srv.path_refresh_calls == ["/data/x.mkv"]

    def test_no_path_mappings_with_remote_path_fires_single_nudge(self):
        srv = _StubServer(path_mappings=[])
        srv.trigger_refresh(item_id=None, remote_path="/data/x.mkv")
        assert srv.path_refresh_calls == ["/data/x.mkv"]

    def test_empty_remote_path_skips_path_refresh(self):
        srv = _StubServer()
        srv.trigger_refresh(item_id=None, remote_path="")
        assert srv.path_refresh_calls == []
        assert srv.item_refresh_calls == []


class TestDeletedPathsThatStillExist:
    """Sonarr and Radarr list an overwritten file as deleted on an in-place upgrade. A server told so about a file that
    is still there would drop its library entry."""

    def test_a_file_still_on_disk_is_not_reported(self, tmp_path):
        upgraded = tmp_path / "Movie.mkv"
        upgraded.write_bytes(b"new release")
        srv = _StubServer(path_mappings=[{"remote_prefix": "/server/media", "local_prefix": str(tmp_path)}])
        srv.trigger_refresh(item_id=None, remote_path=None, deleted_paths=[str(upgraded)])
        assert srv.path_deleted_calls == []

    def test_a_missing_file_is_reported_once_per_mapped_path(self, tmp_path):
        gone = str(tmp_path / "Movie.mkv")
        srv = _StubServer(path_mappings=[{"remote_prefix": "/server/media", "local_prefix": str(tmp_path)}])
        srv.trigger_refresh(item_id=None, remote_path=None, deleted_paths=[gone])
        assert srv.path_deleted_calls == [gone, "/server/media/Movie.mkv"]

    def test_a_mapped_path_that_is_a_file_on_disk_is_not_reported(self, tmp_path):
        old_disk, new_disk = tmp_path / "old", tmp_path / "new"
        new_disk.mkdir()
        (new_disk / "Movie.mkv").write_bytes(b"moved here")
        gone = str(old_disk / "Movie.mkv")
        srv = _StubServer(path_mappings=[{"remote_prefix": str(new_disk), "local_prefix": str(old_disk)}])
        srv.trigger_refresh(item_id=None, remote_path=None, deleted_paths=[gone])
        assert srv.path_deleted_calls == [gone]


# ---------------------------------------------------------------------------
# Every concrete server inherits the same contract: one that overrode
# resolve_remote_path_to_item_id or trigger_refresh and skipped the base
# class's path mapping would fail here.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("server_cls", "server_type", "auth"),
    [
        pytest.param(PlexServer, ServerType.PLEX, {"token": "t"}, id="plex"),
        pytest.param(EmbyServer, ServerType.EMBY, {"method": "api_key", "api_key": "k"}, id="emby"),
        pytest.param(JellyfinServer, ServerType.JELLYFIN, {"method": "api_key", "api_key": "k"}, id="jellyfin"),
    ],
)
class TestSubclassesInheritBaseContract:
    """Each server overrides only the hooks (``_resolve_one_path``,
    ``_trigger_path_refresh``, ``_trigger_item_refresh``), never the public
    methods that translate paths.
    """

    @staticmethod
    def _make_server(server_cls, server_type, auth):
        return server_cls(
            ServerConfig(
                id=f"{server_type.value}-1",
                type=server_type,
                name=f"Test {server_type.value}",
                enabled=True,
                url="http://localhost:1234",
                auth=auth,
                libraries=[],
                path_mappings=[{"plex_prefix": "/mnt", "local_prefix": "/data"}],
            )
        )

    def test_resolve_walks_mapped_candidates(self, server_cls, server_type, auth, monkeypatch):
        srv = self._make_server(server_cls, server_type, auth)
        calls: list[str] = []

        def fake_resolve_one_path(self_, path, *, library_ids=None):
            calls.append(path)
            return None  # force every candidate to be tried

        monkeypatch.setattr(server_cls, "_resolve_one_path", fake_resolve_one_path)
        assert srv.resolve_remote_path_to_item_id("/data/x.mkv") is None
        assert calls == ["/mnt/x.mkv", "/data/x.mkv"]

    def test_trigger_refresh_fires_per_candidate(self, server_cls, server_type, auth, monkeypatch):
        srv = self._make_server(server_cls, server_type, auth)
        path_calls: list[str] = []

        def fake_trigger_path_refresh(self_, path):
            path_calls.append(path)

        monkeypatch.setattr(server_cls, "_trigger_path_refresh", fake_trigger_path_refresh)
        srv.trigger_refresh(item_id=None, remote_path="/data/x.mkv")
        assert sorted(path_calls) == ["/data/x.mkv", "/mnt/x.mkv"]

    def test_nothing_more_is_sent_to_a_server_that_gives_no_answer(self, server_cls, server_type, auth, monkeypatch):
        """Three mapped spellings, a deleted file and an item refresh: each would wait out its own timeout."""
        srv = self._make_server(server_cls, server_type, auth)
        sent: list[str] = []

        def no_answer(self_, *args, **kwargs):
            sent.append(args[0] if args else "request")
            raise requests.ConnectTimeout("timed out")

        monkeypatch.setattr(server_cls, "_trigger_path_refresh", no_answer)
        monkeypatch.setattr(server_cls, "_trigger_path_deleted", no_answer)
        monkeypatch.setattr(server_cls, "_trigger_item_refresh", no_answer)

        requested = srv.trigger_refresh(item_id="7", remote_path="/data/x.mkv", deleted_paths=["/data/gone.mkv"])

        assert requested is False
        assert sent == ["/data/x.mkv"]

    def test_trigger_refresh_says_whether_a_scan_was_requested(self, server_cls, server_type, auth, monkeypatch):
        srv = self._make_server(server_cls, server_type, auth)
        for answers, requested in (([False, True], True), ([False, False], False)):
            replies = iter(answers)
            monkeypatch.setattr(
                server_cls, "_trigger_path_refresh", lambda _self, _path, replies=replies: next(replies)
            )

            assert srv.trigger_refresh(item_id=None, remote_path="/data/x.mkv") is requested


_TWO_SPELLINGS = [{"remote_prefix": "/data", "local_prefix": "/mnt"}]


class TestCouldntAskIsNotAbsent:
    """``find_item_id`` keeps "the server doesn't have it" (None) apart from "couldn't ask" (raises);
    ``resolve_remote_path_to_item_id`` gives None for both."""

    def test_a_spelling_that_could_not_be_asked_is_an_error_when_no_other_finds_the_file(self):
        server = _StubServer(_TWO_SPELLINGS, resolve_returns={"/mnt/a.mkv": ItemLookupError("HTTP 500")})

        with pytest.raises(ItemLookupError, match="HTTP 500"):
            server.find_item_id("/mnt/a.mkv")

        assert server.resolve_calls == ["/data/a.mkv", "/mnt/a.mkv"]  # the server's own form first
        assert server.resolve_remote_path_to_item_id("/mnt/a.mkv") is None

    def test_another_spelling_that_finds_the_file_wins(self):
        server = _StubServer(
            _TWO_SPELLINGS, resolve_returns={"/mnt/a.mkv": ItemLookupError("HTTP 500"), "/data/a.mkv": "7"}
        )

        assert server.find_item_id("/mnt/a.mkv") == "7"

    def test_no_answer_ends_the_lookup(self):
        server = _StubServer(_TWO_SPELLINGS, resolve_returns={"/data/a.mkv": ServerNoAnswerError("refused")})

        with pytest.raises(ServerNoAnswerError):
            server.find_item_id("/mnt/a.mkv")

        assert server.resolve_calls == ["/data/a.mkv"]

    def test_a_file_the_server_does_not_have_is_none(self):
        assert _StubServer(_TWO_SPELLINGS).find_item_id("/mnt/a.mkv") is None
