"""The server Edit tab's status payload, and the local path behind a server's item."""

# ruff: noqa: F811 - imported fixtures

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from media_preview_generator.markers import inspect
from media_preview_generator.markers.publishers.base import Capability, CapabilityReport
from media_preview_generator.markers.publishers.jellyfin import MARKERS_FEATURE
from media_preview_generator.markers.publishers.plex_db import SAME_HOST_PATH_ADVICE
from media_preview_generator.servers.base import Library, ServerType
from tests.markers.fakes import server_config
from tests.markers.inspect_helpers import (
    CONFIRMED,
    _plex_markers,
    _PublisherFactory,
    factory,  # noqa: F401 - fixtures
)


def test_plex_disabled_but_configured_is_checked_as_if_enabled(factory):
    factory.reports[ServerType.PLEX] = CapabilityReport(
        Capability.READY,
        "Written into this Plex server's database",
        {"db_path": "/plex/db", "plex_pass": True, "plex_version": "1.43.0", "detection": {"intro": "1"}},
    )
    libraries = [
        Library("1", "TV Shows", ("/media/tv",), kind="show"),
        Library("2", "Sports", ("/media/sports",), kind="show"),
        Library("3", "Movies", ("/media/movies",), enabled=False, kind="movie"),
    ]
    cfg = server_config(
        "plex",
        ServerType.PLEX,
        markers=_plex_markers(enabled=False, confirmed=None, redetect="keep_plex"),
        libraries=libraries,
    )
    server = MagicMock(name="plex-client")

    payload = inspect.server_status_payload(server, cfg)

    [call] = factory.calls
    assert call["server"] is server and call["config"] is cfg
    preview = call["settings"]
    assert preview.enabled is True
    assert preview.db_write_confirmed_at == "preview"
    assert preview.library_ids is None
    assert preview.on_plex_redetect == "keep_plex"
    assert payload == {
        "server_id": "plex",
        "server_type": "plex",
        "enabled": False,
        "settings": {
            "enabled": False,
            "library_ids": None,
            "plex": {
                "db_write_confirmed_at": None,
                "on_plex_redetect": "keep_plex",
                "agent": {"enabled": False, "node_id": None, "node_name": "", "url": "", "has_token": False},
            },
        },
        "capability": {
            "state": "ready",
            "message": "Written into this Plex server's database",
            "details": {
                "db_path": "/plex/db",
                "plex_pass": True,
                "plex_version": "1.43.0",
                "detection": {"intro": "1"},
            },
            "warning": "",
        },
        "can_show": ["intro", "credits"],
        "libraries": [
            {"id": "1", "name": "TV Shows", "kind": "show", "default_selected": True},
            {"id": "2", "name": "Sports", "kind": "show", "default_selected": False},
            {"id": "3", "name": "Movies", "kind": "movie", "default_selected": True},
        ],
    }
    server.get_server_status.assert_not_called()  # the report already carries the version


def test_a_photo_library_is_not_selected_by_default(factory):
    libraries = [Library(id="5", name="Phone", remote_paths=(), enabled=True, kind="photo")]
    cfg = server_config("plex", ServerType.PLEX, markers=_plex_markers(enabled=False), libraries=libraries)

    payload = inspect.server_status_payload(MagicMock(), cfg)

    assert payload["libraries"] == [{"id": "5", "name": "Phone", "kind": "photo", "default_selected": False}]


def test_plex_enabled_keeps_its_stored_confirmation_and_library_choice(factory):
    cfg = server_config("plex", ServerType.PLEX, markers=_plex_markers(enabled=True, library_ids=["1", "2"]))
    payload = inspect.server_status_payload(MagicMock(), cfg)
    preview = factory.calls[0]["settings"]
    assert (preview.enabled, preview.db_write_confirmed_at, preview.library_ids) == (True, CONFIRMED, ("1", "2"))
    assert payload["enabled"] is True
    assert payload["settings"] == {
        "enabled": True,
        "library_ids": ["1", "2"],
        "plex": {
            "db_write_confirmed_at": CONFIRMED,
            "on_plex_redetect": "restore",
            "agent": {"enabled": False, "node_id": None, "node_name": "", "url": "", "has_token": False},
        },
    }


def test_invalid_stored_block_shows_the_disabled_defaults_the_app_uses(factory):
    # enabled without the DB-write confirmation fails validation; the app treats the server as off.
    cfg = server_config("plex", ServerType.PLEX, markers={"enabled": True, "library_ids": None})
    payload = inspect.server_status_payload(MagicMock(), cfg)
    assert payload["enabled"] is False
    assert payload["settings"] == {
        "enabled": False,
        "library_ids": None,
        "plex": {
            "db_write_confirmed_at": None,
            "on_plex_redetect": "restore",
            "agent": {"enabled": False, "node_id": None, "node_name": "", "url": "", "has_token": False},
        },
    }
    assert factory.calls[0]["settings"].enabled is True


_LOCK_DOMAIN = {
    "db_path": "/plex/db",
    "fs_type": "ext4",
    "lock_holder": False,
    "plex_pass": True,
    "plex_version": "1.43.0",
}


@pytest.mark.parametrize(
    ("report", "added"),
    [
        (
            # Plex has another file open: a local disk at the wrong path.
            CapabilityReport(
                Capability.NEEDS_LOCAL_DB,
                f"Plex is running, but not with the database file this app sees at /plex/db. {SAME_HOST_PATH_ADVICE}",
                _LOCK_DOMAIN,
            ),
            {"network_filesystem": False},
        ),
        (
            CapabilityReport(
                Capability.NEEDS_LOCAL_DB,
                "Plex's database is on a network share (nfs4).",
                {"db_path": "/plex/db", "fs_type": "nfs4", "plex_pass": True, "plex_version": "1.43.0"},
            ),
            {"network_filesystem": True},
        ),
        (
            CapabilityReport(
                Capability.NEEDS_LOCAL_DB,
                "Plex's database is on a filesystem this app doesn't recognise as a local disk (fuse.foo).",
                {"db_path": "/plex/db", "fs_type": "fuse.foo", "plex_pass": True, "plex_version": "1.43.0"},
            ),
            {"network_filesystem": False},
        ),
        (
            CapabilityReport(
                Capability.NEEDS_PASS,
                "No Plex Pass",
                {"db_path": "/plex/db", "plex_pass": False, "plex_version": "1.43.0"},
            ),
            {},
        ),
    ],
    ids=["wrong-path", "network-share", "unrecognised-disk", "no-pass"],
)
def test_plex_capability_says_whether_the_database_is_on_a_network_share(factory, report, added):
    factory.reports[ServerType.PLEX] = report
    cfg = server_config("plex", ServerType.PLEX, markers=_plex_markers(enabled=False))
    capability = inspect.server_status_payload(MagicMock(), cfg)["capability"]
    assert capability["state"] == report.state.value
    assert capability["message"] == report.message
    assert capability["details"] == {**report.details, **added}


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ({"plex_pass": True, "version": "1.43.1"}, {"plex_pass": True, "plex_version": "1.43.1"}),
        (None, {"plex_pass": None, "plex_version": None}),
    ],
)
def test_plex_early_failure_still_shows_pass_and_version(status, expected):
    # Real publisher: no Plex config folder → MISCONFIGURED before it asks Plex anything.
    cfg = server_config("plex", ServerType.PLEX, markers=_plex_markers(enabled=False))
    server = MagicMock(name="plex-client")
    server.get_server_status.return_value = status
    capability = inspect.server_status_payload(server, cfg)["capability"]
    assert capability["state"] == "misconfigured"
    assert "Plex database not found" in capability["message"]
    assert capability["details"] == expected
    server.get_server_status.assert_called_once_with()


@pytest.mark.parametrize(
    ("stype", "state", "pass_known", "warning"),
    [
        (ServerType.PLEX, Capability.READY, False, inspect.PLEX_PASS_UNCHECKED_WARNING),
        (ServerType.PLEX, Capability.READY, True, ""),
        # Not ready: the message already says what's wrong, and nothing would be written either way.
        (ServerType.PLEX, Capability.NEEDS_LOCAL_DB, False, ""),
        (ServerType.JELLYFIN, Capability.READY, False, ""),
    ],
    ids=["plex-ready-pass-unknown", "plex-ready-pass-known", "plex-not-ready", "jellyfin"],
)
def test_ready_plex_whose_plex_pass_couldnt_be_checked_warns(factory, stype, state, pass_known, warning):
    details = {"db_path": "/plex/db", "plex_pass": True if pass_known else None, "plex_version": "1.43.0"}
    if stype is ServerType.JELLYFIN:
        details = {"plugin_version": "1.4.0"}
    factory.reports[stype] = CapabilityReport(state, "", details)
    cfg = server_config("srv", stype)
    capability = inspect.server_status_payload(MagicMock(), cfg)["capability"]
    assert (capability["state"], capability["warning"]) == (state.value, warning)
    added = {"network_filesystem": False} if state is Capability.NEEDS_LOCAL_DB else {}
    assert capability["details"] == {**details, **added}
    assert "Plex Pass" in inspect.PLEX_PASS_UNCHECKED_WARNING


def test_plex_status_error_while_filling_details_is_not_fatal(factory):
    factory.reports[ServerType.PLEX] = CapabilityReport(Capability.MISCONFIGURED, "Plex database not found at /x")
    server = MagicMock()
    server.get_server_status.side_effect = RuntimeError("boom")
    cfg = server_config("plex", ServerType.PLEX, markers=_plex_markers(enabled=True))
    capability = inspect.server_status_payload(server, cfg)["capability"]
    assert capability["details"] == {"plex_pass": None, "plex_version": None}


def _jellyfin_client(*, info, access="ok"):
    server = MagicMock(name="jellyfin-client")
    server.get_bridge_info.return_value = info
    server.get_bridge_markers_access.return_value = access
    return server


_INSTALLED = {"installed": True, "version": "1.4.0", "features": [MARKERS_FEATURE]}


@pytest.mark.parametrize(
    ("info", "access", "state", "message_part"),
    [
        (_INSTALLED, "ok", "ready", "Media Preview Bridge plugin"),
        (_INSTALLED, "forbidden", "misconfigured", "needs administrator rights"),
    ],
)
@pytest.mark.parametrize("stored_enabled", [False, True])
def test_jellyfin_capability_messages_pass_through(info, access, state, message_part, stored_enabled):
    cfg = server_config("jf", ServerType.JELLYFIN, markers={"enabled": stored_enabled, "library_ids": None})
    payload = inspect.server_status_payload(_jellyfin_client(info=info, access=access), cfg)
    assert payload["enabled"] is stored_enabled
    assert payload["capability"]["state"] == state
    assert message_part in payload["capability"]["message"]
    assert payload["can_show"] == ["intro", "credits", "recap", "preview"]
    assert payload["settings"] == {"enabled": stored_enabled, "library_ids": None}


def test_jellyfin_ready_details(factory):
    factory.reports[ServerType.JELLYFIN] = CapabilityReport(
        Capability.READY, "Media Preview Bridge plugin", {"plugin_version": "1.4.0"}
    )
    cfg = server_config("jf", ServerType.JELLYFIN, markers={"enabled": False, "library_ids": ["a"]})
    payload = inspect.server_status_payload(MagicMock(), cfg)
    assert factory.calls[0]["settings"].enabled is True
    assert factory.calls[0]["settings"].library_ids == ("a",)
    assert payload["capability"] == {
        "state": "ready",
        "message": "Media Preview Bridge plugin",
        "details": {"plugin_version": "1.4.0"},
        "warning": "",
    }
    assert payload["can_show"] == ["intro", "credits", "recap", "preview"]


def test_emby_without_the_plugin_needs_it_and_says_whether_the_catalog_has_it():
    cfg = server_config(
        "emby",
        ServerType.EMBY,
        markers={"enabled": False, "library_ids": None, "emby": {"on_emby_redetect": "keep_emby"}},
    )
    server = MagicMock(name="emby-client")
    server.get_bridge_info.return_value = {"installed": False, "version": None, "features": []}
    server.bridge_catalog_listed.return_value = False
    server.intro_skip_registered.return_value = None
    payload = inspect.server_status_payload(server, cfg)
    assert payload["capability"]["state"] == "needs_plugin"
    assert payload["capability"]["message"] == "Install the Media Preview Bridge for Emby plugin"
    assert payload["capability"]["details"] == {"catalog_listed": False}
    assert payload["can_show"] == ["intro", "credits"]
    assert payload["settings"] == {"enabled": False, "library_ids": None, "emby": {"on_emby_redetect": "keep_emby"}}


def _emby_ready_client():
    server = MagicMock(name="emby-client")
    server.get_bridge_info.return_value = {"installed": True, "version": "1.0.0.0", "features": [MARKERS_FEATURE]}
    server.get_bridge_markers_access.return_value = "ok"
    return server


@pytest.mark.parametrize(
    ("answer", "details"),
    [
        (
            True,
            {
                "plugin_version": "1.0.0.0",
                "can_show": ["intro", "credits"],
                "credits_end": False,
                "intro_skip_registered": True,
            },
        ),
        (
            False,
            {
                "plugin_version": "1.0.0.0",
                "can_show": ["intro", "credits"],
                "credits_end": False,
                "intro_skip_registered": False,
            },
        ),
        (None, {"plugin_version": "1.0.0.0", "can_show": ["intro", "credits"], "credits_end": False}),
        (RuntimeError("boom"), {"plugin_version": "1.0.0.0", "can_show": ["intro", "credits"], "credits_end": False}),
    ],
    ids=["premiere", "no-premiere", "unknown", "read-raised"],
)
def test_emby_status_says_whether_its_premiere_key_lets_viewers_skip_intros(answer, details):
    server = _emby_ready_client()
    if isinstance(answer, Exception):
        server.intro_skip_registered.side_effect = answer
    else:
        server.intro_skip_registered.return_value = answer
    capability = inspect.server_status_payload(server, server_config("emby", ServerType.EMBY))["capability"]
    assert (capability["state"], capability["details"]) == ("ready", details)
    server.intro_skip_registered.assert_called_once_with()


@pytest.mark.parametrize(
    ("stype", "info", "access", "state"),
    [
        (ServerType.EMBY, None, "ok", "unreachable"),
        (ServerType.EMBY, {"installed": True, "version": "1.0.0.0", "features": [MARKERS_FEATURE]}, "unauthorized", "misconfigured"),
        (ServerType.JELLYFIN, _INSTALLED, "ok", "ready"),
    ],
    ids=["emby-unreachable", "emby-credentials-rejected", "jellyfin"],
)  # fmt: skip
def test_premiere_is_not_asked_of_an_emby_that_cant_answer_or_another_vendor(stype, info, access, state):
    server = _emby_ready_client() if stype is ServerType.EMBY else _jellyfin_client(info=info)
    server.get_bridge_info.return_value = info
    server.get_bridge_markers_access.return_value = access
    capability = inspect.server_status_payload(server, server_config("s1", stype))["capability"]
    assert capability["state"] == state
    assert "intro_skip_registered" not in capability["details"]
    server.intro_skip_registered.assert_not_called()


def test_premiere_is_still_asked_of_an_emby_whose_account_lacks_administrator_rights():
    server = _emby_ready_client()
    server.get_bridge_markers_access.return_value = "forbidden"
    server.intro_skip_registered.return_value = False
    capability = inspect.server_status_payload(server, server_config("emby", ServerType.EMBY))["capability"]
    assert capability["state"] == "misconfigured" and "administrator rights" in capability["message"]
    assert capability["details"] == {"intro_skip_registered": False}
    server.intro_skip_registered.assert_called_once_with()


def test_server_turned_off_is_never_probed(factory):
    cfg = server_config("jf", ServerType.JELLYFIN, enabled=False)
    server = MagicMock()
    payload = inspect.server_status_payload(server, cfg)
    assert factory.calls == []
    assert server.method_calls == []
    assert payload["capability"] == {
        "state": "disabled",
        "message": "This server is turned off on the Servers page",
        "details": {},
        "warning": "",
    }


def test_missing_client_is_misconfigured(factory):
    cfg = server_config("jf", ServerType.JELLYFIN)
    payload = inspect.server_status_payload(None, cfg)
    assert factory.calls == []
    assert payload["capability"]["state"] == "misconfigured"


_UNKNOWN_CAPABILITY = {
    "state": "unknown",
    "message": "Couldn't check this server (RuntimeError)",
    "details": {},
    "warning": "",
}


def test_capability_check_that_raises_reads_as_unknown_and_is_not_cached(monkeypatch):
    fake = _PublisherFactory(raises=RuntimeError("secret detail"))
    monkeypatch.setattr(inspect, "publisher_for", fake)
    cfg = server_config("jf", ServerType.JELLYFIN)
    assert inspect.server_status_payload(MagicMock(), cfg)["capability"] == _UNKNOWN_CAPABILITY
    assert inspect.server_status_payload(MagicMock(), cfg)["capability"] == _UNKNOWN_CAPABILITY
    assert len(fake.calls) == 2


@pytest.mark.parametrize("stype", [ServerType.PLEX, ServerType.JELLYFIN, ServerType.EMBY])
def test_publisher_for_raising_still_gives_a_status_payload(monkeypatch, stype):
    calls = []

    def boom(server, config, **kwargs):
        calls.append(config.id)
        raise RuntimeError(f"token=abc path={config.url}")

    monkeypatch.setattr(inspect, "publisher_for", boom)
    cfg = server_config("s1", stype, libraries=[Library("1", "Sports", ("/media",))])
    payload = inspect.server_status_payload(MagicMock(), cfg)
    assert payload["capability"] == _UNKNOWN_CAPABILITY
    assert payload["server_id"] == "s1" and payload["server_type"] == stype.value
    assert payload["libraries"] == [{"id": "1", "name": "Sports", "kind": None, "default_selected": False}]
    inspect.server_status_payload(MagicMock(), cfg)
    assert calls == ["s1", "s1"]


def test_resolve_local_path_maps_through_path_mappings(media_root):
    cfg = server_config("plex", ServerType.PLEX)
    cfg.path_mappings.append({"remote_prefix": "/data/tv", "local_prefix": str(media_root / "tv")})
    server = MagicMock()
    server.resolve_item_to_remote_paths.return_value = [("42", "/data/tv/Show/S01E01.mkv")]
    assert inspect.resolve_local_path(server, cfg, "42") == str(media_root / "tv" / "Show" / "S01E01.mkv")
    server.resolve_item_to_remote_paths.assert_called_once_with("42")


def test_resolve_local_path_picks_the_candidate_that_exists(media_root):
    cfg = server_config("plex", ServerType.PLEX)
    cfg.path_mappings.extend(
        [
            {"remote_prefix": "/data/tv", "local_prefix": str(media_root / "missing-disk")},
            {"remote_prefix": "/data/tv", "local_prefix": str(media_root / "tv")},
        ]
    )
    server = MagicMock()
    server.resolve_item_to_remote_paths.return_value = [("42", "/data/tv/Show/S01E01.mkv")]
    assert inspect.resolve_local_path(server, cfg, "42") == str(media_root / "tv" / "Show" / "S01E01.mkv")


def test_resolve_local_path_without_mapping_uses_the_server_path(media_root):
    cfg = server_config("jf", ServerType.JELLYFIN)
    server = MagicMock()
    server.resolve_item_to_remote_paths.return_value = [("abc", str(media_root / "tv" / "Show" / "S01E01.mkv"))]
    assert inspect.resolve_local_path(server, cfg, "abc") == str(media_root / "tv" / "Show" / "S01E01.mkv")


@pytest.mark.parametrize("remote", [[], [("42", "")], RuntimeError("down")], ids=["unknown", "no-path", "server-down"])
def test_resolve_local_path_none_when_the_server_gives_no_file(media_root, remote):
    cfg = server_config("plex", ServerType.PLEX)
    cfg.path_mappings.append({"remote_prefix": "/data/tv", "local_prefix": str(media_root / "tv")})
    server = MagicMock()
    if isinstance(remote, Exception):
        server.resolve_item_to_remote_paths.side_effect = remote
    else:
        server.resolve_item_to_remote_paths.return_value = remote
    assert inspect.resolve_local_path(server, cfg, "42") is None


def test_resolve_local_path_never_opens_a_folder(media_root):
    cfg = server_config("jf", ServerType.JELLYFIN)
    server = MagicMock()
    server.resolve_item_to_remote_paths.return_value = [("abc", str(media_root / "tv" / "Show"))]
    with pytest.raises(inspect.VersionNotHereError):
        inspect.resolve_local_path(server, cfg, "abc")


def _two_versions(media_root, *, on_disk):
    (media_root / "tv" / "Show" / "S01E01.mkv").unlink()
    for name in on_disk:
        (media_root / "tv" / "Show" / name).write_bytes(b"x")
    return [(v, f"/data/tv/Show/{name}") for v, name in (("v1", "S01E01 - 1080p.mkv"), ("v2", "S01E01 - 2160p.mkv"))]


V1, V2 = "S01E01 - 1080p.mkv", "S01E01 - 2160p.mkv"


def _version_file(media_root, name, *, mapped=True):
    """The version's file as the Inspector's search row gives it: its first mapped local path (or the server's path)."""
    return str(media_root / "tv" / "Show" / name) if mapped else f"/data/tv/Show/{name}"


# Version ids as each server reports them for a two-version item (V1, V2), and the item ids a search row carries.
# Plex: every version shares the item's rating key. Jellyfin: a merged item's id is its primary version's source id.
# Emby: each version is its own item, and its media sources list the other version too.
JF_V1, JF_V2 = "0123456789abcdef0123456789abcde1", "0123456789abcdef0123456789abcde2"


_VERSION_IDS = {
    ServerType.PLEX: ("42", "42"),
    ServerType.JELLYFIN: (JF_V1, JF_V2),
    ServerType.EMBY: ("53", "55"),
}


def _two_version_server(media_root, stype, on_disk):
    cfg = server_config("srv", stype)
    cfg.path_mappings.append({"remote_prefix": "/data/tv", "local_prefix": str(media_root / "tv")})
    server = MagicMock()
    ids = _VERSION_IDS[stype]
    server.resolve_item_to_remote_paths.return_value = [
        (vid, remote) for vid, (_v, remote) in zip(ids, _two_versions(media_root, on_disk=on_disk), strict=True)
    ]
    return cfg, server


@pytest.mark.parametrize(
    ("stype", "asked", "version_file", "on_disk", "expected"),
    [
        # Plex: every version shares the item's id, so the search row's file says which version was clicked.
        (ServerType.PLEX, "42", V2, [V1, V2], V2),
        (ServerType.PLEX, "42", V1, [V1, V2], V1),
        # ...whichever form of the path the row carried (mapped here, or the server's own when unmapped).
        (ServerType.PLEX, "42", "remote:" + V2, [V1, V2], V2),
        # No version named: the first version with a file here, as before.
        (ServerType.PLEX, "42", None, [V2], V2),
        (ServerType.PLEX, "42", None, [V1, V2], V1),
        # Jellyfin: a version's own id opens that version, whichever is listed first.
        (ServerType.JELLYFIN, JF_V2, None, [V1, V2], V2),
        (ServerType.JELLYFIN, JF_V2, V2, [V1, V2], V2),
        # The merged item's own id is its primary version.
        (ServerType.JELLYFIN, JF_V1, None, [V1, V2], V1),
        # The same id written with dashes.
        (ServerType.JELLYFIN, "01234567-89ab-cdef-0123-456789abcde2", None, [V1, V2], V2),
        # A row whose file names none of the item's versions (a stale search) falls back to the id.
        (ServerType.JELLYFIN, JF_V2, "S01E01 - 720p.mkv", [V1, V2], V2),
        # Emby: the item's id matches its own media source, wherever the other version is listed.
        (ServerType.EMBY, "55", None, [V1, V2], V2),
        (ServerType.EMBY, "53", None, [V1, V2], V1),
    ],
    ids=[
        "plex-clicked-v2",
        "plex-clicked-v1",
        "plex-clicked-v2-server-path",
        "plex-no-version-only-v2-here",
        "plex-no-version-both-here",
        "jellyfin-clicked-v2",
        "jellyfin-clicked-v2-with-file",
        "jellyfin-item-id-is-its-primary-version",
        "jellyfin-dashed-id",
        "jellyfin-stale-file-uses-the-id",
        "emby-clicked-55",
        "emby-clicked-53",
    ],
)
def test_resolve_local_path_opens_the_version_asked_for(media_root, stype, asked, version_file, on_disk, expected):
    cfg, server = _two_version_server(media_root, stype, on_disk)
    if version_file and version_file.startswith("remote:"):
        version_file = _version_file(media_root, version_file.removeprefix("remote:"), mapped=False)
    elif version_file:
        version_file = _version_file(media_root, version_file)

    assert inspect.resolve_local_path(server, cfg, asked, version_file=version_file) == str(
        media_root / "tv" / "Show" / expected
    )
    server.resolve_item_to_remote_paths.assert_called_once_with(asked)


@pytest.mark.parametrize(
    ("stype", "asked", "version_file", "on_disk"),
    [
        # Never open another version in place of the one clicked; say it's not here.
        (ServerType.PLEX, "42", V1, [V2]),
        (ServerType.PLEX, "42", V2, [V1]),
        (ServerType.JELLYFIN, JF_V2, None, [V1]),
        (ServerType.JELLYFIN, JF_V2, V2, [V1]),
        (ServerType.JELLYFIN, JF_V1, None, [V2]),
        (ServerType.EMBY, "55", None, [V1]),
        (ServerType.EMBY, "55", V2, [V1]),
    ],
    ids=[
        "plex-v1-not-here",
        "plex-v2-not-here",
        "jellyfin-v2-not-here",
        "jellyfin-v2-not-here-with-file",
        "jellyfin-primary-not-here",
        "emby-55-not-here",
        "emby-55-not-here-with-file",
    ],
)
def test_resolve_local_path_says_the_version_asked_for_isnt_here(media_root, stype, asked, version_file, on_disk):
    cfg, server = _two_version_server(media_root, stype, on_disk)

    with pytest.raises(inspect.VersionNotHereError, match="This version's file isn't on this disk"):
        inspect.resolve_local_path(
            server, cfg, asked, version_file=_version_file(media_root, version_file) if version_file else None
        )


@pytest.mark.parametrize("stype", [ServerType.PLEX, ServerType.JELLYFIN, ServerType.EMBY])
def test_resolve_local_path_says_an_items_only_version_isnt_here(media_root, stype):
    cfg = server_config("srv", stype)
    cfg.path_mappings.append({"remote_prefix": "/data/tv", "local_prefix": str(media_root / "tv")})
    server = MagicMock()
    server.resolve_item_to_remote_paths.return_value = [("42", "/data/tv/Show/S01E02.mkv")]

    with pytest.raises(inspect.VersionNotHereError):
        inspect.resolve_local_path(server, cfg, "42")


def test_resolve_local_path_none_when_no_version_was_asked_for_and_none_is_here(media_root):
    cfg, server = _two_version_server(media_root, ServerType.PLEX, on_disk=[])

    assert inspect.resolve_local_path(server, cfg, "42") is None


@pytest.mark.parametrize(
    ("stype", "asked", "version_file"),
    [
        # A Plex row whose file is none of the item's versions any more: the id can't say which one was clicked.
        (ServerType.PLEX, "42", "S01E01 - 720p.mkv"),
        (ServerType.JELLYFIN, "fedcba9876543210fedcba9876543210", None),
        (ServerType.EMBY, "77", None),
    ],
    ids=["plex-stale-file", "jellyfin-id-naming-no-version", "emby-id-naming-no-version"],
)
def test_resolve_local_path_says_the_version_isnt_on_the_server_any_more(media_root, stype, asked, version_file):
    cfg, server = _two_version_server(media_root, stype, on_disk=[V1, V2])

    with pytest.raises(inspect.VersionNotHereError, match="This version isn't on the server any more"):
        inspect.resolve_local_path(
            server, cfg, asked, version_file=_version_file(media_root, version_file) if version_file else None
        )


@pytest.mark.parametrize(("stage", "detection_asked"), [("inspector", False), ("edit-tab", True)])
def test_only_the_edit_tab_asks_plex_for_its_own_detection_settings(stage, detection_asked, monkeypatch):
    # The Inspector's row shows only the capability state; Plex's detection settings are one more Plex request.
    from media_preview_generator.markers.publishers import plex_db
    from media_preview_generator.markers.publishers.base import PublishError
    from media_preview_generator.plex_db import database

    monkeypatch.setattr(
        plex_db.PlexMarkerPublisher,
        "_local_checks",
        lambda self, *, deadline: CapabilityReport(Capability.READY, "", {"db_path": "/plex/db", "lock_holder": True}),
    )

    def no_database(self, *, read_only, deadline):
        raise PublishError("stop before the schema checks", state=Capability.MISCONFIGURED)

    monkeypatch.setattr(database.LocalPlexDb, "database", no_database)
    server = MagicMock(name="plex-client")
    server.get_server_status.return_value = {"plex_pass": True, "version": "1.43.0"}
    cfg = server_config("plex", ServerType.PLEX, markers=_plex_markers(enabled=True))
    if stage == "inspector":
        assert inspect._capability_state(server, cfg) == "misconfigured"
    else:
        assert inspect.server_status_payload(server, cfg)["capability"]["state"] == "misconfigured"
    assert server.get_marker_detection_prefs.called is detection_asked
