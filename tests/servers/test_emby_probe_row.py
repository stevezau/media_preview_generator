"""Emby's Setup Health row for its own preview generation, when the libraries can't be read."""

from __future__ import annotations

from unittest.mock import patch

import requests

from media_preview_generator.servers import EmbyServer, ServerConfig, ServerType


def test_a_failed_library_read_is_a_row_the_page_shows():
    """The page hides "info" rows, so a failed read has to be "recommended"."""
    server = EmbyServer(
        ServerConfig(
            id="e",
            type=ServerType.EMBY,
            name="E",
            enabled=True,
            url="http://emby:8096",
            auth={"method": "api_key", "api_key": "k"},
            libraries=[],
            output={},
        )
    )
    with patch.object(EmbyServer, "_request", side_effect=requests.ConnectionError("offline")):
        payload = server.previews_readiness()

    section = next(s for s in payload["sections"] if s["id"] == "vendor_extraction")
    [row] = section["checks"]
    assert (section["ok"], row["ok"]) == (False, False)
    assert (section["severity"], row["severity"]) == ("recommended", "recommended")
