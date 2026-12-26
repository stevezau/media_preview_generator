"""Setup gate accepts non-Plex installs.

A user who runs only Jellyfin (or only Emby) must not be trapped on the setup page: ``SettingsManager.is_configured()``
accepts any well-formed enabled entry in ``media_servers[]``. The single-vendor cases live in
``tests/web/test_settings_manager.py``; this file keeps the mixed and Emby password-flow shapes.
"""

from __future__ import annotations

import pytest

from media_preview_generator.web.settings_manager import SettingsManager

pytestmark = pytest.mark.journey


def _jellyfin_entry() -> dict:
    return {
        "id": "jf-int-1",
        "type": "jellyfin",
        "name": "Test Jellyfin",
        "enabled": True,
        "url": "http://jellyfin.invalid:8096",
        "auth": {"method": "api_key", "api_key": "jf-test-key"},
        "server_identity": "jf-test-server",
        "libraries": [{"id": "movies", "name": "Movies", "remote_paths": ["/jf-media/Movies"], "enabled": True}],
    }


def _emby_entry() -> dict:
    return {
        "id": "emby-int-1",
        "type": "emby",
        "name": "Test Emby",
        "enabled": True,
        "url": "http://emby.invalid:8096",
        "auth": {"method": "password", "access_token": "emby-test-token", "user_id": "emby-test-user"},
        "server_identity": "emby-test-server",
        "libraries": [{"id": "movies", "name": "Movies", "remote_paths": ["/em-media/Movies"], "enabled": True}],
    }


class TestSetupGateNonPlex:
    def test_jellyfin_plus_emby_install_passes_setup_gate(self, tmp_path):
        """No Plex but multiple non-Plex servers: still configured and setup complete."""
        sm = SettingsManager(config_dir=str(tmp_path))
        sm.set("media_servers", [_jellyfin_entry(), _emby_entry()])

        assert sm.is_configured()
        assert sm.is_setup_complete()

    def test_emby_password_flow_access_token_passes_gate(self, tmp_path):
        """Emby's password-method auth uses ``access_token`` (not ``api_key``); the gate must accept either.

        Before this was covered, ``is_configured()`` only checked ``api_key``, so password-flow Emby installs were
        stuck on the setup page.
        """
        sm = SettingsManager(config_dir=str(tmp_path))
        sm.set("media_servers", [_emby_entry()])

        assert sm.is_configured()
        assert sm.is_setup_complete()
