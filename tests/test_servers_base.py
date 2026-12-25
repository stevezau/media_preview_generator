"""Tests for the MediaServer / OutputAdapter abstractions.

These tests pin the dataclass shapes and ABC contract so that future
refactors which break the interface fail loudly. The Plex, Emby and
Jellyfin clients have test modules of their own.
"""

from collections.abc import Iterator
from typing import Any

from media_preview_generator.servers import (
    ConnectionResult,
    Library,
    MediaItem,
    MediaServer,
    MediaSuggestion,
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

    def search_items(self, query: str, limit: int = 50) -> list[MediaItem]:
        return []

    def search_suggestions(self, query: str, limit: int = 20) -> list[MediaSuggestion]:
        return []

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
