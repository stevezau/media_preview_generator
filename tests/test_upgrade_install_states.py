"""Whether an install is still in setup must survive the upgrade that drops the old flat keys.

Each state is a settings.json as an older build left it. The app is started on it, and started again, and where the
Dashboard's address leads says whether setup is finished.
"""

import json

import pytest

from media_preview_generator.upgrade import CURRENT_SCHEMA_VERSION
from media_preview_generator.web.app import create_app
from media_preview_generator.web.settings_manager import get_settings_manager, reset_settings_manager
from tests.helpers.sign_in import sign_in

_FLAT_KEYS = (
    "plex_url",
    "plex_token",
    "plex_verify_ssl",
    "plex_timeout",
    "plex_config_folder",
    "selected_libraries",
    "path_mappings",
    "exclude_paths",
    "plex_webhook_enabled",
    "plex_webhook_public_url",
)

_FLAT_PLEX = {
    "plex_url": "http://plex:32400",
    "plex_token": "flat-token",
    "plex_verify_ssl": False,
    "plex_timeout": 90,
    "plex_config_folder": "/plex/config",
    "selected_libraries": ["1"],
    "path_mappings": [{"plex_prefix": "/media", "local_prefix": "/mnt/media", "webhook_prefixes": []}],
    "exclude_paths": [{"value": "/mnt/media/skip", "type": "path"}],
}


def _plex_entry(**over) -> dict:
    return {
        "id": "plex-1",
        "type": "plex",
        "name": "Plex",
        "enabled": True,
        "url": "http://plex:32400",
        "auth": {"method": "token", "token": "entry-token"},
        "verify_ssl": True,
        "timeout": 30,
        "libraries": [],
        "path_mappings": [],
        "exclude_paths": [],
        "output": {"adapter": "plex_bundle", "plex_config_folder": "/plex/config"},
        **over,
    }


def _emby_entry() -> dict:
    return {
        "id": "emby-1",
        "type": "emby",
        "name": "Emby",
        "enabled": True,
        "url": "http://emby:8096",
        "auth": {"method": "api_key", "api_key": "key"},
        "libraries": [],
        "output": {"adapter": "emby_sidecar"},
    }


class _Install:
    """A config folder on disk, started the way a container restart does."""

    def __init__(self, config_dir):
        self.config_dir = config_dir

    def start(self) -> str:
        """Start the app and return the page a signed-in browser gets at ``/``: the "wizard" or the "dashboard"."""
        reset_settings_manager()
        app = create_app(config_dir=str(self.config_dir))
        app.config["TESTING"] = True
        client = app.test_client()
        assert client.get("/api/settings").status_code == 401
        sign_in(client)
        response = client.get("/")
        if response.status_code == 200:
            return "dashboard"
        assert (response.status_code, response.headers["Location"]) == (302, "/setup")
        return "wizard"

    def saved(self) -> dict:
        return json.loads((self.config_dir / "settings.json").read_text())


@pytest.fixture
def make_install(tmp_path, monkeypatch):
    monkeypatch.setenv("WEB_AUTH_TOKEN", "install-state-token")
    for name in ("PLEX_URL", "PLEX_TOKEN", "PLEX_CONFIG_FOLDER", "PLEX_VERIFY_SSL", "PLEX_TIMEOUT"):
        monkeypatch.delenv(name, raising=False)

    def make(settings: dict | None, *, setup_step: int | None = None) -> _Install:
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        if settings is not None:
            (config_dir / "settings.json").write_text(json.dumps(settings))
        if setup_step is not None:
            (config_dir / "setup_state.json").write_text(json.dumps({"step": setup_step, "data": {}}))
        monkeypatch.setenv("CONFIG_DIR", str(config_dir))
        return _Install(config_dir)

    return make


def _assert_no_flat_keys(saved: dict) -> None:
    assert [key for key in _FLAT_KEYS if key in saved] == []
    assert saved["_schema_version"] == CURRENT_SCHEMA_VERSION


class TestUpgradeStates:
    def test_a_fresh_install_is_in_setup(self, make_install):
        install = make_install(None)

        assert install.start() == "wizard"
        assert install.start() == "wizard"

        saved = install.saved()
        assert saved["media_servers"] == []
        assert not saved.get("setup_complete")
        _assert_no_flat_keys(saved)

    @pytest.mark.parametrize("setup_step", [None, 2], ids=["no-wizard", "wizard-left-open"])
    def test_a_3x_install_with_only_flat_keys_stays_finished_and_keeps_its_server(self, make_install, setup_step):
        install = make_install({"_env_migrated": True, **_FLAT_PLEX}, setup_step=setup_step)

        assert install.start() == "dashboard"
        assert install.start() == "dashboard"

        saved = install.saved()
        assert saved["setup_complete"] is True
        [server] = saved["media_servers"]
        assert server["url"] == "http://plex:32400"
        assert server["auth"]["token"] == "flat-token"
        assert server["verify_ssl"] is False
        assert server["timeout"] == 90
        assert server["output"]["plex_config_folder"] == "/plex/config"
        assert [lib["id"] for lib in server["libraries"]] == ["1"]
        assert server["path_mappings"] == _FLAT_PLEX["path_mappings"]
        assert server["exclude_paths"] == _FLAT_PLEX["exclude_paths"]
        assert get_settings_manager().plex_token == "flat-token"
        _assert_no_flat_keys(saved)

    @pytest.mark.parametrize("flag", [{}, {"setup_complete": True}], ids=["no-flag", "flag"])
    def test_an_upgraded_install_with_servers_stays_finished(self, make_install, flag):
        entry = _plex_entry(auth={})
        install = make_install(
            {"_env_migrated": True, "_schema_version": 27, "media_servers": [entry], **_FLAT_PLEX, **flag}
        )

        assert install.start() == "dashboard"
        assert install.start() == "dashboard"

        saved = install.saved()
        assert saved["setup_complete"] is True
        [server] = saved["media_servers"]
        assert server["auth"]["token"] == "flat-token", "the entry had none, so it gets the signed-in one"
        assert server["url"] == entry["url"]
        _assert_no_flat_keys(saved)

    @pytest.mark.parametrize("flat", [{}, _FLAT_PLEX], ids=["no-flat-keys", "old-plex-keys"])
    def test_an_emby_only_install_stays_finished_and_gets_no_plex_server(self, make_install, flat):
        install = make_install({"_env_migrated": True, "_schema_version": 27, "media_servers": [_emby_entry()], **flat})

        assert install.start() == "dashboard"
        assert install.start() == "dashboard"

        saved = install.saved()
        assert [server["type"] for server in saved["media_servers"]] == ["emby"]
        assert saved["setup_complete"] is True
        _assert_no_flat_keys(saved)

    @pytest.mark.parametrize(
        ("flag", "setup_step"),
        [({}, None), ({"setup_complete": True}, None), ({}, 2)],
        ids=["no-flag", "flag", "wizard-left-open"],
    )
    def test_an_install_whose_servers_were_all_deleted_stays_finished(self, make_install, flag, setup_step):
        install = make_install(
            {"_env_migrated": True, "_schema_version": 27, "media_servers": [], **_FLAT_PLEX, **flag},
            setup_step=setup_step,
        )

        assert install.start() == "dashboard"
        assert install.start() == "dashboard"

        saved = install.saved()
        assert saved["media_servers"] == []
        assert saved["setup_complete"] is True
        assert get_settings_manager().plex_token is None
        _assert_no_flat_keys(saved)
