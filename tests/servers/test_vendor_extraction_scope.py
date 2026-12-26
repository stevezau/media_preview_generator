"""``set_vendor_extraction`` on Emby and Jellyfin writes only the libraries it was asked about."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.servers import EmbyServer, JellyfinServer, ServerConfig, ServerType


@pytest.mark.parametrize(
    ("server_cls", "server_type"),
    [(EmbyServer, ServerType.EMBY), (JellyfinServer, ServerType.JELLYFIN)],
    ids=["emby", "jellyfin"],
)
def test_library_ids_limit_which_libraries_are_written(server_cls, server_type):
    server = server_cls(
        ServerConfig(
            id="media-1",
            type=server_type,
            name="Media",
            enabled=True,
            url="http://media:8096",
            auth={"token": "t"},
            libraries=[],
        )
    )
    folders = [
        {"ItemId": key, "Name": name, "CollectionType": kind, "LibraryOptions": {}}
        for key, name, kind in (("m", "Movies", "movies"), ("t", "TV", "tvshows"))
    ]
    listing = MagicMock()
    listing.json.return_value = folders

    with patch.object(server_cls, "_request", side_effect=[listing, MagicMock()]) as request:
        results = server.set_vendor_extraction(scan_extraction=False, library_ids=["t"])

    assert results == {"t": "ok"}
    # The listing, then the one write.
    assert request.call_count == 2
    assert request.call_args.kwargs["json_body"]["Id"] == "t"
