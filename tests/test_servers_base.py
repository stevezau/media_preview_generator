"""Tests for the MediaServer / OutputAdapter abstractions.

These tests pin the dataclass shapes and ABC contract so that future
refactors which break the interface fail loudly. Concrete vendor
implementations are added in later phases and tested separately.
"""

from collections.abc import Iterator
from typing import Any

from media_preview_generator.servers import (
    ConnectionResult,
    Library,
    MediaItem,
    MediaServer,
    ServerType,
    WebhookEvent,
)


class TestLibrary:
    def test_minimal_library_defaults_to_enabled(self):
        lib = Library(id="1", name="Movies", remote_paths=("/media/movies",))
        assert lib.enabled is True
        assert lib.kind is None


class _FakeServer(MediaServer):
    """Minimal MediaServer implementation used to verify the ABC contract."""

    def __init__(self) -> None:
        super().__init__(server_id="fake-id", name="Fake")

    @property
    def type(self) -> ServerType:
        return ServerType.PLEX

    def test_connection(self) -> ConnectionResult:
        return ConnectionResult(ok=True, server_id="fake-id")

    def list_libraries(self) -> list[Library]:
        return [Library(id="1", name="Movies", remote_paths=("/m",))]

    def list_items(self, library_id: str) -> Iterator[MediaItem]:
        yield MediaItem(id="42", library_id=library_id, title="Foo", remote_path="/m/foo.mkv")

    def resolve_item_to_remote_path(self, item_id: str) -> str | None:
        return "/m/foo.mkv" if item_id == "42" else None

    def trigger_refresh(
        self,
        *,
        item_id: str | None,
        remote_path: str | None,
        deleted_paths: list[str] | None = None,
    ) -> None:
        return None

    def parse_webhook(self, payload: dict[str, Any] | bytes, headers: dict[str, str]) -> WebhookEvent | None:
        return WebhookEvent(event_type="test")


class TestMediaServerABC:
    def test_get_external_ids_default_is_none(self):
        # Unsupported by default — vendors override; a server with no
        # override must never fabricate ids for the marker pipeline.
        assert _FakeServer().get_external_ids("42") is None


class TestSearchItemsDefault:
    """D4 — base class search_items default falls back to a brute-force walk.

    The override on each vendor (Plex via library.search(), Emby/Jellyfin
    via /Items?searchTerm=) is what's actually used in production; the
    default is only the safety net for any vendor adapter that hasn't
    been overridden yet.
    """

    def test_empty_query_returns_empty(self):
        s = _FakeServer()
        assert s.search_items("") == []
        assert s.search_items("   ") == []

    def test_walks_libraries_and_items_filtering_substring(self):
        class _MultiItem(_FakeServer):
            def list_libraries(self) -> list[Library]:
                return [Library(id="1", name="Movies", remote_paths=("/m",))]

            def list_items(self, library_id: str) -> Iterator[MediaItem]:
                titles = ["Inception", "The Matrix", "Interstellar"]
                for i, t in enumerate(titles):
                    yield MediaItem(id=str(i), library_id=library_id, title=t, remote_path=f"/m/{t}.mkv")

        s = _MultiItem()
        results = s.search_items("inter")
        assert len(results) == 1 and results[0].title == "Interstellar"

    def test_respects_limit(self):
        class _ManyItems(_FakeServer):
            def list_libraries(self) -> list[Library]:
                return [Library(id="1", name="Movies", remote_paths=("/m",))]

            def list_items(self, library_id: str) -> Iterator[MediaItem]:
                for i in range(20):
                    yield MediaItem(id=str(i), library_id=library_id, title=f"Movie {i}", remote_path=f"/m/{i}.mkv")

        s = _ManyItems()
        assert len(s.search_items("Movie", limit=5)) == 5

    def test_case_insensitive(self):
        class _Mixed(_FakeServer):
            def list_libraries(self) -> list[Library]:
                return [Library(id="1", name="Movies", remote_paths=("/m",))]

            def list_items(self, library_id: str) -> Iterator[MediaItem]:
                yield MediaItem(id="1", library_id=library_id, title="The MATRIX", remote_path="/m/m.mkv")

        s = _Mixed()
        assert len(s.search_items("matrix")) == 1
