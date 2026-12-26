"""Payload builders for the server Edit tab (status) and the Inspector tab (item), without Flask."""

from __future__ import annotations

import dataclasses
import os
import threading
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from media_preview_generator.markers import inspect
from media_preview_generator.markers.decide_chapters import chapter_over_story
from media_preview_generator.markers.decide_model import DecisionStatus, TypeDecision
from media_preview_generator.markers.models import Candidate, FileIdentity, Marker, MarkerType, MediaIds, Source
from media_preview_generator.markers.publishers.base import Capability, CapabilityReport
from media_preview_generator.markers.publishers.jellyfin import MARKERS_FEATURE
from media_preview_generator.markers.publishers.plex_db import SAME_HOST_PATH_ADVICE
from media_preview_generator.markers.store import MarkerStore
from media_preview_generator.markers.versions import answer_versions
from media_preview_generator.servers.base import Library, ServerType
from tests.markers.fakes import FakeRegistry, server_config
from tests.markers.store_seeds import lock_marker

T = MarkerType
CONFIRMED = "2026-09-13T00:00:00+00:00"
FETCHED = "2026-09-14T00:00:00+00:00"
DURATION = 1_320_000
INTRO = Marker(T.INTRO, 11_000, 37_000, ("chapters", "theintrodb"))
CREDITS = Marker(T.CREDITS, 1_290_000, DURATION, ("chapters",))
RECAP = Marker(T.RECAP, 0, 9_000, ("chapters",))


def _plex_markers(*, enabled, confirmed=CONFIRMED, library_ids=None, redetect="restore"):
    return {
        "enabled": enabled,
        "library_ids": library_ids,
        "plex": {"db_write_confirmed_at": confirmed, "on_plex_redetect": redetect},
    }


class _PublisherFactory:
    """Stands in for ``publisher_for``: records every call, answers a report per server type."""

    def __init__(self, reports=None, *, raises=None):
        self.calls = []
        self.reports = reports or {}
        self.raises = raises
        # What ``types_not_made_for_file`` answers (an exception is raised): Plex can't tell, unless a test says.
        self.stale = None
        self.built = []  # (server id, publisher_for kwargs, publisher)

    def __call__(self, server, config, **kwargs):
        self.calls.append({"server": server, "config": config, **kwargs})
        pub = MagicMock(name=f"publisher-{config.id}")
        if self.raises is not None:
            pub.capability.side_effect = self.raises
        else:
            pub.capability.return_value = self.reports.get(config.type, CapabilityReport(Capability.READY, "ok"))
        if isinstance(self.stale, Exception):
            pub.types_not_made_for_file.side_effect = self.stale
        else:
            pub.types_not_made_for_file.return_value = self.stale
        self.built.append((config.id, kwargs, pub))
        return pub

    def stale_asks(self):
        """Every stale check made: (server id, publisher_for kwargs, item ids ``types_not_made_for_file`` was asked)."""
        return [
            (sid, kwargs, [c.args for c in pub.types_not_made_for_file.call_args_list])
            for sid, kwargs, pub in self.built
            if pub.types_not_made_for_file.called
        ]


@pytest.fixture
def factory(monkeypatch):
    fake = _PublisherFactory()
    monkeypatch.setattr(inspect, "publisher_for", fake)
    return fake


# --------------------------------------------------------------------------- server_status_payload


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


# --------------------------------------------------------------------------- resolve_local_path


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


# --------------------------------------------------------------------------- item_payload

PATH = "/media/tv/Show/Season 01/Show - S01E01.mkv"


@pytest.fixture
def store(tmp_path):
    s = MarkerStore(str(tmp_path / "markers.db"), clock=lambda: datetime(2026, 9, 14, tzinfo=UTC))
    yield s
    s.close()


def _registry(*configs):
    return FakeRegistry({c.id: c for c in configs})


def _decided(marker):
    return TypeDecision(marker.type, DecisionStatus.DECIDED, (marker,), None, "agreed")


def _none(mtype, status=DecisionStatus.NO_EVIDENCE, reason="nothing found"):
    return TypeDecision(mtype, status, (), None, reason)


def _known_file(store, decisions=None):
    rec = store.upsert_file(
        FileIdentity(PATH, 100, 200), duration_ms=DURATION, season_key="/media/tv/Show", is_movie=False
    )
    store.replace_evidence(
        rec.id, Source.CHAPTERS, [Candidate(T.INTRO, 11_000, 37_000, Source.CHAPTERS, origin="Opening")]
    )
    store.replace_evidence(rec.id, Source.THEINTRODB, [], detail="no data")
    store.save_decisions(
        rec.id,
        decisions
        or {
            T.INTRO: _decided(INTRO),
            T.CREDITS: _decided(CREDITS),
            T.RECAP: _none(T.RECAP),
            T.PREVIEW: _none(T.PREVIEW, DecisionStatus.DISABLED, "not detected"),
        },
        settings_fingerprint="f",
    )
    return rec


def _published(
    store, rec, server_id, item_id, ours, *, basis_for=None, status="written", message="2 marker(s)", kept=None
):
    store.set_publish_state(rec.id, server_id, item_id=item_id, markers=list(ours), status=status, message=message)
    version = store.set_item_publish_state(server_id, item_id, list(ours), "written", kept_types=kept)
    if basis_for is not None:
        store.set_publish_basis(
            rec.id, server_id, decided_hash=MarkerStore.markers_hash(basis_for), item_version=version
        )
    return version


def _plex_rows(*markers, final_credits=True):
    return [
        {
            "type": m.type.value,
            "start_ms": m.start_ms,
            "end_ms": m.end_ms,
            "final": m.type is T.CREDITS and final_credits,
        }
        for m in markers
    ]


def _jf_rows(*markers):
    names = {T.INTRO: "Intro", T.CREDITS: "Outro", T.RECAP: "Recap", T.PREVIEW: "Preview"}
    return [{"Type": names[m.type], "StartTicks": m.start_ms * 10_000, "EndTicks": m.end_ms * 10_000} for m in markers]


def _row(payload, server_id):
    return next(r for r in payload["servers"] if r["server_id"] == server_id)


def test_unknown_file_lists_every_owning_server(store, factory):
    plex = server_config("plex", ServerType.PLEX)
    jf = server_config("jf", ServerType.JELLYFIN, markers={"enabled": False, "library_ids": None})
    elsewhere = server_config("other", ServerType.JELLYFIN, root="/elsewhere")
    turned_off = server_config("off", ServerType.PLEX, enabled=False)
    registry = _registry(plex, jf, elsewhere, turned_off)
    factory.reports[ServerType.JELLYFIN] = CapabilityReport(Capability.DISABLED, "off")

    payload = inspect.item_payload(PATH, registry=registry, store=store)

    assert payload["known"] is False
    assert payload["canonical_path"] == PATH
    assert payload["duration_ms"] is None and payload["is_movie"] is None
    assert payload["evidence"] == []
    assert payload["decisions"] == {
        t.value: {"status": None, "reason": "", "markers": [], "proposed": None, "shortened_by": None}
        for t in MarkerType
    }
    assert payload["servers"] == [
        {
            "server_id": "plex",
            "server_name": "PLEX",
            "server_type": "plex",
            "markers_enabled": True,
            "capability_state": "ready",
            "can_show": ["intro", "credits"],
            "current": [],
            # Nothing shown, so there is nothing to draw and the item's length isn't read.
            "duration_ms": None,
            "keeps_server_markers": False,
            "published": [],
            "publish_status": None,
            "publish_message": "",
            "item_status": None,
            "plan": "nothing_to_publish",
            "plan_reason": "",
            "version_count": None,  # the fake Plex doesn't say
            "error": None,
        },
        {
            "server_id": "jf",
            "server_name": "JF",
            "server_type": "jellyfin",
            "markers_enabled": False,
            "capability_state": "disabled",
            "can_show": ["intro", "credits", "recap", "preview"],
            "current": [],
            "duration_ms": None,
            "keeps_server_markers": False,
            "published": [],
            "publish_status": None,
            "publish_message": "",
            "item_status": None,
            "plan": "not_enabled",
            "plan_reason": "Intro & Credits is off for this server",
            "version_count": None,
            "error": None,
        },
    ]
    # Capability uses each server's stored settings (no preview override) for the Inspector.
    assert [(c["config"].id, c.get("settings")) for c in factory.calls] == [("plex", None), ("jf", None)]
    registry.get("plex").resolve_remote_path_to_item_id.assert_called_once_with(PATH, library_ids=["1"])
    registry.get("plex").get_markers.assert_called_once_with("item-plex", unknown_if_hidden=False)
    registry.get("jf").get_media_segments.assert_called_once_with("item-jf")


def test_library_with_previews_off_still_owns_the_file(store, factory):
    lib = Library("1", "TV Shows", ("/media",), enabled=False)
    payload = inspect.item_payload(
        PATH, registry=_registry(server_config("plex", ServerType.PLEX, libraries=[lib])), store=store
    )
    assert [r["server_id"] for r in payload["servers"]] == ["plex"]
    assert _row(payload, "plex")["markers_enabled"] is True


@pytest.mark.parametrize(
    ("library_ids", "name", "enabled", "reason"),
    [
        (["2"], "TV Shows", True, "This library isn't selected for Intro & Credits on this server"),
        (None, "Sports", True, "This library isn't selected for Intro & Credits on this server"),
        (["1"], "Sports", True, None),  # an explicit choice includes a sports library
        (None, "TV Shows", True, None),
    ],
)
def test_library_selection_decides_markers_enabled(store, factory, library_ids, name, enabled, reason):
    _known_file(store)
    cfg = server_config(
        "jf",
        ServerType.JELLYFIN,
        markers={"enabled": enabled, "library_ids": library_ids},
        libraries=[Library("1", name, ("/media",))],
    )
    row = _row(inspect.item_payload(PATH, registry=_registry(cfg), store=store), "jf")
    if reason is None:
        assert row["markers_enabled"] is True
        assert row["plan"] == "will_add"
    else:
        assert row["markers_enabled"] is False
        assert (row["plan"], row["plan_reason"]) == ("not_enabled", reason)


def test_excluded_path_is_not_listed(store, factory):
    cfg = server_config("plex", ServerType.PLEX, exclude_paths=[{"value": "/media/tv/Show", "type": "path"}])
    assert inspect.item_payload(PATH, registry=_registry(cfg), store=store)["servers"] == []


def test_missing_client_is_not_listed(store, factory):
    registry = _registry(server_config("plex", ServerType.PLEX))
    registry.get = lambda sid: None
    assert inspect.item_payload(PATH, registry=registry, store=store)["servers"] == []


@pytest.mark.parametrize(
    ("status", "reason", "expected"),
    [
        (
            DecisionStatus.DECIDED,
            "chapters; start shortened to the server's own marker (plex)",
            {"servers": ["PLEX"]},
        ),
        # a server that has since been removed keeps its id
        (
            DecisionStatus.DECIDED,
            "sources agree: skipdb, introdb; start shortened to the server's own marker (gone, plex)",
            {"servers": ["gone", "PLEX"]},
        ),
        (
            DecisionStatus.DECIDED,
            "chapters; start shortened to the server's own marker (plex); plus 1 later section from server markers",
            {"servers": ["PLEX"]},
        ),
        (DecisionStatus.DECIDED, "chapters", None),
        # an undecided type names no server, whatever its reason says
        (DecisionStatus.NO_EVIDENCE, "agreeing sources disagree on the other edge", None),
    ],
    ids=["one-server", "removed-server", "and-a-later-section", "not-shortened", "undecided"],
)
def test_decisions_name_the_servers_whose_own_markers_shortened_them(store, factory, status, reason, expected):
    rec = _known_file(store)
    marker = CREDITS if status is DecisionStatus.DECIDED else None
    proposed = None if marker else CREDITS
    store.save_decisions(
        rec.id,
        {T.CREDITS: TypeDecision(T.CREDITS, status, ((marker,) if marker is not None else ()), proposed, reason)},
        settings_fingerprint="f",
    )
    registry = _registry(server_config("plex", ServerType.PLEX))
    payload = inspect.item_payload(PATH, registry=registry, store=store)
    assert payload["decisions"]["credits"]["reason"] == reason
    assert payload["decisions"]["credits"]["shortened_by"] == expected
    assert payload["decisions"]["intro"]["shortened_by"] is None


def test_known_file_decisions_and_evidence(store, factory):
    rec = _known_file(store)
    store.save_decisions(
        rec.id,
        {
            T.RECAP: TypeDecision(
                T.RECAP, DecisionStatus.NO_EVIDENCE, (), Marker(T.RECAP, 1_000, 8_000, ("x",)), "disagree"
            )
        },
        settings_fingerprint="f",
    )
    payload = inspect.item_payload(PATH, registry=_registry(), store=store)
    assert payload["known"] is True
    assert (payload["duration_ms"], payload["is_movie"]) == (DURATION, False)
    assert payload["decisions"] == {
        "intro": {
            "status": "decided",
            "reason": "agreed",
            "markers": [
                {
                    "type": "intro",
                    "start_ms": 11_000,
                    "end_ms": 37_000,
                    "decided_by": ["chapters", "theintrodb"],
                    "locked": False,
                    "locked_at": None,
                }
            ],
            "proposed": None,
            "shortened_by": None,
        },
        "credits": {
            "status": "decided",
            "reason": "agreed",
            "markers": [
                {
                    "type": "credits",
                    "start_ms": 1_290_000,
                    "end_ms": DURATION,
                    "decided_by": ["chapters"],
                    "locked": False,
                    "locked_at": None,
                }
            ],
            "proposed": None,
            "shortened_by": None,
        },
        "recap": {
            "status": "no_evidence",
            "reason": "disagree",
            "markers": [],
            "proposed": {"start_ms": 1_000, "end_ms": 8_000, "decided_by": ["x"]},
            "shortened_by": None,
        },
        "preview": {
            "status": "disabled",
            "reason": "not detected",
            "markers": [],
            "proposed": None,
            "shortened_by": None,
        },
    }
    assert payload["evidence"] == [
        {
            "source": "chapters",
            "origin": "",
            "type": "intro",
            "start_ms": 11_000,
            "end_ms": 37_000,
            "confidence": 1.0,
            "detail": "",
            "fetched_at": FETCHED,
            "label": "Opening",
            "stale": False,
            "verdict": {"kind": "used", "gap_ms": 0, "section": 0, "edges": ["start", "end"]},
        },
        {
            "source": "theintrodb",
            "origin": "",
            "type": None,
            "start_ms": None,
            "end_ms": None,
            "confidence": None,
            "detail": "no data",
            "fetched_at": FETCHED,
            "label": "",
            "stale": False,
            "verdict": None,
        },
    ]


@pytest.mark.parametrize(
    ("mtype", "source", "span", "verdict"),
    [
        # An intro is judged on its end: a matching start doesn't count, a different start doesn't matter.
        (T.INTRO, Source.SKIPDB, (11_000, 67_000), {"kind": "differs", "gap_ms": 30_000, "section": 0}),
        (T.INTRO, Source.SKIPDB, (25_000, 37_000), {"kind": "agrees", "gap_ms": 0, "section": 0}),
        (T.INTRO, Source.SKIPDB, (11_000, 42_001), {"kind": "differs", "gap_ms": 5_001, "section": 0}),
        (
            T.INTRO,
            Source.CHAPTERS,
            (11_000, 67_000),
            {"kind": "used", "gap_ms": 30_000, "section": 0, "edges": ["start"]},
        ),
        # Credits are judged on their start, against the nearest decided section.
        (T.CREDITS, Source.SKIPDB, (1_010_000, DURATION), {"kind": "agrees", "gap_ms": 10_000, "section": 0}),
        (T.CREDITS, Source.SKIPDB, (1_279_000, None), {"kind": "differs", "gap_ms": 11_000, "section": 1}),
        (
            T.CREDITS,
            Source.CHAPTERS,
            (1_289_000, None),
            {"kind": "used", "gap_ms": 1_000, "section": 1, "edges": ["start", "end"]},
        ),
        (T.RECAP, Source.SKIPDB, (0, 9_000), None),
    ],
)
def test_an_evidence_row_says_what_the_decision_made_of_it(store, factory, mtype, source, span, verdict):
    sections = (Marker(T.CREDITS, 1_000_000, 1_100_000, ("credits_text",)), CREDITS)
    rec = _known_file(
        store,
        {
            T.INTRO: TypeDecision(T.INTRO, DecisionStatus.DECIDED, (INTRO,), None, "agreed"),
            T.CREDITS: TypeDecision(T.CREDITS, DecisionStatus.DECIDED, sections, None, "agreed"),
        },
    )
    store.replace_evidence(rec.id, source, [Candidate(mtype, *span, source)])

    row = next(
        r
        for r in inspect.item_payload(PATH, registry=_registry(), store=store)["evidence"]
        if r["source"] == source.value and r["type"] == mtype.value
    )

    assert (row["verdict"], row["stale"]) == (verdict, False)


def test_an_evidence_row_shows_what_the_last_check_recorded(store, factory):
    rec = _known_file(store)
    recorded = {"source": "chapters", "origin": "Opening", "start_ms": 11_000, "end_ms": 37_000}
    recorded |= {"kind": "set_aside", "why": "a reason from the check"}
    store.save_answers(rec.id, {T.INTRO: [recorded]}, stored=store.get_decisions(rec.id))

    rows = inspect.item_payload(PATH, registry=_registry(), store=store)["evidence"]

    assert next(r for r in rows if r["source"] == "chapters")["verdict"] == recorded


def test_a_recorded_outcome_goes_with_the_decision_it_was_recorded_for(store, factory):
    rec = _known_file(store)
    store.save_answers(rec.id, {T.INTRO: [{"source": "chapters"}]}, stored=store.get_decisions(rec.id))

    store.save_decisions(rec.id, {T.INTRO: _decided(INTRO)}, settings_fingerprint="g")

    assert store.get_decisions(rec.id)[T.INTRO].answers == ()


def test_a_server_marker_made_for_an_earlier_file_is_flagged(store, factory):
    rec = _known_file(store)
    answer = Candidate(T.INTRO, 11_000, 37_000, Source.SERVER_MARKERS, origin="plex-1", stale=True)
    store.replace_evidence(rec.id, Source.SERVER_MARKERS, [answer], origin="plex-1")

    rows = inspect.item_payload(PATH, registry=_registry(), store=store)["evidence"]

    assert [r["stale"] for r in rows if r["source"] == "server_markers"] == [True]


def test_a_credits_chapter_on_story_shows_as_an_answer_without_times(store, factory):
    rec = _known_file(store, {t: _none(t) for t in MarkerType})
    store.replace_evidence(rec.id, Source.CREDITS_TEXT, [chapter_over_story(CREDITS_TEXT.start_ms, DURATION)])

    row = inspect.item_payload(PATH, registry=_registry(), store=store)["evidence"][-1]
    assert (row["source"], row["type"], row["start_ms"], row["end_ms"], row["detail"]) == (
        "credits_text", None, None, None, "people talk over the credits chapter until it ends",
    )  # fmt: skip
    assert inspect._chips(store.evidence_rows(rec.id)) == inspect._chips(
        [r for r in store.evidence_rows(rec.id) if r.source is not Source.CREDITS_TEXT]
    )


def test_decision_lists_every_span(store, factory):
    rec = _known_file(store, {t: _none(t) for t in MarkerType})
    store.save_user_markers(
        rec.id,
        [Marker(T.CREDITS, 1_000_000, 1_050_000, ("user",)), Marker(T.CREDITS, 1_200_000, 1_300_000, ("user",))],
        settings_fingerprint="f",
    )
    payload = inspect.item_payload(PATH, registry=_registry(server_config("plex", ServerType.PLEX)), store=store)
    spans = payload["decisions"]["credits"]["markers"]
    assert [(m["start_ms"], m["end_ms"], m["locked"]) for m in spans] == [
        (1_000_000, 1_050_000, True),
        (1_200_000, 1_300_000, True),
    ]


def test_locked_marker_shows_as_locked_and_is_published(store, factory):
    rec = _known_file(store, {t: _none(t) for t in MarkerType})
    store.save_user_markers(rec.id, [Marker(T.INTRO, 5_000, 30_000, ("user",))], settings_fingerprint="f")
    payload = inspect.item_payload(PATH, registry=_registry(server_config("plex", ServerType.PLEX)), store=store)
    marker = payload["decisions"]["intro"]["markers"][0]
    locked_at = marker.pop("locked_at")
    assert marker == {
        "type": "intro",
        "start_ms": 5_000,
        "end_ms": 30_000,
        "decided_by": ["user"],
        "locked": True,
    }
    assert locked_at, "the editor shows when the user locked it"
    assert _row(payload, "plex")["plan"] == "will_add"


def test_a_proposal_carries_the_sources_the_editor_would_override(store, factory):
    """The editor says what an undecided type's closest answer was based on before the user replaces it."""
    rec = _known_file(store, {t: _none(t) for t in MarkerType})
    store.save_decisions(
        rec.id,
        {
            T.CREDITS: TypeDecision(
                T.CREDITS,
                DecisionStatus.NO_EVIDENCE,
                (),
                Marker(T.CREDITS, 1_290_000, DURATION, ("chapters", "skipdb")),
                "sources disagree",
            )
        },
        settings_fingerprint="f",
    )
    payload = inspect.item_payload(PATH, registry=_registry(), store=store)
    assert payload["decisions"]["credits"]["proposed"] == {
        "start_ms": 1_290_000,
        "end_ms": DURATION,
        "decided_by": ["chapters", "skipdb"],
    }


def test_plex_up_to_date_when_current_equals_published_equals_decided(store, factory):
    rec = _known_file(store)
    _published(store, rec, "plex", "rk-1", [INTRO, CREDITS], basis_for=[INTRO, CREDITS])
    registry = _registry(server_config("plex", ServerType.PLEX))
    registry.get("plex").get_markers.return_value = _plex_rows(INTRO, CREDITS)

    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")

    # Both are ours: Plex's open-ended credits are the ones we sent to the end of the file.
    assert row["current"] == [
        {"type": "intro", "start_ms": 11_000, "end_ms": 37_000, "ours": True, "stale": False},
        {"type": "credits", "start_ms": 1_290_000, "end_ms": None, "ours": True, "stale": False},
    ]
    assert row["published"] == [
        {"type": "intro", "start_ms": 11_000, "end_ms": 37_000},
        {"type": "credits", "start_ms": 1_290_000, "end_ms": DURATION},
    ]
    assert (row["publish_status"], row["publish_message"], row["plan"]) == ("written", "2 marker(s)", "up_to_date")
    # The file's publish state already knows the item: no lookup by path.
    registry.get("plex").resolve_remote_path_to_item_id.assert_not_called()
    registry.get("plex").get_markers.assert_called_once_with("rk-1", unknown_if_hidden=False)
    # Everything shown is ours, so Plex's database isn't asked which markers were made for an earlier file.
    assert factory.stale_asks() == []


def test_plex_will_replace_when_plex_shows_its_own_intro(store, factory):
    # South Park S01E01: Plex's own detection put the intro at 1:16.5–1:52.7; the sources decided 0:11–0:37.
    _known_file(store)
    registry = _registry(server_config("plex", ServerType.PLEX))
    plex_intro = Marker(T.INTRO, 76_500, 112_700, ("plex",))
    registry.get("plex").get_markers.return_value = _plex_rows(plex_intro)
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")
    assert row["current"] == [{"type": "intro", "start_ms": 76_500, "end_ms": 112_700, "ours": False, "stale": False}]
    assert row["plan"] == "will_replace"
    assert row["published"] == [] and row["publish_status"] is None


def test_plex_a_locked_nudge_inside_the_version_tolerance_reads_as_will_replace(store, factory):
    # The Plex publisher keeps what the item already shows when it agrees within VERSION_AGREEMENT_MS -- except for a
    # locked type, whose own times are written however close they are. Without the same exception here the Inspector
    # reports "Up to date" for the very edit the editor exists to deliver: the user nudges a marker 1.5 s, saves, and
    # the row says nothing needs doing. 1-2 s is the band where this shows; under 1 s _SAME_TOLERANCE_MS hides it.
    nudged = Marker(T.CREDITS, 1_291_500, DURATION, ("user",), locked=True)
    rec = _known_file(store, {T.INTRO: _none(T.INTRO), T.CREDITS: _decided(CREDITS)})
    _published(store, rec, "plex", "rk-1", [CREDITS], basis_for=[CREDITS])
    store.save_user_markers(rec.id, [nudged], settings_fingerprint="fp")
    registry = _registry(server_config("plex", ServerType.PLEX))
    registry.get("plex").get_markers.return_value = _plex_rows(CREDITS)

    payload = inspect.item_payload(PATH, registry=registry, store=store)
    row = _row(payload, "plex")

    assert row["plan"] == "will_replace"
    # ... and the times it will replace with are the user's, not the ones the item already shows.
    assert payload["decisions"]["credits"]["markers"][0]["start_ms"] == 1_291_500
    assert row["current"] == [{"type": "credits", "start_ms": 1_290_000, "end_ms": None, "ours": True, "stale": False}]


@pytest.mark.parametrize(
    ("versions", "plan"),
    [
        (1, "will_replace"),  # nothing to agree with: the publisher writes what was decided
        (2, "up_to_date"),  # the publisher keeps what the item shows while the versions agree within 2 s
        (None, "will_replace"),  # unknown: "will replace" where the publisher may keep is the safe way round
    ],
    ids=["one-version", "two-versions", "unknown"],
)
def test_plex_times_of_ours_within_the_version_tolerance_read_by_the_items_versions(store, factory, versions, plan):
    # 1-2 s is the band where this shows; under 1 s _SAME_TOLERANCE_MS hides it.
    left = Marker(T.CREDITS, 1_288_500, DURATION, ("chapters",))
    rec = _known_file(store, {T.INTRO: _none(T.INTRO), T.CREDITS: _decided(CREDITS)})
    _published(store, rec, "plex", "rk-1", [left], basis_for=[CREDITS])
    registry = _registry(server_config("plex", ServerType.PLEX))
    registry.get("plex").get_markers.return_value = _plex_rows(left)
    registry.get("plex").get_version_count.return_value = versions

    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")

    assert (row["plan"], row["version_count"]) == (plan, versions)


def test_plex_credits_typed_before_plex_can_show_them_read_as_published(store, factory):
    # Plex shows no credits in its first 2 s: the job publishes from 2 s, and the page must compare with that.
    typed = Marker(T.CREDITS, 0, DURATION, ("user",), locked=True)
    shown = dataclasses.replace(typed, start_ms=2_000)
    rec = _known_file(store, {T.INTRO: _none(T.INTRO), T.CREDITS: _decided(typed)})
    store.save_user_markers(rec.id, [typed], settings_fingerprint="fp")
    _published(store, rec, "plex", "rk-1", [shown], basis_for=[shown])
    registry = _registry(server_config("plex", ServerType.PLEX))
    registry.get("plex").get_markers.return_value = _plex_rows(shown)

    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")

    assert row["plan"] == "up_to_date"


def test_plex_own_marker_of_a_type_we_did_not_decide_is_left_out_of_the_comparison(store, factory):
    rec = _known_file(
        store,
        {T.INTRO: _none(T.INTRO), T.CREDITS: _decided(CREDITS), T.RECAP: _none(T.RECAP), T.PREVIEW: _none(T.PREVIEW)},
    )
    _published(store, rec, "plex", "rk-1", [CREDITS], basis_for=[CREDITS])
    registry = _registry(server_config("plex", ServerType.PLEX))
    registry.get("plex").get_markers.return_value = _plex_rows(Marker(T.INTRO, 76_500, 112_700, ()), CREDITS)
    assert _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")["plan"] == "up_to_date"


def test_will_add_when_the_server_shows_nothing(store, factory):
    _known_file(store)
    registry = _registry(server_config("plex", ServerType.PLEX))
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")
    assert (row["current"], row["plan"]) == ([], "will_add")


@pytest.mark.parametrize("failure", ["none", "raises"])
def test_current_is_null_when_the_live_read_fails(store, factory, failure):
    _known_file(store)
    registry = _registry(server_config("plex", ServerType.PLEX))
    if failure == "none":
        registry.get("plex").get_markers.return_value = None
    else:
        registry.get("plex").get_markers.side_effect = RuntimeError("down")
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")
    assert row["current"] is None
    assert row["plan"] == "unknown"


@pytest.mark.parametrize("lookup", [None, RuntimeError("down")])
def test_unknown_item_id_means_no_live_read(store, factory, lookup):
    _known_file(store)
    registry = _registry(server_config("plex", ServerType.PLEX))
    server = registry.get("plex")
    if isinstance(lookup, Exception):
        server.resolve_remote_path_to_item_id.side_effect = lookup
    else:
        server.resolve_remote_path_to_item_id.return_value = lookup
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")
    assert row["current"] is None
    assert row["plan"] == "unknown"
    server.get_markers.assert_not_called()


def test_jellyfin_current_includes_our_own_served_segments(store, factory):
    rec = _known_file(store)
    _published(store, rec, "jf", "jf-item", [INTRO, CREDITS], basis_for=[INTRO, CREDITS])
    registry = _registry(server_config("jf", ServerType.JELLYFIN))
    server = registry.get("jf")
    server.get_media_segments.return_value = _jf_rows(INTRO, CREDITS)
    server.get_bridge_markers.return_value = [
        {"type": "Intro", "startTicks": INTRO.start_ms * 10_000, "endTicks": INTRO.end_ms * 10_000},
        {"type": "Outro", "startTicks": CREDITS.start_ms * 10_000, "endTicks": CREDITS.end_ms * 10_000},
    ]
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "jf")
    assert row["current"] == [
        {"type": "intro", "start_ms": 11_000, "end_ms": 37_000, "ours": True, "stale": False},
        {"type": "credits", "start_ms": 1_290_000, "end_ms": DURATION, "ours": True, "stale": False},
    ]
    assert row["plan"] == "up_to_date"
    server.get_media_segments.assert_called_once_with("jf-item")
    server.get_bridge_markers.assert_not_called()


def test_jellyfin_can_show_recaps(store, factory):
    _known_file(
        store,
        {T.INTRO: _decided(INTRO), T.CREDITS: _none(T.CREDITS), T.RECAP: _decided(RECAP), T.PREVIEW: _none(T.PREVIEW)},
    )
    registry = _registry(server_config("jf", ServerType.JELLYFIN), server_config("plex", ServerType.PLEX))
    registry.get("jf").get_media_segments.return_value = _jf_rows(RECAP, INTRO)
    payload = inspect.item_payload(PATH, registry=registry, store=store)
    assert _row(payload, "jf")["plan"] == "up_to_date"
    # Plex can't show recaps: the recap isn't part of what it would get.
    registry.get("plex").get_markers.return_value = _plex_rows(INTRO)
    assert _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")["plan"] == "up_to_date"


def test_a_server_that_needs_its_plugin_says_so_in_the_inspector(store, factory):
    _known_file(store)
    factory.reports[ServerType.EMBY] = CapabilityReport(Capability.NEEDS_PLUGIN, "")
    registry = _registry(server_config("emby", ServerType.EMBY))
    assert (
        _row(inspect.item_payload(PATH, registry=registry, store=store), "emby")["capability_state"] == "needs_plugin"
    )


def test_emby_row_reads_chapter_markers(store, factory):
    _known_file(store)
    registry = _registry(server_config("emby", ServerType.EMBY))
    registry.get("emby").get_chapter_markers.return_value = [
        {"marker_type": "IntroStart", "start_ms": 11_000},
        {"marker_type": "IntroEnd", "start_ms": 37_000},
        {"marker_type": "CreditsStart", "start_ms": 1_290_000},
    ]
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "emby")
    assert row["capability_state"] == "ready"
    assert row["can_show"] == ["intro", "credits"]
    # Emby's own (nothing published there): never asked about an earlier file, which only Plex can tell.
    assert row["current"] == [
        {"type": "intro", "start_ms": 11_000, "end_ms": 37_000, "ours": False, "stale": False},
        {"type": "credits", "start_ms": 1_290_000, "end_ms": None, "ours": False, "stale": False},
    ]
    assert row["plan"] == "up_to_date"


@pytest.mark.parametrize(
    ("stype", "decided_credits", "shown", "plan"),
    [
        # Lab: Plex's own credits detection kept the start but stopped before the end; ours ran to the end.
        (ServerType.PLEX, CREDITS, {"start_ms": 1_290_000, "end_ms": 1_300_000, "final": False}, "will_replace"),
        (ServerType.PLEX, CREDITS, {"start_ms": 1_290_400, "end_ms": 1_319_000, "final": True}, "up_to_date"),
        # Ours stop inside the file; Plex's final flag says its credits run to the end.
        (
            ServerType.PLEX,
            Marker(T.CREDITS, 1_290_000, 1_300_000, ("c",)),
            {"start_ms": 1_290_000, "end_ms": 1_300_000, "final": True},
            "will_replace",
        ),
        (
            ServerType.PLEX,
            Marker(T.CREDITS, 1_290_000, 1_300_000, ("c",)),
            {"start_ms": 1_290_000, "end_ms": 1_300_500, "final": False},
            "up_to_date",
        ),
        # Emby has no credits end at all, so only the start can be compared.
        (ServerType.EMBY, Marker(T.CREDITS, 1_290_000, 1_300_000, ("c",)), {"start_ms": 1_290_000}, "up_to_date"),
    ],
    ids=["plex-ends-early", "plex-final", "plex-final-vs-inside", "plex-inside", "emby-no-end"],
)
def test_a_credits_end_that_differs_is_not_up_to_date(store, factory, stype, decided_credits, shown, plan):
    _known_file(
        store,
        {
            T.INTRO: _none(T.INTRO),
            T.CREDITS: _decided(decided_credits),
            T.RECAP: _none(T.RECAP),
            T.PREVIEW: _none(T.PREVIEW),
        },
    )
    sid = stype.value
    registry = _registry(server_config(sid, stype))
    if stype is ServerType.PLEX:
        registry.get(sid).get_markers.return_value = [{"type": "credits", **shown}]
    else:
        registry.get(sid).get_chapter_markers.return_value = [
            {"marker_type": "CreditsStart", "start_ms": shown["start_ms"]}
        ]
    assert _row(inspect.item_payload(PATH, registry=registry, store=store), sid)["plan"] == plan


PLEX_CREDITS = Marker(T.CREDITS, 1_250_000, 1_280_000, ())
PLEX_INTRO = Marker(T.INTRO, 60_000, 90_000, ())
EMBY_INTRO = PLEX_INTRO


def _emby_rows(*markers):
    rows = []
    for m in markers:
        if m.type is T.INTRO:
            rows += [
                {"marker_type": "IntroStart", "start_ms": m.start_ms},
                {"marker_type": "IntroEnd", "start_ms": m.end_ms},
            ]
        else:
            rows.append({"marker_type": "CreditsStart", "start_ms": m.start_ms})
    return rows


def test_emby_plan_says_emby_skips_to_the_end_of_the_file_for_credits_that_end_before_it(store, factory):
    early = Marker(T.CREDITS, 1_250_000, 1_290_000, ("chapters",))  # a scene follows: ends 30 s before the file does
    _known_file(
        store,
        {T.INTRO: _decided(INTRO), T.CREDITS: _decided(early), T.RECAP: _none(T.RECAP), T.PREVIEW: _none(T.PREVIEW)},
    )
    registry = _registry(server_config("emby", ServerType.EMBY), server_config("jf", ServerType.JELLYFIN))
    registry.get("emby").get_chapter_markers.return_value = _emby_rows(INTRO, early)
    registry.get("jf").get_media_segments.return_value = _jf_rows(INTRO, early)
    payload = inspect.item_payload(PATH, registry=registry, store=store)
    # Emby gets the credits start anyway and says what its player does with it.
    assert (_row(payload, "emby")["plan"], _row(payload, "emby")["plan_reason"]) == (
        "up_to_date",
        "Emby skips to the end of the file",
    )
    assert (_row(payload, "jf")["plan"], _row(payload, "jf")["plan_reason"]) == ("up_to_date", "")
    registry.get("emby").get_chapter_markers.return_value = _emby_rows(INTRO)
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "emby")
    assert (row["plan"], row["plan_reason"]) == ("will_replace", "Emby skips to the end of the file")
    registry.get("emby").get_chapter_markers.return_value = None
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "emby")
    assert (row["plan"], row["plan_reason"]) == ("unknown", "Emby skips to the end of the file")


@pytest.mark.parametrize(
    ("native", "shown_end", "plan", "reason"),
    [
        (True, True, "up_to_date", ""),
        (True, False, "will_replace", ""),  # the job still has the credits end to write
        (False, False, "up_to_date", "Emby skips to the end of the file"),
    ],
    ids=["plugin-keeps-the-end-shown", "plugin-keeps-the-end-missing", "start-only-plugin"],
)
def test_an_emby_whose_plugin_keeps_a_credits_end_expects_it(store, factory, native, shown_end, plan, reason):
    early = Marker(T.CREDITS, 1_250_000, 1_290_000, ("chapters",))
    _known_file(
        store,
        {T.INTRO: _decided(INTRO), T.CREDITS: _decided(early), T.RECAP: _none(T.RECAP), T.PREVIEW: _none(T.PREVIEW)},
    )
    registry = _registry(server_config("emby", ServerType.EMBY))
    emby = registry.get("emby")
    features = [MARKERS_FEATURE, "credits_end"] if native else [MARKERS_FEATURE]
    emby.get_bridge_info_cached.return_value = {"installed": True, "version": "1.0.0.0", "features": features}
    rows = _emby_rows(INTRO, early)
    if shown_end:
        rows.append({"marker_type": "CreditsEnd", "start_ms": early.end_ms})
    emby.get_chapter_markers.return_value = rows
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "emby")
    assert (row["plan"], row["plan_reason"]) == (plan, reason)


def test_emby_keep_rule_compares_credits_by_their_start(store, factory):
    # Emby keeps no credits end: a credits start equal to ours is ours, not Emby's, even for credits ending early.
    early = Marker(T.CREDITS, 1_250_000, 1_290_000, ("chapters",))
    _known_file(
        store,
        {T.INTRO: _decided(INTRO), T.CREDITS: _decided(early), T.RECAP: _none(T.RECAP), T.PREVIEW: _none(T.PREVIEW)},
    )
    markers = {"enabled": True, "library_ids": None, "emby": {"on_emby_redetect": "keep_emby"}}
    registry = _registry(server_config("emby", ServerType.EMBY, markers=markers))
    registry.get("emby").get_chapter_markers.return_value = _emby_rows(INTRO, early)
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "emby")
    assert (row["plan"], row["plan_reason"]) == ("up_to_date", "Emby skips to the end of the file")


def test_emby_credits_that_run_to_the_end_carry_no_note(store, factory):
    _known_file(store)
    registry = _registry(server_config("emby", ServerType.EMBY))
    registry.get("emby").get_chapter_markers.return_value = _emby_rows(INTRO, CREDITS)
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "emby")
    assert (row["plan"], row["plan_reason"]) == ("up_to_date", "")


@pytest.mark.parametrize(
    ("setting", "ours", "kept", "shown", "plan", "reason"),
    [
        ("keep_emby", [INTRO, CREDITS], None, [EMBY_INTRO, CREDITS], "keeps_emby", "Keeping Emby's intro"),
        ("restore", [INTRO, CREDITS], None, [EMBY_INTRO, CREDITS], "will_replace", ""),
        ("keep_emby", [INTRO, CREDITS], None, [CREDITS], "will_replace", ""),  # gone, not replaced: ours go back
        ("keep_emby", [INTRO, CREDITS], None, [INTRO, CREDITS], "up_to_date", ""),
        ("keep_emby", [CREDITS], {T.INTRO}, [EMBY_INTRO, CREDITS], "keeps_emby", "Keeping Emby's intro"),
        ("keep_emby", [CREDITS], {T.INTRO}, [CREDITS], "will_replace", ""),  # Emby dropped its intro
        ("restore", [CREDITS], {T.INTRO}, [EMBY_INTRO, CREDITS], "will_replace", ""),  # switched to Use ours
        # A refresh deleted Emby's intro and the plugin wrote back the intro it stores: ours again, not Emby's.
        ("keep_emby", [CREDITS], {T.INTRO}, [INTRO, CREDITS], "up_to_date", ""),
    ],
    ids=["keep-replaced", "restore-replaced", "keep-missing", "keep-ours", "keep-recorded", "keep-recorded-gone", "restore-recorded", "keep-recorded-ours-again"],
)  # fmt: skip
def test_emby_markers_of_its_own_follow_the_setting(store, factory, setting, ours, kept, shown, plan, reason):
    rec = _known_file(store)
    markers = {"enabled": True, "library_ids": None, "emby": {"on_emby_redetect": setting}}
    registry = _registry(server_config("emby", ServerType.EMBY, markers=markers))
    _published(store, rec, "emby", "item-emby", ours, basis_for=[INTRO, CREDITS], kept=kept)
    registry.get("emby").get_chapter_markers.return_value = _emby_rows(*shown)
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "emby")
    assert (row["plan"], row["plan_reason"]) == (plan, reason)


@pytest.mark.parametrize(
    ("redetect", "ours", "kept", "shown", "plan", "reason"),
    [
        ("keep_plex", [INTRO, CREDITS], None, [INTRO, PLEX_CREDITS], "keeps_plex", "Keeping Plex's credits"),
        ("restore", [INTRO, CREDITS], None, [INTRO, PLEX_CREDITS], "will_replace", ""),
        # Gone, not replaced: nothing of Plex's to keep, so ours are written again.
        ("keep_plex", [INTRO, CREDITS], None, [INTRO], "will_replace", ""),
        ("keep_plex", [INTRO, CREDITS], None, [INTRO, CREDITS], "up_to_date", ""),
        # Plex's intro replaced ours and a rescan dropped the credits: the credits go back, the intro stays Plex's.
        ("keep_plex", [INTRO, CREDITS], None, [PLEX_INTRO], "will_add", "Keeping Plex's intro"),
        (
            "keep_plex",
            [INTRO, CREDITS],
            None,
            [PLEX_INTRO, PLEX_CREDITS],
            "keeps_plex",
            "Keeping Plex's intro and credits",
        ),
        # Kept on an earlier run: the item record holds only the intro.
        ("keep_plex", [INTRO], {T.CREDITS}, [INTRO, PLEX_CREDITS], "keeps_plex", "Keeping Plex's credits"),
        ("keep_plex", [INTRO], {T.CREDITS}, [INTRO], "will_replace", ""),  # Plex dropped its credits: ours go back
        ("restore", [INTRO], {T.CREDITS}, [INTRO, PLEX_CREDITS], "will_replace", ""),  # switched to restore
        # Plex's kept credits happen to match the decision: still Plex's (unlike Emby, nothing writes ours back there).
        ("keep_plex", [INTRO], {T.CREDITS}, [INTRO, CREDITS], "keeps_plex", "Keeping Plex's credits"),
    ],
    ids=[
        "keep-replaced",
        "restore-replaced",
        "keep-missing",
        "keep-ours-shown",
        "keep-mixed",
        "keep-both",
        "keep-recorded",
        "keep-recorded-gone",
        "restore-recorded",
        "keep-recorded-equal-to-decision",
    ],
)
def test_plex_markers_replaced_by_plex_follow_on_plex_redetect(
    store, factory, redetect, ours, kept, shown, plan, reason
):
    rec = _known_file(store)
    _published(store, rec, "plex", "rk-1", ours, basis_for=[INTRO, CREDITS], kept=kept)
    markers = _plex_markers(enabled=True, redetect=redetect)
    registry = _registry(server_config("plex", ServerType.PLEX, markers=markers))
    registry.get("plex").get_markers.return_value = _plex_rows(*shown, final_credits=False)
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")
    assert (row["plan"], row["plan_reason"]) == (plan, reason)


@pytest.mark.parametrize(
    ("redetect", "credits_decided", "recorded", "shown", "plan", "reason"),
    [
        # No record of ours on the item (a first publish, a reset markers.db): Plex's differing intro is kept.
        ("keep_plex", True, None, [PLEX_INTRO, CREDITS], "keeps_plex", "Keeping Plex's intro"),
        ("restore", True, None, [PLEX_INTRO, CREDITS], "will_replace", ""),
        # We removed our intro ourselves (the record lost it), then Plex filled it.
        ("keep_plex", True, [CREDITS], [PLEX_INTRO, CREDITS], "keeps_plex", "Keeping Plex's intro"),
        # The record is stale but Plex already shows our decision: ours, not Plex's.
        ("keep_plex", True, [PLEX_INTRO, CREDITS], [INTRO, CREDITS], "up_to_date", ""),
        # Plex still shows what we left and the decision changed since: ours, so the job replaces it.
        ("keep_plex", True, [PLEX_INTRO, CREDITS], [PLEX_INTRO, CREDITS], "will_replace", ""),
        # Credits aren't decided any more and Plex replaced ours: the job leaves Plex's credits alone.
        ("keep_plex", False, [INTRO, CREDITS], [INTRO, PLEX_CREDITS], "up_to_date", ""),
    ],
    ids=[
        "keep-no-record",
        "restore-no-record",
        "keep-after-our-removal",
        "keep-stale-record",
        "keep-decision-changed",
        "keep-undecided-type-replaced",
    ],
)
def test_plex_markers_we_have_no_record_of_follow_on_plex_redetect(
    store, factory, redetect, credits_decided, recorded, shown, plan, reason
):
    decisions = {
        T.INTRO: _decided(INTRO),
        T.CREDITS: _decided(CREDITS) if credits_decided else _none(T.CREDITS),
        T.RECAP: _none(T.RECAP),
        T.PREVIEW: _none(T.PREVIEW),
    }
    rec = _known_file(store, decisions)
    if recorded is not None:
        _published(store, rec, "plex", "rk-1", recorded)  # no basis: the file publishes again on its next job
    registry = _registry(server_config("plex", ServerType.PLEX, markers=_plex_markers(enabled=True, redetect=redetect)))
    registry.get("plex").resolve_remote_path_to_item_id.return_value = "rk-1"
    registry.get("plex").get_markers.return_value = _plex_rows(*shown, final_credits=False)
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")
    assert (row["plan"], row["plan_reason"]) == (plan, reason)


def test_keep_plex_holds_on_every_path_not_only_an_unchanged_file(store, factory):
    # A forced run, a skipped or failed attempt, or another version's publish all go through the publisher's keep rule.
    rec = _known_file(store)
    _published(store, rec, "plex", "rk-1", [INTRO, CREDITS], basis_for=[INTRO])
    registry = _registry(
        server_config("plex", ServerType.PLEX, markers=_plex_markers(enabled=True, redetect="keep_plex"))
    )
    registry.get("plex").get_markers.return_value = _plex_rows(INTRO, PLEX_CREDITS, final_credits=False)
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")
    assert (row["plan"], row["plan_reason"]) == ("keeps_plex", "Keeping Plex's credits")


def test_plex_waiting_on_versions_leaves_out_the_kept_types(store, factory):
    rec = _known_file(store)
    registry = _registry(
        server_config("plex", ServerType.PLEX, markers=_plex_markers(enabled=True, redetect="keep_plex"))
    )
    registry.get("plex").get_markers.return_value = _plex_rows(PLEX_INTRO)
    _published(store, rec, "plex", "rk-1", [], basis_for=[INTRO, CREDITS], status="waiting", kept={T.INTRO})
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")
    assert (row["plan"], row["plan_reason"]) == ("waiting", "versions don't agree yet; keeping Plex's intro")


@pytest.mark.parametrize(
    ("stype", "known_item", "versions", "count"),
    [
        (ServerType.PLEX, True, 1, 1),
        (ServerType.PLEX, True, 2, 2),
        (ServerType.PLEX, True, None, None),  # Plex didn't answer
        (ServerType.PLEX, False, 2, None),  # no item: nothing to ask
        (ServerType.JELLYFIN, True, 2, None),  # one item per version: never asked
    ],
    ids=["plex-one", "plex-two", "plex-unreadable", "plex-no-item", "jellyfin"],
)
def test_plex_row_carries_the_items_version_count(store, factory, stype, known_item, versions, count):
    # Versions, not parts: a stacked file or an optimized copy isn't another version (PlexServer.get_version_count).
    _known_file(store)
    sid = stype.value
    registry = _registry(server_config(sid, stype))
    server = registry.get(sid)
    if stype is ServerType.PLEX:
        server.get_version_count.return_value = versions
    if not known_item:
        server.resolve_remote_path_to_item_id.return_value = None
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), sid)
    assert row["version_count"] == count
    if stype is not ServerType.PLEX:
        return  # only Plex's class can be asked for versions or parts
    if known_item:
        server.get_version_count.assert_called_once_with(f"item-{sid}")
    else:
        server.get_version_count.assert_not_called()
    server.get_part_durations.assert_not_called()


def test_capability_check_that_raises_reads_as_unknown_in_the_inspector(store, monkeypatch):
    fake = _PublisherFactory(raises=RuntimeError("x"))
    monkeypatch.setattr(inspect, "publisher_for", fake)
    registry = _registry(server_config("plex", ServerType.PLEX))
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")
    assert (row["capability_state"], row["error"]) == ("unknown", None)
    inspect.item_payload(PATH, registry=registry, store=store)
    assert len(fake.calls) == 2  # a failed check isn't cached


def test_published_comes_from_the_item_row_when_the_item_is_known(store, factory):
    # Another version's publish left only the intro on the shared Plex item after this file wrote both, then that
    # version's next write failed (Plex busy). This file's own row still says what happened to this file.
    rec = _known_file(store)
    store.set_publish_state(
        rec.id, "plex", item_id="rk-1", markers=[INTRO, CREDITS], status="written", message="2 marker(s)"
    )
    store.set_item_publish_state("plex", "rk-1", [INTRO, CREDITS], "written")
    store.set_item_publish_state("plex", "rk-1", [INTRO], "failed")
    registry = _registry(server_config("plex", ServerType.PLEX))
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")
    assert row["published"] == [{"type": "intro", "start_ms": 11_000, "end_ms": 37_000}]
    assert (row["publish_status"], row["publish_message"]) == ("written", "2 marker(s)")
    assert row["item_status"] == "failed"


def test_published_falls_back_to_the_file_state_without_an_item_row(store, factory):
    rec = _known_file(store)
    store.set_publish_state(
        rec.id, "plex", item_id=None, markers=[INTRO], status="waiting", message="Not in this server's library yet"
    )
    registry = _registry(server_config("plex", ServerType.PLEX))
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")
    assert row["published"] == [{"type": "intro", "start_ms": 11_000, "end_ms": 37_000}]
    assert (row["publish_status"], row["publish_message"]) == ("waiting", "Not in this server's library yet")
    assert row["item_status"] is None
    registry.get("plex").resolve_remote_path_to_item_id.assert_called_once_with(PATH, library_ids=["1"])


@pytest.mark.parametrize(
    ("stype", "waits"), [(ServerType.PLEX, True), (ServerType.EMBY, False), (ServerType.JELLYFIN, False)]
)
def test_only_plex_waits_for_its_versions_to_agree(store, factory, stype, waits):
    # Plex shows one marker set per item; Emby and Jellyfin versions are items with their own.
    rec = _known_file(store)
    sid = stype.value
    _published(store, rec, sid, "rk-1", [INTRO], basis_for=[INTRO, CREDITS], status="waiting", message="Waiting")
    registry = _registry(server_config(sid, stype))
    registry.get(sid).resolve_remote_path_to_item_id.return_value = "rk-1"
    _shows(registry, sid, stype, INTRO)
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), sid)
    assert (row["plan"], row["plan_reason"]) == (
        ("waiting", "versions don't agree yet") if waits else ("will_replace", "")
    )


def test_plex_decision_changed_since_publish_is_not_waiting(store, factory):
    # Credits were decided after the last publish: the next run adds them, it doesn't wait.
    rec = _known_file(store)
    _published(store, rec, "plex", "rk-1", [INTRO], basis_for=[INTRO])
    registry = _registry(server_config("plex", ServerType.PLEX))
    registry.get("plex").get_markers.return_value = _plex_rows(INTRO)
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")
    assert row["plan"] == "will_replace"
    assert row["plan_reason"] == ""


@pytest.mark.parametrize(("ours", "plan"), [([INTRO], "will_remove"), ([], "nothing_to_publish")])
def test_nothing_decided_removes_what_is_ours(store, factory, ours, plan):
    rec = _known_file(store, {t: _none(t) for t in MarkerType})
    if ours:
        _published(store, rec, "plex", "rk-1", ours)
    registry = _registry(server_config("plex", ServerType.PLEX))
    registry.get("plex").get_markers.return_value = _plex_rows(*ours)
    assert _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")["plan"] == plan


@pytest.mark.parametrize(
    ("shown", "plan"),
    [
        ([INTRO, CREDITS, Marker(T.INTRO, 1_000, 9_000, ())], "up_to_date"),
        ([INTRO, CREDITS, Marker(T.CREDITS, 1_000_000, 1_100_000, ())], "up_to_date"),
        ([Marker(T.INTRO, 1_000, 9_000, ()), CREDITS], "will_replace"),  # ours isn't served: the job sends it
        ([CREDITS], "will_replace"),
    ],
    ids=["other-intro", "other-credits", "only-others-intro", "intro-missing"],
)
def test_jellyfin_another_providers_segment_beside_ours_is_up_to_date(store, factory, shown, plan):
    # Jellyfin serves every provider's segments side by side; the job reads ours as shown (compare_shown).
    rec = _known_file(store)
    _published(store, rec, "jf", "jf-item", [INTRO, CREDITS], basis_for=[INTRO, CREDITS])
    registry = _registry(server_config("jf", ServerType.JELLYFIN))
    registry.get("jf").get_media_segments.return_value = _jf_rows(*shown)
    assert _row(inspect.item_payload(PATH, registry=registry, store=store), "jf")["plan"] == plan


@pytest.mark.parametrize(
    ("current", "plan"),
    [
        # ends inside the file compare within 1 s; credits that run to the end match anything within 2 s of it
        ([Marker(T.INTRO, 11_900, 37_900, ()), Marker(T.CREDITS, 1_290_500, DURATION - 1_500, ())], "up_to_date"),
        # Jellyfin serves credits that stop 20 s before the end: not what this app sent (lab: a rescan's segments)
        ([Marker(T.INTRO, 11_900, 37_900, ()), Marker(T.CREDITS, 1_290_500, 1_300_000, ())], "will_replace"),
        ([Marker(T.INTRO, 12_100, 37_000, ()), CREDITS], "will_replace"),
        ([Marker(T.INTRO, 11_000, 38_100, ()), CREDITS], "will_replace"),
        ([INTRO], "will_replace"),
    ],
)
def test_comparison_tolerance(store, factory, current, plan):
    _known_file(store)
    registry = _registry(server_config("jf", ServerType.JELLYFIN))
    registry.get("jf").get_media_segments.return_value = _jf_rows(*current)
    assert _row(inspect.item_payload(PATH, registry=registry, store=store), "jf")["plan"] == plan


@pytest.mark.parametrize(
    ("setup", "plan"),
    [
        ("off", "not_enabled"),
        ("nothing_decided", "nothing_to_publish"),
        ("ours_left", "will_remove"),
        ("versions_waiting", "waiting"),
        ("decided", "unknown"),
    ],
)
def test_plans_that_do_not_need_the_live_read_survive_a_failed_read(store, factory, setup, plan):
    none = {t: _none(t) for t in MarkerType}
    rec = _known_file(store, none if setup in ("nothing_decided", "ours_left") else None)
    markers = {"enabled": False, "library_ids": None} if setup == "off" else None
    if setup == "ours_left":
        _published(store, rec, "plex", "rk-1", [INTRO])
    if setup == "versions_waiting":
        _published(store, rec, "plex", "rk-1", [INTRO], basis_for=[INTRO, CREDITS])
    registry = _registry(server_config("plex", ServerType.PLEX, markers=markers))
    registry.get("plex").get_markers.return_value = None
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")
    assert row["current"] is None
    assert row["plan"] == plan


# --------------------------------------------------------------------------- one failing server


class _Boom(RuntimeError):
    pass


_SECRET_IN_ERROR = f"token=abc123 path={PATH}"


@pytest.mark.parametrize("failure", ["get_publish_state", "get_item_publish_state", "get_publish_basis", "load_server"])
def test_one_failing_server_gives_a_degraded_row(store, factory, monkeypatch, failure):
    rec = _known_file(store)
    _published(store, rec, "plex", "rk-1", [INTRO, CREDITS], basis_for=[INTRO, CREDITS])
    _published(store, rec, "jf", "jf-item", [INTRO, CREDITS], basis_for=[INTRO, CREDITS])
    if failure == "load_server":
        real = inspect.load_server

        def load_server(raw, server_type):
            if server_type == "plex":
                raise _Boom(_SECRET_IN_ERROR)
            return real(raw, server_type)

        monkeypatch.setattr(inspect, "load_server", load_server)
    else:
        real = getattr(store, failure)

        def failing(*args):
            if "plex" in args:
                raise _Boom(_SECRET_IN_ERROR)
            return real(*args)

        monkeypatch.setattr(store, failure, failing)
    registry = _registry(server_config("plex", ServerType.PLEX), server_config("jf", ServerType.JELLYFIN))
    registry.get("plex").get_markers.return_value = _plex_rows(INTRO, CREDITS)
    registry.get("jf").get_media_segments.return_value = _jf_rows(INTRO, CREDITS)

    payload = inspect.item_payload(PATH, registry=registry, store=store)

    assert payload["known"] is True and payload["decisions"]["intro"]["status"] == "decided"
    assert _row(payload, "plex") == {
        "server_id": "plex",
        "server_name": "PLEX",
        "server_type": "plex",
        "markers_enabled": False,
        "capability_state": "unknown",
        "can_show": ["intro", "credits"],
        "current": None,
        "duration_ms": None,
        "keeps_server_markers": False,
        "published": [],
        "publish_status": None,
        "publish_message": "",
        "item_status": None,
        "plan": "unknown",
        "plan_reason": "",
        "version_count": None,
        "error": "Couldn't read this server's Intro & Credits state (_Boom)",
    }
    jf = _row(payload, "jf")
    assert (jf["plan"], jf["capability_state"], jf["error"]) == ("up_to_date", "ready", None)
    assert [r["server_id"] for r in payload["servers"]] == ["plex", "jf"]


# --------------------------------------------------------------------------- what a server shows, for any file

PLEX_OWN_INTRO = Marker(T.INTRO, 41_000, 72_000, ())
PLEX_OWN_CREDITS = Marker(T.CREDITS, 2_508_000, 2_590_000, ())


def _shows(registry, sid, stype, *markers):
    server = registry.get(sid)
    if stype is ServerType.PLEX:
        server.get_markers.return_value = _plex_rows(*markers, final_credits=False)
    elif stype is ServerType.JELLYFIN:
        server.get_media_segments.return_value = _jf_rows(*markers)
    else:
        server.get_chapter_markers.return_value = _emby_rows(*markers)
    return server


@pytest.mark.parametrize(
    ("stype", "answer", "expected"),
    [
        (ServerType.PLEX, [2_640_000], 2_640_000),
        (ServerType.PLEX, [2_640_000, 2_641_500], 2_641_500),  # two versions of one cut: the longer
        (ServerType.PLEX, [2_640_000, 3_900_000], None),  # different cuts: which one is this file isn't known
        (ServerType.PLEX, [None], None),
        (ServerType.PLEX, [], None),
        (ServerType.PLEX, None, None),  # Plex didn't answer
        (ServerType.PLEX, RuntimeError("down"), None),
        (ServerType.JELLYFIN, 2_640_000, 2_640_000),
        (ServerType.JELLYFIN, None, None),
        (ServerType.EMBY, 2_640_000, 2_640_000),
        (ServerType.EMBY, RuntimeError("down"), None),
    ],
    ids=[
        "plex-one",
        "plex-same-cut",
        "plex-other-cut",
        "plex-part-without-length",
        "plex-no-parts",
        "plex-unanswered",
        "plex-raises",
        "jellyfin",
        "jellyfin-unanswered",
        "emby",
        "emby-raises",
    ],
)
def test_unchecked_file_reads_the_servers_length_for_its_markers(store, factory, stype, answer, expected):
    sid = stype.value
    registry = _registry(server_config(sid, stype))
    server = _shows(registry, sid, stype, PLEX_OWN_INTRO)
    reader = server.get_part_durations if stype is ServerType.PLEX else server.get_runtime_ms
    if isinstance(answer, Exception):
        reader.side_effect = answer
    else:
        reader.return_value = answer

    row = _row(inspect.item_payload(PATH, registry=registry, store=store), sid)

    assert row["duration_ms"] == expected
    reader.assert_called_once_with(f"item-{sid}")
    # Still shown, whatever the length read said.
    assert [(c["type"], c["start_ms"]) for c in row["current"]] == [("intro", 41_000)]


@pytest.mark.parametrize("stype", [ServerType.PLEX, ServerType.JELLYFIN, ServerType.EMBY])
@pytest.mark.parametrize("case", ["checked-file-has-its-own-length", "server-shows-nothing", "server-unreadable"])
def test_the_servers_length_is_read_only_to_draw_an_unchecked_files_markers(store, factory, stype, case):
    sid = stype.value
    registry = _registry(server_config(sid, stype))
    server = registry.get(sid)
    if case == "checked-file-has-its-own-length":
        _known_file(store)
        _shows(registry, sid, stype, PLEX_OWN_INTRO)
    elif case == "server-unreadable":
        reader = {ServerType.PLEX: "get_markers", ServerType.JELLYFIN: "get_media_segments"}.get(
            stype, "get_chapter_markers"
        )
        getattr(server, reader).return_value = None

    row = _row(inspect.item_payload(PATH, registry=registry, store=store), sid)

    assert row["duration_ms"] is None
    if stype is ServerType.PLEX:
        server.get_part_durations.assert_not_called()
    else:
        server.get_runtime_ms.assert_not_called()


def test_unchecked_plex_file_flags_markers_made_for_an_earlier_file(store, factory):
    registry = _registry(server_config("plex", ServerType.PLEX))
    server = _shows(registry, "plex", ServerType.PLEX, PLEX_OWN_INTRO, PLEX_OWN_CREDITS)
    server.get_part_durations.return_value = [2_640_000]
    factory.stale = frozenset({T.CREDITS})

    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")

    assert row["current"] == [
        {"type": "intro", "start_ms": 41_000, "end_ms": 72_000, "ours": False, "stale": False},
        {"type": "credits", "start_ms": 2_508_000, "end_ms": 2_590_000, "ours": False, "stale": True},
    ]
    assert row["duration_ms"] == 2_640_000
    # Asked once, of the item shown, through a publisher that waits briefly and skips the Edit tab's extra request.
    assert factory.stale_asks() == [
        ("plex", {"ui_details": False, "db_timeout_s": inspect.UI_STALE_WAIT_S}, [("item-plex",)])
    ]


@pytest.mark.parametrize(
    "answer",
    [None, frozenset(), RuntimeError("database is locked")],
    ids=["cant-tell", "none-stale", "raises"],
)
def test_a_stale_check_that_cant_tell_shows_the_markers_unflagged(store, factory, answer):
    registry = _registry(server_config("plex", ServerType.PLEX))
    _shows(registry, "plex", ServerType.PLEX, PLEX_OWN_INTRO, PLEX_OWN_CREDITS)
    factory.stale = answer

    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")

    assert [(c["type"], c["stale"]) for c in row["current"]] == [("intro", False), ("credits", False)]
    assert row["plan"] == "nothing_to_publish"
    assert len(factory.stale_asks()) == 1


@pytest.mark.parametrize(
    ("state", "stype"),
    [
        (Capability.NEEDS_CONFIRMATION, ServerType.PLEX),  # its database may not be read at all yet
        (Capability.UNREACHABLE, ServerType.PLEX),  # would only fail, and slowly
        (Capability.READY, ServerType.JELLYFIN),  # only Plex keeps an item's markers across a file replacement
        (Capability.READY, ServerType.EMBY),
    ],
    ids=["plex-unconfirmed", "plex-unreachable", "jellyfin", "emby"],
)
def test_only_a_ready_plex_is_asked_which_markers_were_made_for_an_earlier_file(store, factory, state, stype):
    sid = stype.value
    registry = _registry(server_config(sid, stype))
    _shows(registry, sid, stype, PLEX_OWN_INTRO)
    factory.reports[stype] = CapabilityReport(state, "")
    factory.stale = frozenset({T.INTRO})

    row = _row(inspect.item_payload(PATH, registry=registry, store=store), sid)

    assert [(c["type"], c["ours"], c["stale"]) for c in row["current"]] == [("intro", False, False)]
    assert factory.stale_asks() == []


def test_a_file_whose_library_is_off_is_never_asked_about(store, factory):
    # A job never reads Plex's database for a file in a library Intro & Credits is off for; the page doesn't either.
    markers = {"enabled": True, "library_ids": ["99"], "plex": {"db_write_confirmed_at": CONFIRMED}}
    registry = _registry(server_config("plex", ServerType.PLEX, markers=markers))
    _shows(registry, "plex", ServerType.PLEX, PLEX_OWN_INTRO)
    factory.stale = frozenset({T.INTRO})

    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")

    assert row["plan"] == "not_enabled"
    assert [(c["type"], c["stale"]) for c in row["current"]] == [("intro", False)]
    assert factory.stale_asks() == []


def test_a_stale_check_that_hangs_costs_the_page_only_its_wait(store, factory, monkeypatch):
    # A Plex marker agent that accepts the request and never answers: the page gives up at UI_STALE_WAIT_S.
    monkeypatch.setattr(inspect, "UI_STALE_WAIT_S", 0.2)
    release = threading.Event()
    registry = _registry(server_config("plex", ServerType.PLEX))
    _shows(registry, "plex", ServerType.PLEX, PLEX_OWN_INTRO)

    def hangs(item_id):
        release.wait(10)
        return frozenset({T.INTRO})

    factory.stale = frozenset({T.INTRO})
    real_call = factory.__call__

    def with_hanging_read(server, config, **kwargs):
        pub = real_call(server, config, **kwargs)
        pub.types_not_made_for_file.side_effect = hangs
        return pub

    monkeypatch.setattr(inspect, "publisher_for", with_hanging_read)
    start = time.monotonic()
    try:
        row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")
        elapsed = time.monotonic() - start
    finally:
        release.set()

    assert elapsed < 1.5, elapsed
    assert [(c["type"], c["stale"]) for c in row["current"]] == [("intro", False)]


def test_unchecked_file_labels_ours_left_on_its_item_by_another_version(store, factory):
    # Plex shows one set per item: another version's file published our intro to this item before this file was seen.
    store.set_item_publish_state("plex", "item-plex", [INTRO], "written")
    registry = _registry(server_config("plex", ServerType.PLEX))
    _shows(registry, "plex", ServerType.PLEX, INTRO, PLEX_OWN_CREDITS)
    factory.stale = frozenset({T.INTRO, T.CREDITS})

    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")

    # Ours is never called stale: the label is about Plex's own markers. Plex's own credits are asked about.
    assert row["current"] == [
        {"type": "intro", "start_ms": 11_000, "end_ms": 37_000, "ours": True, "stale": False},
        {"type": "credits", "start_ms": 2_508_000, "end_ms": 2_590_000, "ours": False, "stale": True},
    ]
    assert row["published"] == [{"type": "intro", "start_ms": 11_000, "end_ms": 37_000}]


@pytest.mark.parametrize(
    ("stype", "markers", "keeps"),
    [
        (ServerType.PLEX, {"enabled": True, "plex": {"db_write_confirmed_at": CONFIRMED}}, False),
        (
            ServerType.PLEX,
            {"enabled": True, "plex": {"db_write_confirmed_at": CONFIRMED, "on_plex_redetect": "keep_plex"}},
            True,
        ),
        (ServerType.EMBY, {"enabled": True, "emby": {"on_emby_redetect": "restore"}}, False),
        (ServerType.EMBY, {"enabled": True, "emby": {"on_emby_redetect": "keep_emby"}}, True),
        (ServerType.JELLYFIN, {"enabled": True}, False),  # Jellyfin has no such setting
    ],
    ids=["plex-use-ours", "plex-keep", "emby-use-ours", "emby-keep", "jellyfin"],
)
def test_row_says_whether_the_server_keeps_its_own_markers(store, factory, stype, markers, keeps):
    sid = stype.value
    registry = _registry(server_config(sid, stype, markers={"library_ids": None, **markers}))
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), sid)
    assert row["keeps_server_markers"] is keeps


# --------------------------------------------------------------------------- an older answer nothing reads again

CREDITS_TEXT = Marker(T.CREDITS, 1_290_000, DURATION, ("credits_text",))
SEASON_INTRO = Marker(T.INTRO, 11_000, 37_000, ("season_audio",))
KEPT_REASON = "kept Plex's own marker"
OLDER, CURRENT = "older", "current"


def _answer_version(key, age):
    now = next(a for a in answer_versions() if a.key == key).version
    return now - 1 if age == OLDER else now


def _file_decided_by_a_file_detector(
    store, marker=CREDITS_TEXT, *, age=OLDER, kept=frozenset({T.CREDITS}), server="plex", version=None
):
    """A file whose marker rests on a file detector's answer, last published with Plex's own markers kept."""
    other = T.INTRO if marker.type is T.CREDITS else T.CREDITS
    rec = _known_file(store, {marker.type: _decided(marker), other: _none(other)})
    source = Source(marker.decided_by[-1])
    if source in (Source.CREDITS_TEXT, Source.SEASON_AUDIO):
        stored = version if version is not None else _answer_version(source.value, age)
        answer = Candidate(marker.type, marker.start_ms, marker.end_ms, source)
        store.replace_evidence(rec.id, source, [answer], version=stored)
    _published(store, rec, server, "rk-1", [], basis_for=[marker], message="Keeping Plex's credits", kept=kept)
    return rec


def _keeping_plex(redetect="keep_plex"):
    registry = _registry(server_config("plex", ServerType.PLEX, markers=_plex_markers(enabled=True, redetect=redetect)))
    registry.get("plex").get_markers.return_value = _plex_rows(PLEX_INTRO, PLEX_CREDITS, final_credits=False)
    return registry


def _left_to_plex(payload, mtype=T.CREDITS):
    decision = payload["decisions"][mtype.value]
    return (decision["status"], decision["reason"], decision["markers"]) == ("disabled", KEPT_REASON, [])


@pytest.mark.parametrize(
    ("age", "redetect", "kept", "left"),
    [
        # Production: "3 Women", "99 Homes" and nine more showed a credits start "saved 2026-09-22" from credit text
        # v3 as today's answer. No run reads the file for a type every server keeps its own of, so nothing refreshes it.
        (OLDER, "keep_plex", {T.CREDITS}, True),
        (CURRENT, "keep_plex", {T.CREDITS}, False),  # today's detector's answer: decided, and Plex keeps its own
        (OLDER, "restore", {T.CREDITS}, False),  # switched to "Use ours": the next run reads the file and sends ours
        (CURRENT, "restore", {T.CREDITS}, False),
        (OLDER, "keep_plex", None, False),  # Plex kept nothing of that type: ours is (or will be) shown
        (CURRENT, "keep_plex", None, False),
        (OLDER, "restore", None, False),
        (CURRENT, "restore", None, False),
    ],
    ids=[
        "older-keeps-kept",
        "current-keeps-kept",
        "older-ours-kept",
        "current-ours-kept",
        "older-keeps-shown",
        "current-keeps-shown",
        "older-ours-shown",
        "current-ours-shown",
    ],
)
def test_an_older_answer_no_run_reads_again_reads_as_left_to_the_server(store, factory, age, redetect, kept, left):
    rec = _file_decided_by_a_file_detector(store, age=age, kept=kept)
    payload = inspect.item_payload(PATH, registry=_keeping_plex(redetect), store=store)
    assert _left_to_plex(payload) is left
    if not left:
        assert payload["decisions"]["credits"]["status"] == "decided"
        assert payload["decisions"]["credits"]["markers"][0]["start_ms"] == CREDITS_TEXT.start_ms
    # Only how the page reads it: the stored decision, its marker and the answer are what a publish goes on using.
    assert store.get_decisions(rec.id)[T.CREDITS].status is DecisionStatus.DECIDED
    assert store.get_markers(rec.id)[T.CREDITS][0].start_ms == CREDITS_TEXT.start_ms
    assert [e["source"] for e in payload["evidence"] if e["type"] == "credits"] == ["credits_text"]


@pytest.mark.parametrize("use_ours", [False, True], ids=["off", "on"])
def test_use_ours_is_in_the_payload_and_stops_the_kept_reading(store, factory, use_ours):
    rec = _file_decided_by_a_file_detector(store, age=OLDER, kept={T.CREDITS})
    store.set_use_ours(rec.id, use_ours)

    payload = inspect.item_payload(PATH, registry=_keeping_plex("keep_plex"), store=store)

    assert payload["use_ours"] is use_ours
    assert _left_to_plex(payload) is not use_ours
    row = _row(payload, "plex")
    assert row["plan"] == ("will_replace" if use_ours else "keeps_plex")
    assert row["plan_reason"] == ("" if use_ours else "Keeping Plex's credits")


def test_the_payload_carries_the_limits_the_page_enforces_and_names(store, factory):
    payload = inspect.item_payload(PATH, registry=_keeping_plex("keep_plex"), store=store)

    assert payload["max_credits_sections"] == 8
    assert payload["share_max_ms"] == {"intro": 300_000, "recap": 1_200_000, "credits": 1_800_000, "preview": 1_800_000}


def test_a_file_markers_db_doesnt_know_has_no_use_ours(store, factory):
    payload = inspect.item_payload(PATH, registry=_keeping_plex("keep_plex"), store=store)
    assert payload["use_ours"] is False


def test_a_file_left_to_the_server_reads_exactly_like_one_stored_that_way(store, factory, tmp_path):
    _file_decided_by_a_file_detector(store)
    stale = inspect.item_payload(PATH, registry=_keeping_plex(), store=store)
    peer_store = MarkerStore(str(tmp_path / "peer.db"), clock=lambda: datetime(2026, 9, 14, tzinfo=UTC))
    try:
        kept = TypeDecision(T.CREDITS, DecisionStatus.DISABLED, (), None, KEPT_REASON)
        rec = _known_file(peer_store, {T.CREDITS: kept, T.INTRO: _none(T.INTRO)})
        _published(peer_store, rec, "plex", "rk-1", [], basis_for=[], message="Keeping Plex's credits")
        peer = inspect.item_payload(PATH, registry=_keeping_plex(), store=peer_store)
    finally:
        peer_store.close()
    assert stale["decisions"] == peer["decisions"]
    row, peer_row = _row(stale, "plex"), _row(peer, "plex")
    assert (row["plan"], row["plan_reason"]) == (peer_row["plan"], peer_row["plan_reason"])
    assert (row["plan"], row["plan_reason"]) == ("keeps_plex", "Keeping Plex's credits")
    assert row["published"] == peer_row["published"] == []


@pytest.mark.parametrize(
    ("shown", "left", "plan"),
    [
        ((PLEX_INTRO, PLEX_CREDITS), True, "keeps_plex"),
        # Plex lost its own credits since that publish: the next job sends ours, so it reads as before the rule.
        ((PLEX_INTRO,), False, "will_add"),
        ((), False, "will_add"),
        (None, False, "unknown"),  # Plex can't be read: nothing says its marker is still there
    ],
    ids=["still-shown", "another-type-shown", "nothing-shown", "unreadable"],
)
def test_only_a_type_the_server_still_shows_reads_as_left_to_it(store, factory, shown, left, plan):
    rec = _file_decided_by_a_file_detector(store)
    registry = _keeping_plex()
    registry.get("plex").get_markers.return_value = None if shown is None else _plex_rows(*shown, final_credits=False)
    payload = inspect.item_payload(PATH, registry=registry, store=store)
    assert _left_to_plex(payload) is left
    assert _row(payload, "plex")["plan"] == plan
    if not left:
        assert payload["decisions"]["credits"]["status"] == "decided"
        assert payload["decisions"]["credits"]["markers"][0]["start_ms"] == CREDITS_TEXT.start_ms
    assert store.get_markers(rec.id)[T.CREDITS][0].start_ms == CREDITS_TEXT.start_ms


def test_season_audios_older_answer_for_a_kept_intro_reads_as_left_to_the_server_too(store, factory):
    _file_decided_by_a_file_detector(store, SEASON_INTRO, kept={T.INTRO})
    assert _left_to_plex(inspect.item_payload(PATH, registry=_keeping_plex(), store=store), T.INTRO)


def test_a_window_the_user_chose_is_not_an_older_credit_text_answer(store, factory):
    # Stored as the version plus the window's seconds above the step (``credits_answer_version``).
    chosen = _answer_version("credits_text", CURRENT) + 600 * 1000
    _file_decided_by_a_file_detector(store, version=chosen)
    assert not _left_to_plex(inspect.item_payload(PATH, registry=_keeping_plex(), store=store))


@pytest.mark.parametrize(
    "decided_by",
    [("chapters",), ("skipdb", "introdb")],
    ids=["chapters", "online"],
)
def test_a_marker_that_doesnt_rest_on_the_older_answer_stays_decided(store, factory, decided_by):
    # Credit text's older answer is stored, but the marker was decided without it: every run still asks those sources.
    marker = Marker(T.CREDITS, 1_290_000, DURATION, decided_by)
    rec = _file_decided_by_a_file_detector(store, marker)
    answer = Candidate(T.CREDITS, 1_290_000, DURATION, Source.CREDITS_TEXT)
    store.replace_evidence(rec.id, Source.CREDITS_TEXT, [answer], version=_answer_version("credits_text", OLDER))
    assert not _left_to_plex(inspect.item_payload(PATH, registry=_keeping_plex(), store=store))


def test_a_marker_the_user_locked_stays_theirs(store, factory):
    rec = _file_decided_by_a_file_detector(store)
    lock_marker(store, rec.id, (Marker(T.CREDITS, 1_290_000, DURATION, ("credits_text",), locked=True),))
    payload = inspect.item_payload(PATH, registry=_keeping_plex(), store=store)
    assert payload["decisions"]["credits"]["markers"][0]["locked"] is True


@pytest.mark.parametrize(
    ("second", "left"),
    [
        ({"enabled": True, "library_ids": None}, False),  # Jellyfin gets ours: the next run reads the file for it
        ({"enabled": False, "library_ids": None}, True),  # Intro & Credits is off there: nothing goes to it
        ({"enabled": True, "library_ids": ["other"]}, True),  # the file's library isn't selected there
    ],
    ids=["second-server-shows-ours", "second-server-off", "second-server-library-off"],
)
def test_every_server_the_markers_go_to_has_to_keep_its_own(store, factory, second, left):
    _file_decided_by_a_file_detector(store)
    registry = _registry(
        server_config("plex", ServerType.PLEX, markers=_plex_markers(enabled=True, redetect="keep_plex")),
        server_config("jf", ServerType.JELLYFIN, markers=second),
    )
    registry.get("plex").get_markers.return_value = _plex_rows(PLEX_CREDITS, final_credits=False)
    assert _left_to_plex(inspect.item_payload(PATH, registry=registry, store=store)) is left


def test_emby_keeping_its_own_names_emby(store, factory):
    _file_decided_by_a_file_detector(store, server="emby")
    markers = {"enabled": True, "library_ids": None, "emby": {"on_emby_redetect": "keep_emby"}}
    registry = _registry(server_config("emby", ServerType.EMBY, markers=markers))
    registry.get("emby").get_chapter_markers.return_value = _emby_rows(PLEX_CREDITS)
    decision = inspect.item_payload(PATH, registry=registry, store=store)["decisions"]["credits"]
    assert (decision["status"], decision["reason"], decision["markers"]) == ("disabled", "kept Emby's own marker", [])


def test_a_file_never_published_keeps_its_decision(store, factory):
    rec = _known_file(store, {T.CREDITS: _decided(CREDITS_TEXT), T.INTRO: _none(T.INTRO)})
    answer = Candidate(T.CREDITS, 1_290_000, DURATION, Source.CREDITS_TEXT)
    store.replace_evidence(rec.id, Source.CREDITS_TEXT, [answer], version=_answer_version("credits_text", OLDER))
    assert not _left_to_plex(inspect.item_payload(PATH, registry=_keeping_plex(), store=store))


def test_a_waiting_plex_item_is_still_read_from_the_stored_decision(store, factory):
    # Another type waits for the item's other versions: that is told from the publish basis of every stored marker,
    # the one left to Plex included.
    intro = Marker(T.INTRO, 11_000, 37_000, ("chapters",))
    rec = _known_file(store, {T.INTRO: _decided(intro), T.CREDITS: _decided(CREDITS_TEXT)})
    answer = Candidate(T.CREDITS, 1_290_000, DURATION, Source.CREDITS_TEXT)
    store.replace_evidence(rec.id, Source.CREDITS_TEXT, [answer], version=_answer_version("credits_text", OLDER))
    _published(store, rec, "plex", "rk-1", [], basis_for=[intro, CREDITS_TEXT], kept={T.CREDITS})
    payload = inspect.item_payload(PATH, registry=_keeping_plex(), store=store)
    assert _left_to_plex(payload)
    assert _row(payload, "plex")["plan"] == "waiting"


# --------------------------------------------------------------------------- capability cache


@pytest.fixture
def clock(monkeypatch):
    now = [1_000.0]
    monkeypatch.setattr(inspect, "_CAPABILITY_CACHE", inspect.CapabilityCache(ttl_s=60.0, clock=lambda: now[0]))
    return now


def test_status_capability_is_reused_for_60_seconds(factory, clock):
    cfg = server_config("jf", ServerType.JELLYFIN)
    server = MagicMock()
    first = inspect.server_status_payload(server, cfg)["capability"]
    clock[0] += 59.9
    assert inspect.server_status_payload(server, cfg)["capability"] == first
    assert len(factory.calls) == 1
    clock[0] += 0.2
    inspect.server_status_payload(server, cfg)
    assert len(factory.calls) == 2


def test_cached_capability_is_a_copy(factory, clock):
    cfg = server_config("plex", ServerType.PLEX)
    factory.reports[ServerType.PLEX] = CapabilityReport(
        Capability.READY, "ok", {"plex_version": "1", "plex_pass": True}
    )
    for _ in range(2):  # a miss, then a hit: neither answer may change what the cache holds
        inspect.server_status_payload(MagicMock(), cfg)["capability"]["details"]["plex_version"] = "changed"
    assert inspect.server_status_payload(MagicMock(), cfg)["capability"]["details"]["plex_version"] == "1"
    assert len(factory.calls) == 1


def test_saved_server_settings_miss_the_cache(factory, clock):
    cfg = server_config("plex", ServerType.PLEX, markers=_plex_markers(enabled=False))
    inspect.server_status_payload(MagicMock(), cfg)
    saved = server_config("plex", ServerType.PLEX, markers=_plex_markers(enabled=True))
    inspect.server_status_payload(MagicMock(), saved)
    moved = server_config("plex", ServerType.PLEX, markers=_plex_markers(enabled=True))
    moved.output["plex_config_folder"] = "/elsewhere"
    inspect.server_status_payload(MagicMock(), moved)
    assert len(factory.calls) == 3
    inspect.server_status_payload(MagicMock(), moved)
    assert len(factory.calls) == 3


def test_cache_is_per_server_and_separate_for_status_and_inspector(store, factory, clock):
    plex, jf = server_config("plex", ServerType.PLEX), server_config("jf", ServerType.JELLYFIN)
    registry = _registry(plex, jf)
    inspect.item_payload(PATH, registry=registry, store=store)
    inspect.item_payload(PATH, registry=registry, store=store)
    assert [c["config"].id for c in factory.calls] == ["plex", "jf"]
    # The Edit tab checks as if on, the Inspector with the stored settings: never each other's answer.
    inspect.server_status_payload(registry.get("plex"), plex)
    assert [(c["config"].id, "settings" in c) for c in factory.calls] == [
        ("plex", False),
        ("jf", False),
        ("plex", True),
    ]
    clock[0] += 61
    inspect.item_payload(PATH, registry=registry, store=store)
    assert len(factory.calls) == 5


def test_concurrent_requests_check_a_server_once(monkeypatch, clock):
    calls = []

    def slow_factory(server, config, **kwargs):
        pub = MagicMock()

        def capability():
            calls.append(config.id)
            time.sleep(0.05)
            return CapabilityReport(Capability.READY, "ok")

        pub.capability.side_effect = capability
        return pub

    monkeypatch.setattr(inspect, "publisher_for", slow_factory)
    cfg = server_config("jf", ServerType.JELLYFIN)
    results = []
    threads = [
        threading.Thread(target=lambda: results.append(inspect.server_status_payload(MagicMock(), cfg)["capability"]))
        for _ in range(5)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert calls == ["jf"]
    assert len(results) == 5 and all(r["state"] == "ready" for r in results)


def test_clear_capability_cache(factory):
    cfg = server_config("jf", ServerType.JELLYFIN)
    inspect.server_status_payload(MagicMock(), cfg)
    inspect.clear_capability_cache()
    inspect.server_status_payload(MagicMock(), cfg)
    assert len(factory.calls) == 2


def test_clear_forgets_entries_and_locks():
    cache = inspect.CapabilityCache(clock=lambda: 0.0)
    configs = [server_config(sid, ServerType.JELLYFIN) for sid in ("a", "b")]
    for cfg in configs:
        cache.get(cfg, "status", lambda: "ready")
    assert set(cache._locks) == {("a", "status"), ("b", "status")}
    cache.clear()
    # The private dict is read because get() can't show that a dropped key's lock is gone too, only leaked memory would.
    assert cache._locks == {}
    assert [cache.get(cfg, "status", lambda: "again") for cfg in configs] == ["again", "again"]


def test_fingerprint_change_computes_that_key_again():
    cache = inspect.CapabilityCache(clock=lambda: 0.0)
    before = server_config("a", ServerType.JELLYFIN, markers={"enabled": False, "library_ids": None})
    after = server_config("a", ServerType.JELLYFIN, markers={"enabled": True, "library_ids": None})
    other = server_config("b", ServerType.JELLYFIN)
    cache.get(before, "status", lambda: "old")
    cache.get(other, "status", lambda: "other")
    assert cache.get(after, "status", lambda: "new") == "new"
    assert cache.get(after, "status", lambda: "unused") == "new"
    assert cache.get(other, "status", lambda: "unused") == "other"  # other keys keep theirs


class TestAUiCheckIsBounded:
    """A Servers-page or Inspector load must not wait a job's lock budget.

    ``capability()`` spends ``plex_db.locks.BUSY_TIMEOUT_S`` twice (the lock probe, then the read-only checks), and a
    not-ready answer is cached only ``NOT_READY_TTL_S``, so an unhealthy Plex re-probed on nearly every load.
    """

    def test_the_edit_tab_check_gives_plex_the_ui_deadline(self, factory):
        inspect.server_status_payload(
            MagicMock(), server_config("plex", ServerType.PLEX, markers=_plex_markers(enabled=True))
        )
        assert factory.calls[0]["db_timeout_s"] == inspect.UI_DB_WAIT_S

    def test_the_inspectors_state_check_gives_plex_the_ui_deadline_too(self, factory):
        cfg = server_config("plex", ServerType.PLEX, markers=_plex_markers(enabled=True))
        inspect._checked_state(MagicMock(), cfg)
        assert factory.calls[0]["db_timeout_s"] == inspect.UI_DB_WAIT_S

    def test_it_is_shorter_than_a_jobs_budget(self):
        from media_preview_generator.plex_db import locks

        assert 0 < inspect.UI_DB_WAIT_S < locks.BUSY_TIMEOUT_S

    def test_a_second_load_is_served_the_stale_answer_rather_than_queueing(self):
        """The queueing this fixes: 8 gunicorn threads all waiting on one slow server's check."""

        now = [0.0]
        cache = inspect.CapabilityCache(ttl_s=60.0, clock=lambda: now[0], lock_wait_s=0.05)
        cfg = server_config("plex", ServerType.PLEX)
        cache.get(cfg, "status", lambda: "ready")
        now[0] = 100.0  # the entry is long past its TTL, so a second caller would normally recompute

        in_check, release = threading.Event(), threading.Event()

        def slow():
            in_check.set()
            release.wait(5)
            return "fresh"

        first = threading.Thread(target=lambda: cache.get(cfg, "status", slow))
        first.start()
        assert in_check.wait(5)
        computed = []

        def second():
            computed.append("ran")
            return "second"

        assert cache.get(cfg, "status", second) == "ready"  # the stale answer, not a queued 30 s wait
        assert computed == [], "a caller that gave up on the lock must not start its own check"
        release.set()
        first.join(5)
        assert cache.get(cfg, "status", lambda: "unused") == "fresh"

    def test_a_check_that_raises_still_releases_the_lock(self):
        """Both call sites let the exception out of ``get``, so a server whose check throws hits this on every
        load. A lost release would wedge that server's key: later callers wait ``lock_wait_s`` and get a stale
        answer, and a server never checked before would block on the retry acquire forever."""
        cache = inspect.CapabilityCache(clock=lambda: 0.0, lock_wait_s=0.05)
        cfg = server_config("plex", ServerType.PLEX)  # unchanged config: the saved-since branch never runs

        def boom():
            raise RuntimeError("Plex is down")

        with pytest.raises(RuntimeError):
            cache.get(cfg, "status", boom)

        # In a thread: a key never checked waits for its lock without a timeout, so a lost release would hang here.
        answers = []
        retry = threading.Thread(target=lambda: answers.append(cache.get(cfg, "status", lambda: "ready")), daemon=True)
        retry.start()
        retry.join(5)
        assert answers == ["ready"]

    def test_a_server_never_checked_still_waits_for_the_check(self):
        """There is nothing stale to serve, so the alternative would be an answer invented out of nothing."""

        cache = inspect.CapabilityCache(clock=lambda: 0.0, lock_wait_s=0.05)
        cfg = server_config("plex", ServerType.PLEX)
        in_check, release = threading.Event(), threading.Event()

        def slow():
            in_check.set()
            release.wait(5)
            return "ready"

        first = threading.Thread(target=lambda: cache.get(cfg, "status", slow))
        first.start()
        assert in_check.wait(5)
        answers = []
        second = threading.Thread(target=lambda: answers.append(cache.get(cfg, "status", lambda: "unused")))
        second.start()
        second.join(0.3)
        assert second.is_alive(), "with nothing cached the second caller has to wait"
        release.set()
        first.join(5)
        second.join(5)
        assert answers == ["ready"]

    def test_a_saved_server_is_checked_again_rather_than_served_its_old_answer(self):
        """The fingerprint is the whole point: the stale answer describes settings the user has just changed."""

        now = [0.0]
        cache = inspect.CapabilityCache(ttl_s=60.0, clock=lambda: now[0], lock_wait_s=0.05)
        before = server_config("plex", ServerType.PLEX, markers={"enabled": False, "library_ids": None})
        after = server_config("plex", ServerType.PLEX, markers={"enabled": True, "library_ids": None})
        cache.get(before, "status", lambda: "old")
        now[0] = 100.0  # past the TTL, so the first caller really runs a check
        in_check, release = threading.Event(), threading.Event()

        def slow():
            in_check.set()
            release.wait(5)
            return "ready"

        first = threading.Thread(target=lambda: cache.get(before, "status", slow))
        first.start()
        assert in_check.wait(5)
        answers = []
        second = threading.Thread(target=lambda: answers.append(cache.get(after, "status", lambda: "new")))
        second.start()
        second.join(0.3)
        assert second.is_alive(), "a saved server must not be served the answer from before the save"
        release.set()
        first.join(5)
        second.join(5)
        assert answers == ["new"]


def test_failed_check_after_a_save_still_evicts_the_old_answer_and_lock():
    cache = inspect.CapabilityCache(clock=lambda: 0.0)
    before = server_config("a", ServerType.JELLYFIN, markers={"enabled": False, "library_ids": None})
    after = server_config("a", ServerType.JELLYFIN, markers={"enabled": True, "library_ids": None})
    cache.get(before, "status", lambda: "old")

    def failing():
        raise RuntimeError("down")

    with pytest.raises(RuntimeError):
        cache.get(after, "status", failing)
    # Saving the old settings back must check again, not revive the answer from before the save.
    assert cache.get(before, "status", lambda: "fresh") == "fresh"


# --------------------------------------------------------------------------- Plex keeps agreeing times

INTRO_KEPT = Marker(T.INTRO, 60_000, 90_000, ("chapters",))
INTRO_DECIDED_LATER = Marker(T.INTRO, 60_000, 91_500, ("chapters", "theintrodb"))


def _intro_only(marker):
    return {
        T.INTRO: _decided(marker),
        T.CREDITS: _none(T.CREDITS),
        T.RECAP: _none(T.RECAP),
        T.PREVIEW: _none(T.PREVIEW),
    }


@pytest.mark.parametrize(
    ("stype", "ours", "decided", "current", "plan"),
    [
        # A two-version Plex item (one version: the cells after the Jellyfin and Emby ones). The Plex publisher keeps
        # what is already ours when the versions agree within 2 s: nothing will change.
        (ServerType.PLEX, [INTRO_KEPT], INTRO_DECIDED_LATER, INTRO_KEPT, "up_to_date"),
        # Plex's own marker isn't ours: it is replaced by the decided times.
        (ServerType.PLEX, [], INTRO_DECIDED_LATER, Marker(T.INTRO, 60_000, 93_000, ()), "will_replace"),
        # Ours no longer agrees with the decision (more than 2 s): it is replaced.
        (ServerType.PLEX, [INTRO_KEPT], Marker(T.INTRO, 60_000, 92_500, ()), INTRO_KEPT, "will_replace"),
        # Ours agrees but Plex shows something else now: compared with the decided times as before.
        (ServerType.PLEX, [INTRO_KEPT], INTRO_DECIDED_LATER, Marker(T.INTRO, 75_000, 110_000, ()), "will_replace"),
        # Plex shows the decided times, but the publisher writes the kept ones back: a write will happen.
        (ServerType.PLEX, [INTRO_KEPT], INTRO_DECIDED_LATER, INTRO_DECIDED_LATER, "will_replace"),
        # Jellyfin and Emby write the decided times whatever they had: no keep rule.
        (ServerType.JELLYFIN, [INTRO_KEPT], INTRO_DECIDED_LATER, INTRO_KEPT, "will_replace"),
        (ServerType.EMBY, [INTRO_KEPT], INTRO_DECIDED_LATER, INTRO_KEPT, "will_replace"),
        # A one-version Plex item has nothing to agree with: the publisher writes what was decided.
        ("plex-one-version", [INTRO_KEPT], INTRO_DECIDED_LATER, INTRO_KEPT, "will_replace"),
        ("plex-one-version", [INTRO_KEPT], INTRO_DECIDED_LATER, INTRO_DECIDED_LATER, "up_to_date"),
    ],
    ids=[
        "plex-kept",
        "plex-own-marker",
        "plex-ours-disagrees",
        "plex-shows-other",
        "plex-shows-decided",
        "jellyfin-no-keep",
        "emby-no-keep",
        "plex-one-version-kept-times-replaced",
        "plex-one-version-shows-decided",
    ],
)
def test_plan_mirrors_the_plex_keep_rule(store, factory, stype, ours, decided, current, plan):
    versions = 1 if stype == "plex-one-version" else 2
    stype = ServerType.PLEX if stype == "plex-one-version" else stype
    rec = _known_file(store, _intro_only(decided))
    sid = {ServerType.PLEX: "plex", ServerType.JELLYFIN: "jf", ServerType.EMBY: "emby"}[stype]
    if ours:
        _published(store, rec, sid, "item-1", ours, basis_for=[decided])
    registry = _registry(server_config(sid, stype))
    if stype is ServerType.PLEX:
        registry.get(sid).get_markers.return_value = _plex_rows(current)
        registry.get(sid).get_version_count.return_value = versions
    elif stype is ServerType.EMBY:
        registry.get(sid).get_chapter_markers.return_value = _emby_rows(current)
    else:
        registry.get(sid).get_media_segments.return_value = _jf_rows(current)
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), sid)
    assert (row["plan"], row["plan_reason"]) == (plan, "")


# --------------------------------------------------------------------------- capability cache: short-lived problems


@pytest.mark.parametrize(
    ("variant", "ready", "problem"),
    [
        (
            "status",
            {"state": "ready", "message": "", "details": {}},
            {"state": "needs_plugin", "message": "", "details": {}},
        ),
        ("inspector", "ready", "unreachable"),
    ],
)
def test_answers_other_than_ready_are_reused_for_5_seconds_only(variant, ready, problem):
    now = [0.0]
    cache = inspect.CapabilityCache(ttl_s=60.0, clock=lambda: now[0])
    cfg, other = server_config("jf", ServerType.JELLYFIN), server_config("jf2", ServerType.JELLYFIN)
    computed = []

    def compute(answer):
        def run():
            computed.append(answer)
            return answer

        return run

    cache.get(cfg, variant, compute(problem))
    cache.get(other, variant, compute(ready))
    now[0] = 4.9
    assert cache.get(cfg, variant, compute(ready)) == problem
    now[0] = 5.1
    assert cache.get(cfg, variant, compute(ready)) == ready  # Jellyfin is back after its restart
    assert cache.get(other, variant, compute(problem)) == ready  # a ready answer still lasts 60 s
    now[0] = 59.0
    assert cache.get(cfg, variant, compute(problem)) == ready
    assert computed == [problem, ready, ready]


def test_a_ready_status_with_a_warning_is_reused_for_5_seconds_only():
    now = [0.0]
    cache = inspect.CapabilityCache(ttl_s=60.0, clock=lambda: now[0])
    cfg = server_config("plex", ServerType.PLEX)
    unchecked = {"state": "ready", "message": "", "details": {"plex_pass": None}, "warning": "Plex Pass unchecked"}
    checked = {"state": "ready", "message": "", "details": {"plex_pass": True}, "warning": ""}
    cache.get(cfg, "status", lambda: unchecked)
    now[0] = 4.9
    assert cache.get(cfg, "status", lambda: checked) == unchecked
    now[0] = 5.1
    assert cache.get(cfg, "status", lambda: checked) == checked  # Plex is back after its restart
    now[0] = 60.0
    assert cache.get(cfg, "status", lambda: unchecked) == checked


def test_forget_capability_drops_one_servers_answers():
    now = [0.0]
    cache = inspect.CapabilityCache(ttl_s=60.0, clock=lambda: now[0])
    jf, plex = server_config("jf", ServerType.JELLYFIN), server_config("plex", ServerType.PLEX)
    for cfg in (jf, plex):
        for variant in ("status", "inspector"):
            cache.get(cfg, variant, lambda: "ready")
    cache.forget("jf")
    for variant in ("status", "inspector"):
        assert cache.get(jf, variant, lambda: "needs_plugin") == "needs_plugin"
        assert cache.get(plex, variant, lambda: "unused") == "ready"


@pytest.mark.parametrize("how", ["forget", "clear"])
def test_a_check_running_when_its_server_is_forgotten_doesnt_store_its_answer(how):
    # A check against a node's old address came back after its address changed (``forget_node_capability``): its
    # answer was served for up to a minute.
    cache = inspect.CapabilityCache(ttl_s=60.0, clock=lambda: 0.0)
    cfg = server_config("plex", ServerType.PLEX)

    def old_address_check():
        cache.forget("plex") if how == "forget" else cache.clear()
        return "ready"

    assert cache.get(cfg, "status", old_address_check) == "ready"
    assert cache.get(cfg, "status", lambda: "agent_unavailable") == "agent_unavailable"
    assert cache.get(cfg, "status", lambda: "unused") == "agent_unavailable"


def test_forget_capability_uses_the_shared_cache(factory):
    cfg = server_config("jf", ServerType.JELLYFIN)
    inspect.server_status_payload(MagicMock(), cfg)
    inspect.server_status_payload(MagicMock(), cfg)
    inspect.forget_capability("other")
    inspect.server_status_payload(MagicMock(), cfg)
    assert len(factory.calls) == 1
    inspect.forget_capability("jf")
    inspect.server_status_payload(MagicMock(), cfg)
    assert len(factory.calls) == 2


# --------------------------------------------------------------------------- season_payload


class TestSeasonPayload:
    @pytest.fixture
    def season(self, tmp_path, store):
        folder = tmp_path / "media" / "tv" / "Show (2020) {tvdb-1}" / "Season 01"
        folder.mkdir(parents=True)
        paths = []
        for e in (1, 2, 3):
            p = folder / f"Show (2020) - S01E{e:02d}.mkv"
            p.write_bytes(b"x")
            paths.append(str(p))
        (folder / "Show (2020) - S01E01-sample.mkv").write_bytes(b"x")
        root = str(tmp_path / "media")
        reg = _registry(
            server_config("plex-1", ServerType.PLEX, root=root),
            server_config("jf-1", ServerType.JELLYFIN, root=root, markers={"enabled": False, "library_ids": None}),
        )
        return SimpleNamespace(folder=str(folder), paths=paths, root=root, reg=reg, store=store)

    @staticmethod
    def _decide(store, path, intro=None, *, credits_proposed=False, evidence=()):
        st = os.stat(path)
        rec = store.upsert_file(
            FileIdentity(path, st.st_size, st.st_mtime_ns),
            duration_ms=DURATION,
            season_key=os.path.dirname(path),
            is_movie=False,
        )
        for source in (Source.SEASON_AUDIO, Source.SKIPDB):
            store.replace_evidence(rec.id, source, [c for c in evidence if c.source is source])
        server = [c for c in evidence if c.source is Source.SERVER_MARKERS]
        store.replace_evidence(rec.id, Source.SERVER_MARKERS, server, origin="plex-1")
        credits = (
            TypeDecision(T.CREDITS, DecisionStatus.NO_EVIDENCE, (), Marker(T.CREDITS, 1_296_000, DURATION, ("skipdb",)), "disagree")
            if credits_proposed
            else _none(T.CREDITS)
        )  # fmt: skip
        store.save_decisions(
            rec.id,
            {T.INTRO: _decided(intro) if intro else _none(T.INTRO), T.CREDITS: credits},
            settings_fingerprint="f",
        )
        return rec

    def test_lists_the_folders_episodes_with_decisions_chips_dots_and_counts(self, season):
        intro = Marker(T.INTRO, 127_000, 157_000, ("season_audio", "skipdb"))
        audio = Candidate(T.INTRO, 127_000, 157_000, Source.SEASON_AUDIO, 1.0, "2/2")
        skip = Candidate(T.INTRO, 128_000, 157_500, Source.SKIPDB, 0.9)
        on_plex = Candidate(T.INTRO, 76_000, 112_000, Source.SERVER_MARKERS, 1.0)
        e1 = self._decide(season.store, season.paths[0], intro, evidence=(audio, skip, on_plex))
        season.store.set_publish_state(
            e1.id, "plex-1", item_id="7", markers=[intro], status="written", message="1 marker(s)"
        )
        e2 = self._decide(season.store, season.paths[1], intro, credits_proposed=True, evidence=(audio,))
        season.store.set_publish_state(
            e2.id, "plex-1", item_id="8", markers=None, status="waiting", message="Not in this server's library yet"
        )

        payload = inspect.season_payload(season.paths[1], registry=season.reg, store=season.store)

        assert payload["folder"] == season.folder
        assert (payload["show"], payload["season"]) == ("Show (2020)", "Season 1")
        assert payload["servers"] == [
            {"server_id": "plex-1", "server_name": "PLEX-1", "server_type": "plex", "markers_enabled": True},
            {"server_id": "jf-1", "server_name": "JF-1", "server_type": "jellyfin", "markers_enabled": False},
        ]
        eps = payload["episodes"]
        assert [e["episode"] for e in eps] == ["E01", "E02", "E03"]  # the -sample extra isn't listed
        assert [(e["path"], e["name"]) for e in eps] == [(p, os.path.basename(p)) for p in season.paths]
        assert eps[0]["intro"] == {
            "status": "decided",
            "reason": "agreed",
            "markers": [{"type": "intro", "start_ms": 127_000, "end_ms": 157_000, "decided_by": ["season_audio", "skipdb"], "locked": False, "locked_at": None}],
            "proposed": None,
        }  # fmt: skip
        assert (eps[0]["known"], eps[0]["duration_ms"]) == (True, DURATION)
        assert [(e["credits"]["status"], e["credits"]["reason"]) for e in eps] == [
            ("no_evidence", "nothing found"),
            ("no_evidence", "disagree"),
            (None, ""),
        ]
        # Markers already on a server are the dots, not chips; only season audio carries its "2/2" label.
        assert eps[0]["evidence"] == [{"source": "season_audio", "label": "2/2"}, {"source": "skipdb", "label": ""}]
        assert eps[0]["servers"] == {
            "plex-1": {"state": "ok", "message": "1 marker(s)"},
            "jf-1": {"state": "off", "message": ""},
        }
        assert eps[1]["credits"] == {
            "status": "no_evidence",
            "reason": "disagree",
            "markers": [],
            "proposed": {"start_ms": 1_296_000, "end_ms": DURATION, "decided_by": ["skipdb"]},
        }
        assert eps[1]["servers"]["plex-1"] == {"state": "waiting", "message": "Not in this server's library yet"}
        assert (eps[2]["known"], eps[2]["duration_ms"], eps[2]["evidence"]) == (False, None, [])
        assert eps[2]["intro"] == {"status": None, "reason": "", "markers": [], "proposed": None}
        assert eps[2]["servers"]["plex-1"] == {"state": "none", "message": ""}
        # E02's decided intro is published whatever its credits came to: it counts as ready.
        assert payload["counts"] == {"episodes": 3, "total_episodes": 3, "ready": 2}

    @pytest.mark.parametrize(
        ("decisions", "ready"),
        [
            ({T.INTRO: "decided"}, 1),
            ({T.INTRO: "decided", T.CREDITS: "proposed"}, 1),
            ({T.INTRO: "decided", T.RECAP: "proposed"}, 1),
            ({T.RECAP: "decided"}, 1),
            ({T.PREVIEW: "proposed"}, 0),
            ({T.INTRO: "proposed", T.RECAP: "proposed"}, 0),
            ({T.CREDITS: "no_evidence"}, 0),
        ],
        ids=["intro", "intro-credits-proposed", "intro-recap-proposed", "recap-only", "preview-proposed",
             "two-proposed", "nothing"],
    )  # fmt: skip
    def test_counts_take_every_marker_type_as_a_job_publishes_them(self, season, decisions, ready):
        """Only a decided marker is ready; an undecided type's closest answer (its proposal) isn't sent."""
        st = os.stat(season.paths[0])
        rec = season.store.upsert_file(
            FileIdentity(season.paths[0], st.st_size, st.st_mtime_ns), duration_ms=DURATION, season_key=None, is_movie=False
        )  # fmt: skip
        markers = {
            T.INTRO: INTRO,
            T.CREDITS: CREDITS,
            T.RECAP: RECAP,
            T.PREVIEW: Marker(T.PREVIEW, 1_300_000, DURATION, ("skipdb",)),
        }
        stored = {}
        for mtype, state in decisions.items():
            if state == "decided":
                stored[mtype] = _decided(markers[mtype])
            elif state == "proposed":
                stored[mtype] = TypeDecision(mtype, DecisionStatus.NO_EVIDENCE, (), markers[mtype], "sources disagree")
            else:
                stored[mtype] = _none(mtype)
        season.store.save_decisions(rec.id, stored, settings_fingerprint="f")

        payload = inspect.season_payload(season.paths[0], registry=season.reg, store=season.store)

        assert payload["counts"] == {"episodes": 3, "total_episodes": 3, "ready": ready}
        first = payload["episodes"][0]
        for mtype in (T.INTRO, T.CREDITS):
            if decisions.get(mtype) == "proposed":
                assert first[mtype.value]["status"] == "no_evidence"
                assert first[mtype.value]["markers"] == []
                assert first[mtype.value]["proposed"]["start_ms"] == markers[mtype].start_ms

    @pytest.mark.parametrize(
        ("folder_parts", "name", "season_label"),
        [
            (("Show (2020) {tvdb-1}",), "Show (2020) - S02E01.mkv", "Season 2"),
            (("Show (2020) {tvdb-1}",), "Show (2020) - S00E01.mkv", "Specials"),
            (("Show (2020) {tvdb-1}", "Season 02"), "Show (2020) - S02E01.mkv", "Season 2"),
            (("Show (2020) {tvdb-1}", "Specials"), "Show (2020) - S00E01.mkv", "Specials"),
        ],
        ids=["flat", "flat-specials", "season-folder", "specials-folder"],
    )
    def test_the_header_names_the_show_and_season_as_the_publish_job_does(
        self, tmp_path, store, folder_parts, name, season_label
    ):
        from media_preview_generator.markers import triggers

        folder = tmp_path.joinpath("media", "tv", *folder_parts)
        folder.mkdir(parents=True)
        for other in ("Show (2020) - S01E01.mkv", "Show (2020) - S01E02.mkv", name):
            (folder / other).write_bytes(b"x")
        asked = str(folder / name)
        reg = _registry(server_config("plex-1", ServerType.PLEX, root=str(tmp_path / "media")))

        payload = inspect.season_payload(asked, registry=reg, store=store)

        assert (payload["show"], payload["season"]) == ("Show (2020)", season_label)
        assert [e["name"] for e in payload["episodes"]] == [name]
        assert triggers._season_job_name(asked) == (f"Intro & Credits: {payload['show']} · {payload['season']}")

    def _older_answer_kept_by_plex(self, season, path, age=OLDER, item_id="rk-1"):
        rec = self._decide(season.store, path)
        season.store.save_decisions(rec.id, {T.CREDITS: _decided(CREDITS_TEXT)}, settings_fingerprint="f")
        answer = Candidate(T.CREDITS, CREDITS_TEXT.start_ms, DURATION, Source.CREDITS_TEXT)
        version = _answer_version("credits_text", age)
        season.store.replace_evidence(rec.id, Source.CREDITS_TEXT, [answer], version=version)
        _published(season.store, rec, "plex-1", item_id, [], kept={T.CREDITS})

    @pytest.mark.parametrize(
        ("age", "shown", "status", "ready"),
        [
            (OLDER, (PLEX_CREDITS,), "disabled", 0),
            # Plex lost its own credits since that publish: a job would send ours, so Publish stays on.
            (OLDER, (), "decided", 1),
            (OLDER, None, "decided", 1),  # Plex can't be read
            (CURRENT, (PLEX_CREDITS,), "decided", 1),
        ],
        ids=["older-still-shown", "older-no-longer-shown", "older-unreadable", "current"],
    )
    def test_an_older_answer_left_to_the_server_isnt_listed_as_decided_or_ready(
        self, season, age, shown, status, ready
    ):
        keeps = _plex_markers(enabled=True, redetect="keep_plex")
        reg = _registry(server_config("plex-1", ServerType.PLEX, root=season.root, markers=keeps))
        reg.get("plex-1").get_markers.return_value = None if shown is None else _plex_rows(*shown, final_credits=False)
        self._older_answer_kept_by_plex(season, season.paths[0], age)
        payload = inspect.season_payload(season.paths[0], registry=reg, store=season.store)
        credits = payload["episodes"][0]["credits"]
        assert credits["status"] == status
        if status == "disabled":
            assert (credits["reason"], credits["markers"]) == (KEPT_REASON, [])
        else:
            assert credits["markers"][0]["start_ms"] == CREDITS_TEXT.start_ms
        assert payload["counts"]["ready"] == ready

    @pytest.mark.parametrize(("readable", "asked"), [(True, ["rk-1", "rk-2", "rk-3"]), (False, ["rk-1"])])
    def test_the_season_asks_a_server_it_couldnt_read_only_once(self, season, readable, asked):
        # Only episodes with such an older answer are asked about at all; a server that is down would otherwise hold
        # the page for its timeout once per episode.
        keeps = _plex_markers(enabled=True, redetect="keep_plex")
        reg = _registry(server_config("plex-1", ServerType.PLEX, root=season.root, markers=keeps))
        plex = reg.get("plex-1")
        plex.get_markers.return_value = _plex_rows(PLEX_CREDITS, final_credits=False) if readable else None
        for n, path in enumerate(season.paths, start=1):
            self._older_answer_kept_by_plex(season, path, item_id=f"rk-{n}")
        payload = inspect.season_payload(season.paths[0], registry=reg, store=season.store)
        assert [call.args[0] for call in plex.get_markers.call_args_list] == asked
        assert payload["counts"]["ready"] == (0 if readable else 3)

    def test_the_season_asks_no_server_without_such_an_older_answer(self, season):
        intro = Marker(T.INTRO, 127_000, 157_000, ("season_audio", "skipdb"))
        for path in season.paths:
            self._decide(season.store, path, intro)
        inspect.season_payload(season.paths[0], registry=season.reg, store=season.store)
        assert season.reg.get("plex-1").method_calls == []

    @pytest.mark.parametrize(
        ("status", "markers", "state"),
        [("written", [], "none"), ("failed", None, "failed"), ("skipped", None, "skipped")],
    )
    def test_dot_states(self, season, status, markers, state):
        rec = self._decide(season.store, season.paths[0])
        season.store.set_publish_state(rec.id, "plex-1", item_id="7", markers=markers, status=status, message="m")
        payload = inspect.season_payload(season.paths[0], registry=season.reg, store=season.store)
        assert payload["episodes"][0]["servers"]["plex-1"] == {"state": state, "message": "m"}
        # Known, but nothing decided: not ready.
        assert payload["counts"] == {"episodes": 3, "total_episodes": 3, "ready": 0}

    @pytest.mark.parametrize(("files", "listed"), [(40, 40), (60, 40)])
    def test_counts_the_seasons_episodes_before_the_40_nearest_cap(self, tmp_path, store, files, listed):
        folder = tmp_path / "media" / "tv" / "Show (2020)" / "Season 01"
        folder.mkdir(parents=True)
        paths = []
        for e in range(1, files + 1):
            p = folder / f"Show (2020) - S01E{e:02d}.mkv"
            p.write_bytes(b"x")
            paths.append(str(p))
        (folder / "Show (2020) - S02E01.mkv").write_bytes(b"x")  # another season in the folder isn't counted
        reg = _registry(server_config("plex-1", ServerType.PLEX, root=str(tmp_path / "media")))

        payload = inspect.season_payload(paths[0], registry=reg, store=store)

        assert len(payload["episodes"]) == listed
        assert (payload["counts"]["episodes"], payload["counts"]["total_episodes"]) == (listed, files)

    def test_a_season_split_over_two_disks_of_the_library_lists_both(self, tmp_path, store):
        disks = [tmp_path / "media" / f"disk{n}" / "TV Shows" for n in (1, 2)]
        paths = []
        for disk, episodes in zip(disks, ((8,), (1, 2)), strict=True):
            folder = disk / "Lioness (2023)" / "Season 02"
            folder.mkdir(parents=True)
            for e in episodes:
                (folder / f"Lioness (2023) - S02E{e:02d}.mkv").write_bytes(b"x")
                paths.append(str(folder / f"Lioness (2023) - S02E{e:02d}.mkv"))
        library = Library("1", "TV Shows", (str(disks[0]), str(disks[1])))
        reg = _registry(server_config("plex-1", ServerType.PLEX, libraries=[library]))

        payload = inspect.season_payload(paths[0], registry=reg, store=store)

        assert payload["folder"] == os.path.dirname(paths[0])
        assert [e["path"] for e in payload["episodes"]] == sorted(paths)
        assert (payload["counts"]["episodes"], payload["counts"]["total_episodes"]) == (3, 3)

    def test_a_failed_publish_keeps_its_last_markers_but_is_failed(self, season):
        intro = Marker(T.INTRO, 127_000, 157_000, ("skipdb",))
        rec = self._decide(season.store, season.paths[0], intro)
        season.store.set_publish_state(rec.id, "plex-1", item_id="7", markers=[intro], status="written", message="1")
        season.store.set_publish_state(rec.id, "plex-1", item_id="7", markers=None, status="failed", message="boom")
        payload = inspect.season_payload(season.paths[0], registry=season.reg, store=season.store)
        assert payload["episodes"][0]["servers"]["plex-1"] == {"state": "failed", "message": "boom"}

    def test_a_server_turned_off_on_the_servers_page_isnt_listed(self, season):
        # Like the Inspector's episode tab: a disabled server owns nothing and is never shown.
        season.reg.configs_by_id["plex-1"] = server_config("plex-1", ServerType.PLEX, root=season.root, enabled=False)
        payload = inspect.season_payload(season.paths[0], registry=season.reg, store=season.store)
        assert [s["server_id"] for s in payload["servers"]] == ["jf-1"]
        assert {tuple(e["servers"]) for e in payload["episodes"]} == {("jf-1",)}

    def test_a_library_not_selected_for_intro_and_credits_is_off(self, season):
        markers = {"enabled": True, "library_ids": ["other"], "plex": {"db_write_confirmed_at": CONFIRMED}}
        season.reg.configs_by_id["plex-1"] = server_config("plex-1", ServerType.PLEX, root=season.root, markers=markers)
        rec = self._decide(season.store, season.paths[0])
        season.store.set_publish_state(rec.id, "plex-1", item_id="7", markers=[INTRO], status="written", message="1")
        payload = inspect.season_payload(season.paths[0], registry=season.reg, store=season.store)
        assert payload["servers"][0] == {
            "server_id": "plex-1", "server_name": "PLEX-1", "server_type": "plex", "markers_enabled": False,
        }  # fmt: skip
        assert {e["servers"]["plex-1"]["state"] for e in payload["episodes"]} == {"off"}

    def test_an_episode_a_server_excludes_is_off_there_only(self, season):
        excluded = [{"value": season.paths[1], "type": "path"}]
        season.reg.configs_by_id["plex-1"] = server_config(
            "plex-1", ServerType.PLEX, root=season.root, exclude_paths=excluded
        )
        payload = inspect.season_payload(season.paths[0], registry=season.reg, store=season.store)
        assert [e["servers"]["plex-1"]["state"] for e in payload["episodes"]] == ["none", "off", "none"]

    def test_chips_skip_markers_on_servers_and_types_the_view_doesnt_show(self, season):
        st = os.stat(season.paths[0])
        rec = season.store.upsert_file(
            FileIdentity(season.paths[0], st.st_size, st.st_mtime_ns), duration_ms=DURATION, season_key=None, is_movie=False
        )  # fmt: skip
        store = season.store
        store.replace_evidence(
            rec.id, Source.CHAPTERS, [Candidate(T.INTRO, 1_000, 30_000, Source.CHAPTERS, origin="Opening")]
        )
        hint = Candidate(T.INTRO, 1_000, 30_000, Source.SEASON_AUDIO_PREVIOUS, 1.0, "4/4")
        store.replace_evidence(rec.id, Source.SEASON_AUDIO, [])
        store.replace_evidence(rec.id, Source.SEASON_AUDIO_PREVIOUS, [hint])
        store.replace_evidence(rec.id, Source.SKIPDB, [Candidate(T.RECAP, 0, 9_000, Source.SKIPDB)])
        store.replace_evidence(rec.id, Source.THEINTRODB, [], detail="no data")
        imported = Candidate(T.INTRO, 1_000, 30_000, Source.SERVER_MARKERS_IMPORTED)
        store.replace_evidence(rec.id, Source.SERVER_MARKERS_IMPORTED, [imported], origin="jf-1")
        payload = inspect.season_payload(season.paths[0], registry=season.reg, store=store)
        # The chapter's title isn't a chip label, the previous season's hint keeps its "4/4".
        assert payload["episodes"][0]["evidence"] == [
            {"source": "chapters", "label": ""},
            {"source": "season_audio_previous", "label": "4/4"},
        ]


class TestOwnMarkerTargets:
    def test_a_plex_with_no_record_of_what_was_sent_is_a_target_without_a_record(self, store, factory):
        _known_file(store)

        [target] = inspect.own_marker_targets(PATH, registry=_keeping_plex(), store=store)

        assert (target.cfg.id, target.types, target.previous) == ("plex", {T.INTRO, T.CREDITS}, [])
        assert target.has_record is False
        assert target.item_id

    def test_what_this_app_sent_is_not_its_own_and_is_handed_over_as_previous(self, store, factory):
        rec = _known_file(store)
        _published(store, rec, "plex", "rk-1", [PLEX_INTRO])

        [target] = inspect.own_marker_targets(PATH, registry=_keeping_plex(), store=store)

        assert (target.item_id, target.types, target.previous) == ("rk-1", {T.CREDITS}, [PLEX_INTRO])
        assert target.has_record is True

    def test_a_record_of_sending_nothing_is_a_record(self, store, factory):
        rec = _known_file(store)
        _published(store, rec, "plex", "rk-1", [])

        [target] = inspect.own_marker_targets(PATH, registry=_keeping_plex(), store=store)

        assert (target.previous, target.has_record) == ([], True)

    def test_another_server_id_leaves_nothing(self, store, factory):
        _known_file(store)
        assert inspect.own_marker_targets(PATH, registry=_keeping_plex(), store=store, server_id="other") == []

    def test_a_server_that_shows_nothing_is_left_out(self, store, factory):
        _known_file(store)
        registry = _keeping_plex()
        registry.get("plex").get_markers.return_value = []
        assert inspect.own_marker_targets(PATH, registry=registry, store=store) == []


class TestSharingField:
    @staticmethod
    def _settings(share_on, mode="sure"):
        from media_preview_generator.markers import settings as ms

        source = {"id": "theintrodb", "enabled": True, "api_key": "k", "share": share_on, "share_mode": mode}
        return ms.load_global({"sources": [source]})

    def test_none_when_sharing_is_off(self, store, monkeypatch):
        monkeypatch.setattr(inspect, "get_global_settings", lambda: self._settings(False))
        _known_file(store)
        assert inspect.item_payload(PATH, registry=_registry(), store=store)["sharing"] is None

    def test_none_for_an_unknown_file(self, store, monkeypatch):
        monkeypatch.setattr(inspect, "get_global_settings", lambda: self._settings(True))
        assert inspect.item_payload(PATH, registry=_registry(), store=store)["sharing"] is None

    def test_a_status_per_type(self, store, monkeypatch):
        monkeypatch.setattr(inspect, "get_global_settings", lambda: self._settings(True))
        rec = _known_file(store)
        store.queue_share(
            rec.id,
            T.CREDITS,
            ids=MediaIds("episode", tmdb="1", season=1, episode=1),
            episode_tvdb="9001",
            mapping=None,
            log_title="Show S01E01",
            start_ms=CREDITS.start_ms,
            end_ms=None,
            duration_ms=DURATION,
            locked=False,
            ready_at="2026-09-15T00:00:00+00:00",
        )
        sharing = inspect.item_payload(PATH, registry=_registry(), store=store)["sharing"]
        assert sharing["intro"] == {"status": "from_source", "at": None, "detail": "TheIntroDB", "resets_at": None}
        assert sharing["credits"] == {
            "status": "waiting",
            "at": "2026-09-15T00:00:00+00:00",
            "detail": "",
            "resets_at": None,
        }
        assert "recap" not in sharing
