"""An unfiltered full scan walks every enabled library of a server, on each server type."""

from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.processing.registry import get_processor_for
from media_preview_generator.servers.base import Library, MediaItem, ServerConfig, ServerType


@pytest.mark.parametrize(
    ("server_type", "client_class_path"),
    [
        (ServerType.PLEX, "media_preview_generator.processing.plex.PlexServer"),
        (ServerType.EMBY, "media_preview_generator.processing.emby.EmbyServer"),
        (ServerType.JELLYFIN, "media_preview_generator.processing.jellyfin.JellyfinServer"),
    ],
)
def test_items_of_every_enabled_library_are_listed_in_library_order(server_type, client_class_path):
    listings = {
        "lib-1": [MediaItem(id="m-1", library_id="lib-1", title="Movie", remote_path="/movies/m1.mkv")],
        "lib-2": [MediaItem(id="e-1", library_id="lib-2", title="Episode", remote_path="/tv/e1.mkv")],
    }
    config = ServerConfig(id="srv", type=server_type, name="Server", enabled=True, url="http://test", auth={})

    with patch(client_class_path) as client_class:
        client = client_class.return_value = MagicMock()
        client.list_libraries.return_value = [
            Library(id="lib-1", name="Movies", remote_paths=("/movies",), enabled=True),
            Library(id="lib-2", name="TV", remote_paths=("/tv",), enabled=True),
        ]
        client.list_items.side_effect = lambda library_id, **_kwargs: iter(listings[library_id])
        items = list(get_processor_for(server_type).list_canonical_paths(config))

    assert [(item.canonical_path, item.library_id) for item in items] == [
        ("/movies/m1.mkv", "lib-1"),
        ("/tv/e1.mkv", "lib-2"),
    ]
