"""Tests for the server registry: settings.json → live MediaServer clients."""

from __future__ import annotations

import pytest

from media_preview_generator.config import derive_legacy_plex_view
from media_preview_generator.servers import (
    Library,
    PlexServer,
    ServerConfig,
    ServerRegistry,
    ServerType,
    UnsupportedServerTypeError,
    server_config_from_dict,
    server_config_to_dict,
)
from media_preview_generator.servers.registry import saved_server_configs


def _live(registry):
    """The live clients, in registration order."""
    return [server for cfg in registry.configs() if (server := registry.get(cfg.id)) is not None]


class TestServerConfigFromDict:
    @pytest.mark.parametrize("key", ["markers", "loudness", "voice"])
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ({"enabled": True, "library_ids": ["1"]}, {"enabled": True, "library_ids": ["1"]}),
            (None, {}),
            (True, {}),
            (1, {}),
            ("on", {}),
            ([["enabled", True]], {}),  # dict() would accept pairs; still not a markers block
        ],
        ids=["dict", "missing", "bool", "int", "str", "pairs"],
    )
    def test_hand_edited_feature_block_never_breaks_the_registry(self, key, value, expected):
        entry = {"id": "s1", "type": "plex", "name": "Plex", "enabled": True, "url": "http://x", key: value}
        assert getattr(server_config_from_dict(entry), key) == expected
        # The server must still load: a skipped one gets no previews, markers or webhooks.
        registry = ServerRegistry.from_settings([entry])
        assert [server.id for server in _live(registry)] == ["s1"]
        assert getattr(registry.get_config("s1"), key) == expected

    @pytest.mark.parametrize(
        ("key", "value", "expected"),
        [
            ("path_mappings", 5, []),
            ("path_mappings", "/data", []),
            ("exclude_paths", True, []),
            ("libraries", 1, []),
            ("output", "bif", {}),
        ],
        ids=["mappings-number", "mappings-text", "excludes-bool", "libraries-number", "output-text"],
    )
    def test_a_field_of_the_wrong_type_reads_as_empty(self, key, value, expected):
        entry = {"id": "s1", "type": "plex", "name": "Plex", "url": "http://x", key: value}

        assert getattr(server_config_from_dict(entry), key) == expected

    def test_minimal_entry(self):
        cfg = server_config_from_dict({"id": "s1", "type": "plex", "name": "Plex", "enabled": True, "url": "http://x"})
        assert cfg.id == "s1"
        assert cfg.type is ServerType.PLEX
        assert cfg.libraries == []

    def test_libraries_normalised(self):
        cfg = server_config_from_dict(
            {
                "id": "s1",
                "type": "jellyfin",
                "name": "Jellyfin",
                "enabled": True,
                "url": "http://x",
                "libraries": [
                    {
                        "id": "abc",
                        "name": "Movies",
                        "remote_paths": ["/m"],
                        "enabled": True,
                    },
                    {
                        "id": "def",
                        "name": "TV",
                        "remote_paths": ["/tv"],
                        "enabled": False,
                    },
                ],
            }
        )
        assert len(cfg.libraries) == 2
        assert isinstance(cfg.libraries[0], Library)
        assert cfg.libraries[1].enabled is False

    def test_unknown_type_raises(self):
        with pytest.raises(UnsupportedServerTypeError):
            server_config_from_dict({"id": "s1", "type": "kodi", "name": "K", "url": ""})

    def test_malformed_library_skipped_not_raised(self):
        cfg = server_config_from_dict(
            {
                "id": "s1",
                "type": "plex",
                "name": "Plex",
                "url": "http://x",
                "libraries": [
                    "not-a-dict",
                    {"id": "1", "name": "Good", "remote_paths": ["/m"]},
                ],
            }
        )
        assert len(cfg.libraries) == 1
        assert cfg.libraries[0].name == "Good"


class TestServerConfigRoundTrip:
    def test_to_dict_inverse_of_from_dict(self):
        """Round-trip every persisted field both directions.

        Every field is compared, because a dropped ``auth``, ``path_mappings``, ``exclude_paths``, ``output`` or
        ``server_identity`` would silently lose stored credentials and mappings. Both ``from_dict(to_dict(cfg))``
        and ``to_dict(from_dict(input))`` must match, apart from what the loader may normalise (the ServerType
        enum, list or tuple on libraries).
        """
        original_data = {
            "id": "s1",
            "type": "plex",
            "name": "Home",
            "enabled": True,
            "url": "http://x",
            "auth": {"token": "t", "method": "token"},
            "verify_ssl": False,
            "timeout": 90,
            "libraries": [
                {
                    "id": "1",
                    "name": "Movies",
                    "remote_paths": ["/m"],
                    "enabled": True,
                    "kind": "movie",
                },
                {
                    "id": "2",
                    "name": "TV",
                    "remote_paths": ["/tv", "/tv2"],
                    "enabled": False,
                    "kind": "show",
                },
            ],
            "path_mappings": [
                {"plex_prefix": "/p", "local_prefix": "/l"},
                {"remote_prefix": "/media", "local_prefix": "/data"},
            ],
            "exclude_paths": [
                {"value": "/data/junk", "type": "path"},
                {"value": r".*\.sample\..*", "type": "regex"},
            ],
            "output": {"adapter": "plex_bundle", "frame_interval": 5},
            "server_identity": "machine-uuid-xyz",
            "markers": {"enabled": True, "library_ids": ["1"]},
            "loudness": {"enabled": False, "library_ids": None},
            "voice": {"enabled": False, "library_ids": None},
        }

        # Forward direction: dict -> ServerConfig -> dict must equal input.
        cfg = server_config_from_dict(original_data)
        round_tripped = server_config_to_dict(cfg)
        assert round_tripped == original_data, (
            f"to_dict(from_dict(input)) should equal input.\n"
            f"missing or differing keys: "
            f"{set(original_data) ^ set(round_tripped)}\n"
            f"got: {round_tripped!r}"
        )

        # Reverse direction: dict -> cfg -> dict -> cfg' should also be stable.
        cfg_again = server_config_from_dict(round_tripped)
        assert server_config_to_dict(cfg_again) == server_config_to_dict(cfg)

        # Belt-and-braces: spot-check every load-bearing field on the
        # ServerConfig instance survived hydration with the right type.
        assert cfg.id == "s1"
        assert cfg.type is ServerType.PLEX
        assert cfg.name == "Home"
        assert cfg.enabled is True
        assert cfg.url == "http://x"
        assert cfg.auth == {"token": "t", "method": "token"}
        assert cfg.verify_ssl is False
        assert cfg.timeout == 90
        assert cfg.path_mappings == original_data["path_mappings"]
        assert cfg.exclude_paths == original_data["exclude_paths"]
        assert cfg.output == {"adapter": "plex_bundle", "frame_interval": 5}
        assert cfg.server_identity == "machine-uuid-xyz"
        assert len(cfg.libraries) == 2
        assert cfg.libraries[0].id == "1"
        assert cfg.libraries[0].kind == "movie"
        assert cfg.libraries[1].enabled is False
        assert cfg.libraries[1].remote_paths == ("/tv", "/tv2")


class TestServerRegistryFromSettings:
    @pytest.mark.parametrize("setting", [None, 5, "servers", {"id": "a"}], ids=["none", "number", "text", "object"])
    def test_a_setting_that_is_not_a_list_reads_as_no_servers(self, setting):
        assert ServerRegistry.from_settings(setting).configs() == []
        assert saved_server_configs(setting) == []

    def test_bad_timeout_and_auth_in_one_entry_do_not_abort_the_registry(self):
        registry = ServerRegistry.from_settings(
            [
                {"id": "a", "type": "emby", "name": "A", "url": "http://a", "timeout": "soon", "auth": "oops"},
                {"id": "b", "type": "jellyfin", "name": "B", "url": "http://b", "auth": {"api_key": "k"}},
            ]
        )
        assert {s.id for s in _live(registry)} == {"a", "b"}
        assert registry.get_config("a").timeout == 30
        assert registry.get_config("a").auth == {}

    @pytest.mark.parametrize("stored", [-5, "-1", 0.5])
    def test_a_timeout_below_one_second_reads_as_the_default(self, stored):
        registry = ServerRegistry.from_settings(
            [{"id": "a", "type": "emby", "name": "A", "url": "http://a", "timeout": stored}]
        )

        assert registry.get_config("a").timeout == 30

    def test_unknown_server_type_skipped_with_warning(self, loguru_caplog):
        """An unknown vendor type is dropped with a warning, so the user can see why the entry isn't processed."""
        registry = ServerRegistry.from_settings(
            [
                {
                    "id": "plex-default",
                    "type": "plex",
                    "name": "Plex",
                    "enabled": True,
                    "url": "http://plex:32400",
                    "auth": {},
                },
                {
                    "id": "kodi-1",
                    "type": "kodi",  # not a supported vendor
                    "name": "Kodi",
                    "url": "http://kodi",
                },
            ],
        )
        assert [s.id for s in _live(registry)] == ["plex-default"]
        assert {c.id for c in registry.configs()} == {"plex-default"}
        warnings = [r.getMessage() for r in loguru_caplog.records if r.levelname == "WARNING"]
        assert any("kodi" in message.lower() for message in warnings), warnings

    def test_empty_input_yields_empty_registry(self):
        registry = ServerRegistry.from_settings([])
        assert _live(registry) == []
        assert registry.find_owning_servers("/anything") == []

    def test_plex_entry_becomes_a_plex_server_with_its_own_settings(self):
        registry = ServerRegistry.from_settings(
            [
                {
                    "id": "plex-default",
                    "type": "plex",
                    "name": "Home Plex",
                    "enabled": True,
                    "url": "http://plex:32400",
                    "auth": {"method": "token", "token": "t-xyz"},
                    "verify_ssl": True,
                    "timeout": 15,
                    "output": {"plex_config_folder": "/plex"},
                    "libraries": [
                        {"id": "1", "name": "Movies", "remote_paths": ["/m"], "enabled": True},
                        {"id": "2", "name": "TV", "remote_paths": ["/tv"], "enabled": False},
                    ],
                }
            ],
        )
        servers = _live(registry)
        assert len(servers) == 1
        plex = servers[0]
        assert isinstance(plex, PlexServer)
        assert plex.id == "plex-default"
        assert plex.name == "Home Plex"
        # The client holds this server's own saved config.
        assert plex.server_config is registry.get_config("plex-default")
        saved = plex.server_config
        assert (saved.url, saved.auth["token"], saved.verify_ssl, saved.timeout) == (
            "http://plex:32400",
            "t-xyz",
            True,
            15,
        )
        assert saved.output["plex_config_folder"] == "/plex"
        assert [lib.id for lib in saved.libraries if lib.enabled] == ["1"]

    @pytest.mark.parametrize(
        ("server_type", "url", "client_name"),
        [("emby", "http://emby:8096", "EmbyServer"), ("jellyfin", "http://jellyfin:8096", "JellyfinServer")],
    )
    def test_builds_the_client_of_the_servers_type_with_its_url(self, server_type, url, client_name):
        from media_preview_generator.servers import EmbyServer, JellyfinServer

        registry = ServerRegistry.from_settings(
            [
                {
                    "id": "s-1",
                    "type": server_type,
                    "name": "Test",
                    "enabled": True,
                    "url": url,
                    "auth": {"method": "api_key", "api_key": "k"},
                }
            ],
        )
        (server,) = _live(registry)
        assert type(server) is {"EmbyServer": EmbyServer, "JellyfinServer": JellyfinServer}[client_name]
        assert server.type is ServerType(server_type)
        assert server.id == "s-1"
        assert registry.get_config("s-1").url == url


class TestServerRegistryAccessors:
    _PLEX = {
        "id": "plex-default",
        "type": "plex",
        "name": "Plex",
        "enabled": True,
        "url": "http://plex:32400",
        "auth": {},
    }

    def test_get_returns_live_client(self):
        registry = ServerRegistry.from_settings([self._PLEX])
        plex = registry.get("plex-default")
        assert isinstance(plex, PlexServer)

    def test_get_unknown_returns_none(self):
        registry = ServerRegistry.from_settings([self._PLEX])
        assert registry.get("nope") is None

    def test_get_config_includes_disabled_servers(self):
        registry = ServerRegistry.from_settings(
            [
                {
                    "id": "plex-default",
                    "type": "plex",
                    "name": "Plex",
                    "enabled": False,
                    "url": "http://plex:32400",
                    "auth": {},
                }
            ],
        )
        cfg = registry.get_config("plex-default")
        assert isinstance(cfg, ServerConfig)
        assert cfg.enabled is False


class TestSavedServerConfigs:
    _BASE = {"id": "s", "type": "emby", "name": "Emby", "url": "http://emby:8096"}

    @pytest.mark.parametrize("field", ["output", "path_mappings", "exclude_paths", "libraries", "auth"])
    @pytest.mark.parametrize("value", ["text", 7])
    def test_a_hand_edited_value_of_the_wrong_shape_reads_as_empty(self, field, value):
        (config,) = saved_server_configs([{**self._BASE, field: value}])

        assert not getattr(config, field)

    def test_an_entry_that_cant_be_read_costs_only_itself(self):
        configs = saved_server_configs([{**self._BASE, "type": "kodi"}, "not-a-server", self._BASE])

        assert [c.id for c in configs] == ["s"]

    @pytest.mark.parametrize("entries", [None, "text", 7])
    def test_a_setting_that_is_no_list_holds_no_servers(self, entries):
        assert saved_server_configs(entries) == []


class TestFindOwningServers:
    def test_dispatches_to_underlying_resolver(self):
        registry = ServerRegistry.from_settings(
            [
                {
                    "id": "plex-default",
                    "type": "plex",
                    "name": "Plex",
                    "enabled": True,
                    "url": "http://plex:32400",
                    "auth": {},
                    "libraries": [
                        {
                            "id": "1",
                            "name": "Movies",
                            "remote_paths": ["/data/movies"],
                            "enabled": True,
                        }
                    ],
                }
            ],
        )
        matches = registry.find_owning_servers("/data/movies/Foo.mkv")
        assert [m.server_id for m in matches] == ["plex-default"]

        no_match = registry.find_owning_servers("/elsewhere/Foo.mkv")
        assert no_match == []


@pytest.mark.parametrize(("stored", "expected"), [("false", False), ("true", True), (False, False), ("ture", True)])
def test_a_certificate_check_saved_as_text_is_read_as_written(stored, expected):
    """``bool("false")`` is True: a hand-edited file or an old scripted save must not switch the check back on."""
    entry = {"id": "p1", "type": "plex", "url": "https://plex:32400", "auth": {"token": "t"}, "verify_ssl": stored}

    (server,) = ServerRegistry.from_settings([entry]).configs()

    assert server.verify_ssl is expected
    assert derive_legacy_plex_view([entry])["plex_verify_ssl"] is expected
