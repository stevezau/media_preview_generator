"""Which servers ``_resolve_publishers`` (``processing/multi_server.py``) publishes to for a webhook item hint."""

import pytest

from media_preview_generator.processing.multi_server import _resolve_publishers
from media_preview_generator.servers import ServerRegistry


class TestResolvePublishersWithHints:
    def test_resolve_publishers_skips_disabled_server_even_with_hint(self, tmp_path):
        """An item-id hint for a disabled server must not make it a publisher, whatever the caller passes."""
        # One disabled jellyfin server. With a path that *would* be owned
        # if it were enabled, ``server_owns_path`` returns None on disabled
        # servers (see servers/ownership.py), so matched_ids = {} — the
        # hint is the only thing trying to revive it.
        registry = ServerRegistry.from_settings(
            [
                {
                    "id": "jelly-off",
                    "type": "jellyfin",
                    "name": "Jellyfin Off",
                    "enabled": False,
                    "url": "http://jelly:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                    "libraries": [
                        {
                            "id": "1",
                            "name": "Movies",
                            "remote_paths": ["/data/movies"],
                            "enabled": True,
                        }
                    ],
                    "exclude_paths": [],
                    "output": {"adapter": "jellyfin_trickplay", "width": 320, "frame_interval": 10},
                }
            ],
        )

        publishers = _resolve_publishers(
            "/data/movies/Foo.mkv",
            registry,
            item_id_by_server={"jelly-off": "jf-item-1"},
        )

        assert publishers == [], (
            f"Disabled server with item-id hint must not appear as a publisher; got {publishers!r}. "
            "A webhook for a paused server would spend CPU on it."
        )

    @pytest.mark.parametrize(
        ("plex_libraries", "expected"),
        [
            ([("/data/movies-4k", False)], ["jf-1"]),  # #422: Plex's library is off
            ([("/data/movies-4k", True)], ["plex-1", "jf-1"]),
            ([("/elsewhere", True)], ["plex-1", "jf-1"]),  # no library holds it: the hint is trusted
            ([("/data/movies-4k", False), ("/data", True)], ["plex-1", "jf-1"]),  # another library holds it with it on
        ],
        ids=["hinted-library-off", "hinted-library-on", "hinted-no-library", "hinted-overlap-one-on"],
    )
    def test_resolve_publishers_skips_hinted_server_whose_library_has_previews_off(self, plex_libraries, expected):
        """A Plex webhook names the file's item on Plex; Previews off for that Plex library still means no publish."""
        registry = ServerRegistry.from_settings(
            [
                {
                    "id": "plex-1",
                    "type": "plex",
                    "name": "Plex",
                    "enabled": True,
                    "url": "http://plex:32400",
                    "auth": {"method": "token", "token": "t"},
                    "libraries": [
                        {"id": str(n), "name": f"Lib {n}", "remote_paths": [path], "enabled": on}
                        for n, (path, on) in enumerate(plex_libraries, start=1)
                    ],
                    "output": {"adapter": "plex_bundle", "plex_config_folder": "/config/plex", "frame_interval": 5},
                },
                {
                    "id": "jf-1",
                    "type": "jellyfin",
                    "name": "Jellyfin",
                    "enabled": True,
                    "url": "http://jelly:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                    "libraries": [{"id": "1", "name": "4K", "remote_paths": ["/data/movies-4k"], "enabled": True}],
                    "output": {"adapter": "jellyfin_trickplay", "width": 320, "frame_interval": 5},
                },
            ],
        )

        publishers = _resolve_publishers(
            "/data/movies-4k/Casino Royale (2006)/Casino Royale (2006).mkv",
            registry,
            item_id_by_server={"plex-1": "123"},
        )

        assert sorted(server.id for server, _adapter, _hint in publishers) == sorted(expected)
