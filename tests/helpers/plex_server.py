"""Save the one Plex server a test signs in to, as settings.json holds it."""

from typing import Any

from media_preview_generator.web.settings_manager import get_settings_manager


def save_plex_server(
    url: str = "http://plex:32400",
    token: str = "test-token",
    *,
    verify_ssl: bool = True,
    config_folder: str = "",
    settings: Any = None,
) -> None:
    """Make this the only saved media server.

    Args:
        url: The server's address.
        token: Its Plex token.
        verify_ssl: Whether its certificate is checked.
        config_folder: Its Plex config folder.
        settings: The settings manager to save into (default: the app's).
    """
    (settings or get_settings_manager()).set(
        "media_servers",
        [
            {
                "id": "plex-1",
                "type": "plex",
                "name": "Plex",
                "enabled": True,
                "url": url,
                "auth": {"method": "token", "token": token} if token else {},
                "verify_ssl": verify_ssl,
                "output": {"adapter": "plex_bundle", "plex_config_folder": config_folder},
            }
        ],
    )
