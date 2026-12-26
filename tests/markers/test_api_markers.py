"""Intro & Credits API for the UI: server status, plugin install, source usage, Inspector item data, re-detect."""

from __future__ import annotations

import re
from unittest.mock import MagicMock

import pytest

from media_preview_generator.markers.settings import SECRET_MASK
from tests.markers.conftest import api_headers as _api_headers
from tests.markers.fakes import EDITOR_PLEX_TOKEN as PLEX_TOKEN

JF_KEY = "jf-api-key-SECRET-5678"
TIDB_KEY = "tidb-key-SECRET-9012"
AGENT_KEY = "agent-key-SECRET-3456"


SHARED_FLASK_APP = "signed_in"


@pytest.fixture
def media_root(tmp_path):
    root = tmp_path.resolve() / "media"
    (root / "tv" / "Show").mkdir(parents=True)
    (root / "movies" / "Film").mkdir(parents=True)
    (root / "tv" / "Show" / "S01E01.mkv").write_bytes(b"x")
    (root / "movies" / "Film" / "Film.mkv").write_bytes(b"x")
    (tmp_path / "secret.mkv").write_bytes(b"x")
    return root


@pytest.fixture
def servers(app, media_root, tmp_path):
    from media_preview_generator.web.settings_manager import get_settings_manager

    entries = [
        {
            "id": "plex-1",
            "type": "plex",
            "name": "Plex",
            "enabled": True,
            "url": "http://127.0.0.1:9",
            "auth": {"method": "token", "token": PLEX_TOKEN},
            "libraries": [{"id": "1", "name": "TV Shows", "remote_paths": ["/data/tv"]}],
            "path_mappings": [{"remote_prefix": "/data/tv", "local_prefix": str(media_root / "tv")}],
            "output": {"plex_config_folder": str(tmp_path / "plexcfg")},
            "markers": {
                "enabled": False,
                "library_ids": None,
                "plex": {
                    "db_write_confirmed_at": None,
                    "on_plex_redetect": "restore",
                    "agent": {"enabled": True, "node_id": "n1"},
                },
            },
        },
        {
            "id": "jf-1",
            "type": "jellyfin",
            "name": "Jellyfin",
            "enabled": True,
            "url": "http://127.0.0.1:9",
            "auth": {"method": "api_key", "api_key": JF_KEY},
            "libraries": [
                {"id": "m", "name": "Movies", "remote_paths": [str(media_root / "movies")], "enabled": False}
            ],
        },
        {
            "id": "emby-1",
            "type": "emby",
            "name": "Emby",
            "enabled": True,
            "url": "http://127.0.0.1:9",
            "auth": {"method": "api_key", "api_key": "emby-key"},
            "libraries": [],
        },
        {
            "id": "jf-off",
            "type": "jellyfin",
            "name": "Jellyfin (off)",
            "enabled": False,
            "url": "http://127.0.0.1:9",
            "auth": {"method": "api_key", "api_key": JF_KEY},
            "libraries": [{"id": "x", "name": "Other", "remote_paths": [str(tmp_path)]}],
        },
    ]
    get_settings_manager().set("media_servers", entries)
    get_settings_manager().set(
        "nodes",
        [
            {
                "id": "n1",
                "node_uid": None,
                "name": "Plex box",
                "url": "http://plex-host.lan:9494",
                "key": AGENT_KEY,
                "enabled": True,
                "path_mappings": [],
                "added_at": "2026-10-15T00:00:00+00:00",
            }
        ],
    )
    return entries


def _secret_free(resp):
    text = resp.get_data(as_text=True)
    for secret in (PLEX_TOKEN, JF_KEY, TIDB_KEY, AGENT_KEY):
        assert secret not in text
    return resp


# --------------------------------------------------------------------------- status


def test_status_for_an_unknown_server_is_404(client, servers):
    resp = client.get("/api/markers/servers/nope/status", headers=_api_headers())
    assert resp.status_code == 404
    assert resp.get_json() == {"error": "Server not found. Check the Servers page."}


@pytest.mark.parametrize(
    ("server_id", "client_class"), [("plex-1", "PlexServer"), ("jf-1", "JellyfinServer"), ("emby-1", "EmbyServer")]
)
def test_status_uses_that_servers_client_and_config(client, servers, monkeypatch, server_id, client_class):
    from media_preview_generator.markers import inspect

    calls = []

    def fake(server, config):
        calls.append((server, config))
        return {"server_id": config.id, "capability": {"state": "ready"}}

    monkeypatch.setattr(inspect, "server_status_payload", fake)
    resp = client.get(f"/api/markers/servers/{server_id}/status", headers=_api_headers())
    assert resp.status_code == 200
    assert resp.get_json() == {"server_id": server_id, "capability": {"state": "ready"}}
    [(server, config)] = calls
    assert config.id == server_id
    assert type(server).__name__ == client_class and server.id == server_id


def test_status_never_carries_the_servers_credentials(client, servers, monkeypatch):
    from media_preview_generator.markers import inspect

    monkeypatch.setattr(
        inspect,
        "server_status_payload",
        lambda server, config: {"capability": {"message": f"401 for url http://x/?X-Plex-Token={PLEX_TOKEN}"}},
    )
    resp = _secret_free(client.get("/api/markers/servers/plex-1/status", headers=_api_headers()))
    assert resp.get_json()["capability"]["message"] == "401 for url http://x/?X-Plex-Token=****"


def test_status_with_a_failing_capability_check_is_still_200(client, servers, monkeypatch):
    from media_preview_generator.markers import inspect

    def boom(server, config, **kwargs):
        raise RuntimeError(f"connect failed token={PLEX_TOKEN}")

    monkeypatch.setattr(inspect, "publisher_for", boom)
    resp = _secret_free(client.get("/api/markers/servers/plex-1/status", headers=_api_headers()))
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["capability"] == {
        "state": "unknown",
        "message": "Couldn't check this server (RuntimeError)",
        "details": {},
        "warning": "",
    }
    assert body["server_id"] == "plex-1" and body["libraries"][0]["name"] == "TV Shows"


def test_status_crash_is_a_static_json_error(client, servers, monkeypatch):
    from media_preview_generator.markers import inspect

    def boom(raw, server_type):
        raise RuntimeError(f"bad block token={PLEX_TOKEN}")

    monkeypatch.setattr(inspect, "load_server", boom)
    resp = _secret_free(client.get("/api/markers/servers/plex-1/status", headers=_api_headers()))
    assert resp.status_code == 500
    assert resp.get_json() == {"error": "Couldn't check this server's Intro & Credits status"}


def test_status_real_payload_for_a_turned_off_server(client, servers):
    resp = client.get("/api/markers/servers/jf-off/status", headers=_api_headers())
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["capability"]["state"] == "disabled"
    assert body["libraries"] == [{"id": "x", "name": "Other", "kind": None, "default_selected": True}]


# --------------------------------------------------------------------------- source usage


class _Limiter:
    def __init__(self, usage, *, reserve_fraction=0.2):
        self._usage = usage
        self.reserve_fraction = reserve_fraction

    def usage(self):
        return dict(self._usage)


@pytest.fixture
def limiters(monkeypatch):
    from media_preview_generator.markers.sources import ratelimit

    table = {
        "theintrodb": _Limiter(
            {"day": "2026-09-14", "used": 3, "limit": None, "remaining": None, "blocked_until_s": 0.0}
        ),
        "introdb": _Limiter({"day": "2026-09-14", "used": 12, "limit": 1000, "remaining": 988, "blocked_until_s": 0.0}),
        "skipdb": _Limiter({"day": "2026-09-14", "used": 0, "limit": None, "remaining": None, "blocked_until_s": 0.0}),
    }
    asked = []
    monkeypatch.setattr(ratelimit, "get_limiter", lambda source_id: asked.append(source_id) or table[source_id])
    return asked


@pytest.mark.parametrize(("stored_key", "has_key"), [(TIDB_KEY, True), ("", False), (None, False)])
def test_source_usage(client, limiters, loguru_caplog, stored_key, has_key):
    from media_preview_generator.markers.store import get_marker_store
    from media_preview_generator.web.settings_manager import get_settings_manager

    source = {"id": "theintrodb", "enabled": True}
    if stored_key is not None:
        source["api_key"] = stored_key
    get_settings_manager().set("markers", {"sources": [source]})
    store = get_marker_store()
    store.record_source_usage("theintrodb", day="2026-09-14", used=40, limit=500, remaining=460)
    store.record_source_usage("introdb", day="2026-09-14", used=5, limit=900, remaining=895)
    store.record_source_usage("skipdb", day="2026-09-13", used=7, limit=50, remaining=43)  # yesterday: not shown

    resp = _secret_free(client.get("/api/markers/sources/usage", headers=_api_headers()))

    assert resp.status_code == 200
    assert resp.get_json() == {
        "theintrodb": {
            "day": "2026-09-14",
            "used": 40,
            "limit": 500,
            "remaining": 460,
            "has_key": has_key,
            "low_priority_exhausted": False,
            "resets_at": None,
        },
        "introdb": {
            "day": "2026-09-14",
            "used": 12,
            "limit": 1000,
            "remaining": 988,
            "has_key": False,
            "low_priority_exhausted": False,
            "resets_at": None,
        },
        "skipdb": {
            "day": "2026-09-14",
            "used": 0,
            "limit": None,
            "remaining": None,
            "has_key": False,
            "low_priority_exhausted": False,
            "resets_at": None,
        },
        "sharing": {"sent_today": 0, "waiting": 0, "already_there": 0},
    }
    assert SECRET_MASK not in resp.get_data(as_text=True)
    assert sorted(limiters) == ["introdb", "skipdb", "theintrodb"]
    assert TIDB_KEY not in loguru_caplog.text


def test_source_usage_has_sharing_counts(client, monkeypatch):
    from datetime import UTC, datetime

    from media_preview_generator.markers import store_rows
    from media_preview_generator.markers.models import FileIdentity, MarkerType, MediaIds
    from media_preview_generator.markers.sources import ratelimit
    from media_preview_generator.markers.store import get_marker_store

    today = datetime.now(UTC).strftime("%Y-%m-%d")
    usage = {"day": today, "used": 0, "limit": None, "remaining": None, "blocked_until_s": 0.0}
    monkeypatch.setattr(ratelimit, "get_limiter", lambda source_id: _Limiter(usage))
    store = get_marker_store()
    rec = store.upsert_file(FileIdentity("/m/a.mkv", 1, 1), duration_ms=1_000_000, season_key=None, is_movie=True)
    for mtype in (MarkerType.INTRO, MarkerType.CREDITS, MarkerType.RECAP):
        store.queue_share(
            rec.id,
            mtype,
            ids=MediaIds("movie", tmdb="1"),
            episode_tvdb=None,
            mapping=None,
            log_title="A",
            start_ms=0,
            end_ms=30_000,
            duration_ms=1_000_000,
            locked=False,
            ready_at="2026-01-01T00:00:00+00:00",
        )
    store.record_share_result(rec.id, MarkerType.INTRO, store_rows.SHARE_SENT)
    store.record_share_result(rec.id, MarkerType.CREDITS, store_rows.SHARE_ALREADY_THERE)

    body = client.get("/api/markers/sources/usage", headers=_api_headers()).get_json()

    assert body["sharing"] == {"sent_today": 1, "waiting": 1, "already_there": 1}


def test_source_usage_shows_low_priority_exhausted_from_the_merged_remaining(client, monkeypatch):
    """The reserve check must use whichever of live/stored actually carried limit and remaining, not the live row
    alone."""
    from media_preview_generator.markers.sources import ratelimit
    from media_preview_generator.markers.store import get_marker_store

    empty_usage = {"day": "2026-09-14", "used": 0, "limit": None, "remaining": None, "blocked_until_s": 0.0}
    monkeypatch.setattr(ratelimit, "get_limiter", lambda source_id: _Limiter(empty_usage))
    get_marker_store().record_source_usage("theintrodb", day="2026-09-14", used=461, limit=500, remaining=39)

    resp = client.get("/api/markers/sources/usage", headers=_api_headers())

    assert resp.status_code == 200
    body = resp.get_json()["theintrodb"]
    assert body["remaining"] == 39 and body["limit"] == 500
    assert body["low_priority_exhausted"] is True
    assert body["resets_at"] is None


@pytest.mark.parametrize("resets_at", ["2026-12-11T14:32:00+00:00", None])
def test_source_usage_reports_the_limiters_reset_time(client, monkeypatch, resets_at):
    from media_preview_generator.markers.sources import ratelimit

    usage = {
        "day": "2026-09-14",
        "used": 0,
        "limit": 500,
        "remaining": 0,
        "blocked_until_s": 0.0,
        "resets_at": resets_at,
    }
    monkeypatch.setattr(ratelimit, "get_limiter", lambda source_id: _Limiter(usage))
    body = client.get("/api/markers/sources/usage", headers=_api_headers()).get_json()
    assert all(body[name]["resets_at"] == resets_at for name in ("theintrodb", "introdb", "skipdb"))


def test_source_usage_honours_the_limiters_own_reserve_fraction_not_the_module_default(client, monkeypatch):
    """A source with a bigger-than-default reserve must not be reported exhausted early by a hard-coded 20%."""
    from media_preview_generator.markers.sources import ratelimit

    usage = {"day": "2026-09-14", "used": 0, "limit": 500, "remaining": 150, "blocked_until_s": 0.0}
    monkeypatch.setattr(ratelimit, "get_limiter", lambda source_id: _Limiter(usage, reserve_fraction=0.5))

    resp = client.get("/api/markers/sources/usage", headers=_api_headers())

    # 150 <= 0.5 * 500 (this source's own reserve) but > 0.2 * 500 (the module default) -- proves the fraction used
    # came from the limiter, not a hard-coded constant.
    assert resp.get_json()["theintrodb"]["low_priority_exhausted"] is True


# --------------------------------------------------------------------------- item


@pytest.fixture
def item_calls(monkeypatch):
    from media_preview_generator.markers import inspect

    calls = []

    def fake(canonical_path, *, registry, store):
        calls.append({"path": canonical_path, "registry": registry, "store": store})
        return {"known": False, "canonical_path": canonical_path, "note": f"token {PLEX_TOKEN}"}

    monkeypatch.setattr(inspect, "item_payload", fake)
    return calls


def test_item_by_path(client, servers, media_root, item_calls):
    from media_preview_generator.markers.store import get_marker_store

    episode = str(media_root / "tv" / "Show" / "S01E01.mkv")
    resp = _secret_free(client.get("/api/markers/item", query_string={"path": f" {episode} "}, headers=_api_headers()))
    assert resp.status_code == 200
    assert resp.get_json() == {"known": False, "canonical_path": episode, "note": "token ****"}
    [call] = item_calls
    assert call["path"] == episode
    assert [c.id for c in call["registry"].configs()] == ["plex-1", "jf-1", "emby-1", "jf-off"]
    assert call["store"] is get_marker_store()


@pytest.mark.parametrize("route", ["item", "season"])
def test_an_unusable_markers_db_answers_503_with_what_to_do(client, servers, media_root, monkeypatch, route):
    from media_preview_generator.markers import store as store_mod
    from media_preview_generator.markers import store_schema

    refusal = "markers.db was made by a newer version. Put the backup back."

    def refuse():
        raise store_schema.MarkerStoreUnavailable(refusal)

    monkeypatch.setattr(store_mod, "get_marker_store", refuse)
    episode = str(media_root / "tv" / "Show" / "S01E01.mkv")

    resp = client.get(f"/api/markers/{route}", query_string={"path": episode}, headers=_api_headers())

    assert (resp.status_code, resp.get_json()) == (503, {"error": refusal})


def test_item_in_a_library_with_previews_off_is_allowed(client, servers, media_root, item_calls):
    film = str(media_root / "movies" / "Film" / "Film.mkv")
    resp = client.get("/api/markers/item", query_string={"path": film}, headers=_api_headers())
    assert resp.status_code == 200
    assert item_calls[0]["path"] == film


@pytest.mark.parametrize(
    "path",
    [
        "{tmp}/secret.mkv",  # exists, but in no library (only the turned-off server's library holds it)
        "{media}/tv/../../secret.mkv",
        "{media}/tv/Show/missing.mkv",
        "{media}/tv/Show",
        "{media}/tv/Show/S01E01.mkv\x00",
        "tv/Show/S01E01.mkv",
        "/etc/passwd",
        "",
    ],
)
def test_item_path_outside_every_library_is_400(client, servers, media_root, tmp_path, item_calls, path):
    raw = path.format(media=media_root, tmp=tmp_path.resolve())
    resp = client.get("/api/markers/item", query_string={"path": raw} if raw else {}, headers=_api_headers())
    assert resp.status_code == 400
    assert resp.get_json()["error"]
    assert item_calls == []


def test_item_path_outside_the_media_root_is_400(client, servers, media_root, tmp_path, item_calls, monkeypatch):
    from media_preview_generator.web.routes import _shared_requests

    (tmp_path / "elsewhere").mkdir()
    monkeypatch.setattr(_shared_requests, "MEDIA_ROOT", str(tmp_path / "elsewhere"))
    resp = client.get(
        "/api/markers/item",
        query_string={"path": str(media_root / "tv" / "Show" / "S01E01.mkv")},
        headers=_api_headers(),
    )
    assert resp.status_code == 400
    assert item_calls == []


@pytest.fixture
def resolve_calls(monkeypatch):
    from media_preview_generator.markers import inspect

    calls = []
    answers = {}

    def fake(server, config, item_id, version_file=None):
        calls.append({"server": server, "config": config, "item_id": item_id, "version_file": version_file})
        answer = answers.get((config.id, item_id))
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(inspect, "resolve_local_path", fake)
    return calls, answers


@pytest.mark.parametrize(
    ("server_id", "client_class"), [("plex-1", "PlexServer"), ("jf-1", "JellyfinServer"), ("emby-1", "EmbyServer")]
)
def test_item_by_server_item(client, servers, media_root, item_calls, resolve_calls, server_id, client_class):
    calls, answers = resolve_calls
    episode = str(media_root / "tv" / "Show" / "S01E01.mkv")
    answers[(server_id, "42")] = episode
    resp = client.get(
        "/api/markers/item", query_string={"server_id": server_id, "item_id": "42"}, headers=_api_headers()
    )
    assert resp.status_code == 200
    [call] = calls
    assert call["config"].id == server_id and call["item_id"] == "42"
    assert type(call["server"]).__name__ == client_class and call["server"].id == server_id
    assert item_calls[0]["path"] == episode


def test_item_by_server_item_resolving_to_nothing_is_404(client, servers, item_calls, resolve_calls):
    resp = client.get(
        "/api/markers/item", query_string={"server_id": "plex-1", "item_id": "404"}, headers=_api_headers()
    )
    assert resp.status_code == 404
    assert resp.get_json() == {"error": "No file on this app's disk for that item"}
    assert item_calls == []


@pytest.mark.parametrize("server_id", ["plex-1", "jf-1", "emby-1"])
def test_item_by_server_item_forwards_the_version_clicked(
    client, servers, media_root, item_calls, resolve_calls, server_id
):
    calls, answers = resolve_calls
    answers[(server_id, "42")] = str(media_root / "tv" / "Show" / "S01E01.mkv")
    version_file = "/media/tv/Show/S01E01 - 2160p.mkv"

    resp = client.get(
        "/api/markers/item",
        query_string={"server_id": server_id, "item_id": "42", "version_file": version_file},
        headers=_api_headers(),
    )

    assert resp.status_code == 200
    assert [(c["item_id"], c["version_file"]) for c in calls] == [("42", version_file)]


@pytest.mark.parametrize("server_id", ["plex-1", "jf-1", "emby-1"])
def test_item_by_server_item_whose_version_isnt_here_says_so(client, servers, item_calls, resolve_calls, server_id):
    from media_preview_generator.markers import inspect

    _calls, answers = resolve_calls
    answers[(server_id, "42")] = inspect.VersionNotHereError(inspect.VERSION_NOT_HERE)

    resp = client.get(
        "/api/markers/item",
        query_string={"server_id": server_id, "item_id": "42", "version_file": "/elsewhere/S01E01 - 2160p.mkv"},
        headers=_api_headers(),
    )

    assert resp.status_code == 404
    assert resp.get_json() == {"error": "This version's file isn't on this disk", "reason": "version_not_here"}
    assert item_calls == []


def test_item_by_server_item_outside_every_library_is_400(client, servers, tmp_path, item_calls, resolve_calls):
    _calls, answers = resolve_calls
    answers[("plex-1", "7")] = str(tmp_path.resolve() / "secret.mkv")
    resp = client.get("/api/markers/item", query_string={"server_id": "plex-1", "item_id": "7"}, headers=_api_headers())
    assert resp.status_code == 400
    assert item_calls == []


@pytest.mark.parametrize(
    ("query", "status"),
    [
        ({"server_id": "nope", "item_id": "1"}, 404),
        ({"server_id": "plex-1"}, 400),
        ({"item_id": "1"}, 400),
        ({"server_id": "jf-off", "item_id": "1"}, 409),
    ],
)
def test_item_by_server_item_refusals(client, servers, item_calls, resolve_calls, query, status):
    calls, _answers = resolve_calls
    resp = client.get("/api/markers/item", query_string=query, headers=_api_headers())
    assert resp.status_code == status
    assert resp.get_json()["error"]
    assert calls == [] and item_calls == []


@pytest.mark.parametrize(
    ("server_id", "item_id", "status"),
    [
        ("plex-1", "42", 404),
        # Plex's resolver takes a bare rating key (int(item_id)): the metadata key form would only ever 404.
        ("plex-1", "/library/metadata/42", 400),
        ("plex-1", "-42", 400),
        ("plex-1", " 42", 400),
        ("plex-1", "abc", 400),
        ("plex-1", "42?x=1", 400),
        ("plex-1", "../../library/sections", 400),
        ("jf-1", "0123456789abcdef0123456789ABCDEF", 404),
        ("jf-1", "01234567-89ab-cdef-0123-456789abcdef", 404),
        ("jf-1", "1234", 404),
        ("jf-1", "../../System/Configuration?x=", 400),
        ("jf-1", "abc xyz", 400),
        ("jf-1", "g123", 400),
        ("jf-1", "a" * 37, 400),
        # Digits of other scripts match Python's \d; the server's ids are ASCII.
        ("jf-1", "١٢٣", 400),
        ("emby-1", "४२", 400),
        ("jf-1", "----", 400),
        ("jf-1", "-0123456789abcdef", 400),
        ("emby-1", "5678", 404),
        ("emby-1", "9" * 40, 404),
        ("emby-1", "5678/../../System/Info", 400),
    ],
)
def test_item_by_server_item_checks_the_item_id_shape(
    client, servers, item_calls, resolve_calls, server_id, item_id, status
):
    # 404 = the id was accepted and looked up (the fake resolves nothing); 400 = refused before any lookup.
    calls, _answers = resolve_calls
    resp = client.get(
        "/api/markers/item", query_string={"server_id": server_id, "item_id": item_id}, headers=_api_headers()
    )
    assert resp.status_code == status
    assert resp.get_json()["error"]
    if status == 400:
        assert calls == []
    else:
        assert [c["item_id"] for c in calls] == [item_id]
    assert item_calls == []


def test_item_payload_crash_is_a_json_error_without_details(client, servers, media_root, monkeypatch):
    from media_preview_generator.markers import inspect

    def boom(canonical_path, *, registry, store):
        raise RuntimeError(f"db locked at {canonical_path} token={PLEX_TOKEN}")

    monkeypatch.setattr(inspect, "item_payload", boom)
    episode = str(media_root / "tv" / "Show" / "S01E01.mkv")
    resp = _secret_free(client.get("/api/markers/item", query_string={"path": episode}, headers=_api_headers()))
    assert resp.status_code == 500
    assert resp.get_json() == {"error": "Couldn't build the Intro & Credits data for this file"}
    assert episode not in resp.get_data(as_text=True)


def test_one_failing_server_still_returns_the_other_rows(client, servers, media_root, monkeypatch):
    from media_preview_generator.markers import inspect
    from media_preview_generator.markers.publishers.base import Capability, CapabilityReport
    from media_preview_generator.markers.store import MarkerStore
    from media_preview_generator.servers.jellyfin import JellyfinServer
    from media_preview_generator.servers.plex import PlexServer
    from media_preview_generator.web.settings_manager import get_settings_manager

    entries = [dict(e) for e in servers]
    entries[1]["libraries"] = [{"id": "t", "name": "TV", "remote_paths": [str(media_root / "tv")]}]
    entries[1]["markers"] = {"enabled": True, "library_ids": None}
    get_settings_manager().set("media_servers", entries)
    publisher = MagicMock()
    publisher.capability.return_value = CapabilityReport(Capability.READY, "ok")
    monkeypatch.setattr(inspect, "publisher_for", lambda server, cfg, **kw: publisher)
    monkeypatch.setattr(inspect, "read_server_markers", lambda server, cfg, item_id, include_ours: [])
    monkeypatch.setattr(PlexServer, "resolve_remote_path_to_item_id", lambda self, path, *, library_ids: "1")
    monkeypatch.setattr(JellyfinServer, "resolve_remote_path_to_item_id", lambda self, path, *, library_ids: "2")
    real_state = MarkerStore.get_publish_state

    def get_publish_state(self, file_id, server_id):
        if server_id == "plex-1":
            raise RuntimeError(f"disk I/O error token={PLEX_TOKEN}")
        return real_state(self, file_id, server_id)

    monkeypatch.setattr(MarkerStore, "get_publish_state", get_publish_state)
    from media_preview_generator.markers.models import FileIdentity
    from media_preview_generator.markers.store import get_marker_store

    episode = str(media_root / "tv" / "Show" / "S01E01.mkv")
    get_marker_store().upsert_file(FileIdentity(episode, 1, 1), duration_ms=1_000_000, season_key=None, is_movie=False)

    resp = _secret_free(client.get("/api/markers/item", query_string={"path": episode}, headers=_api_headers()))

    assert resp.status_code == 200
    rows = {r["server_id"]: r for r in resp.get_json()["servers"]}
    assert (rows["plex-1"]["plan"], rows["plex-1"]["capability_state"]) == ("unknown", "unknown")
    assert rows["plex-1"]["error"] == "Couldn't read this server's Intro & Credits state (RuntimeError)"
    assert (rows["jf-1"]["plan"], rows["jf-1"]["capability_state"], rows["jf-1"]["error"]) == (
        "nothing_to_publish",
        "ready",
        None,
    )


# --------------------------------------------------------------------------- redetect


def test_redetect_creates_a_forced_high_priority_single_file_job(client, servers, media_root, created):
    episode = str(media_root / "tv" / "Show" / "S01E01.mkv")
    resp = client.post("/api/markers/item/redetect", json={"path": episode}, headers=_api_headers())
    assert resp.status_code == 202
    assert resp.get_json() == {"job_id": "job-123"}
    assert created == [
        {
            "library_name": "Intro & Credits: S01E01.mkv",
            "priority": 1,
            "source": "inspector",
            "file_paths": [episode],
            "force": True,
        }
    ]


def test_redetect_clicked_again_while_queued_returns_the_same_job(client, servers, media_root, tmp_path, monkeypatch):
    from media_preview_generator.markers import triggers
    from media_preview_generator.web.jobs import JobManager

    jm = JobManager(config_dir=str(tmp_path / "jobs"))
    monkeypatch.setattr(triggers, "get_job_manager", lambda: jm)
    monkeypatch.setattr(triggers, "start_intro_credits_job_async", lambda job_id: None)
    body = {"path": str(media_root / "tv" / "Show" / "S01E01.mkv")}

    first = client.post("/api/markers/item/redetect", json=body, headers=_api_headers())
    second = client.post("/api/markers/item/redetect", json=body, headers=_api_headers())

    assert (first.status_code, second.status_code) == (202, 202)
    assert second.get_json() == first.get_json()
    (job,) = jm.get_all_jobs()
    assert job.id == first.get_json()["job_id"] and job.priority == 1


@pytest.mark.parametrize(
    "body",
    [
        {"path": "{tmp}/secret.mkv"},
        {"path": "{media}/tv/../../secret.mkv"},
        {"path": "{media}/tv/Show"},
        {"path": 7},
        {},
    ],
)
def test_redetect_invalid_path_is_400(client, servers, media_root, tmp_path, created, body):
    if isinstance(body.get("path"), str):
        body = {"path": body["path"].format(media=media_root, tmp=tmp_path.resolve())}
    resp = client.post("/api/markers/item/redetect", json=body, headers=_api_headers())
    assert resp.status_code == 400
    assert created == []


def test_redetect_non_object_body_is_400(client, servers, created):
    resp = client.post("/api/markers/item/redetect", data="[1]", headers=_api_headers())
    assert resp.status_code == 400
    assert created == []


def test_redetect_refuses_when_config_is_unwritable(client, servers, media_root, created, unwritable_config):
    resp = client.post(
        "/api/markers/item/redetect",
        json={"path": str(media_root / "tv" / "Show" / "S01E01.mkv")},
        headers=_api_headers(),
    )
    assert resp.status_code == 503
    assert created == []


# --------------------------------------------------------------------------- season view


@pytest.fixture
def season_calls(monkeypatch):
    from media_preview_generator.markers import inspect

    calls = []
    monkeypatch.setattr(inspect, "season_payload", lambda path, **kw: calls.append((path, kw)) or {"episodes": []})
    return calls


def test_season_payload_for_an_episode(client, servers, media_root, season_calls):
    episode = str(media_root / "tv" / "Show" / "S01E01.mkv")
    resp = client.get("/api/markers/season", query_string={"path": episode}, headers=_api_headers())
    assert (resp.status_code, resp.get_json()) == (200, {"episodes": []})
    ((path, kwargs),) = season_calls
    assert path == episode and set(kwargs) == {"registry", "store"}


def test_season_payload_never_carries_the_servers_credentials(client, servers, media_root, monkeypatch):
    from media_preview_generator.markers import inspect

    monkeypatch.setattr(inspect, "season_payload", lambda path, **kw: {"message": f"token={PLEX_TOKEN}"})
    episode = str(media_root / "tv" / "Show" / "S01E01.mkv")
    resp = _secret_free(client.get("/api/markers/season", query_string={"path": episode}, headers=_api_headers()))
    assert resp.get_json() == {"message": "token=****"}


@pytest.mark.parametrize(
    ("relative", "error"),
    [("../secret.mkv", "That path isn't a file in any server library."), ("movies/Film/Film.mkv", "Not a TV episode")],
)
def test_season_refuses_other_paths(client, servers, media_root, season_calls, relative, error):
    resp = client.get("/api/markers/season", query_string={"path": str(media_root / relative)}, headers=_api_headers())
    assert (resp.status_code, resp.get_json()) == (400, {"error": error})
    assert season_calls == []


def test_season_without_a_path_is_400(client, servers, season_calls):
    resp = client.get("/api/markers/season", headers=_api_headers())
    assert (resp.status_code, resp.get_json()) == (400, {"error": "That path isn't a file in any server library."})
    assert season_calls == []


def test_season_payload_crash_is_a_json_error_without_details(client, servers, media_root, monkeypatch):
    from media_preview_generator.markers import inspect

    monkeypatch.setattr(inspect, "season_payload", MagicMock(side_effect=RuntimeError(f"db at {PLEX_TOKEN}")))
    resp = _secret_free(
        client.get("/api/markers/season", query_string={"path": str(media_root / "tv" / "Show" / "S01E01.mkv")}, headers=_api_headers())
    )  # fmt: skip
    assert (resp.status_code, resp.get_json()) == (500, {"error": "Couldn't build the Season view for this file"})


def test_season_publish_queues_a_normal_priority_job_for_the_seasons_episodes(client, servers, media_root, created):
    # A flat show folder: Publish for an S01 episode sends S01's episodes, not S02's or the folder.
    show = media_root / "tv" / "Show"
    for name in ("S01E02.mkv", "S02E01.mkv", "S02E02.mkv"):
        (show / name).write_bytes(b"x")
    resp = client.post("/api/markers/season/publish", json={"path": str(show / "S01E02.mkv")}, headers=_api_headers())
    assert (resp.status_code, resp.get_json()) == (202, {"job_id": "job-123"})
    assert created == [
        {
            "library_name": "Intro & Credits: Show · Season 1",
            "priority": 2,
            "source": "inspector_season",
            "file_paths": [str(show / "S01E01.mkv"), str(show / "S01E02.mkv")],
        }
    ]


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ({"path": "MOVIE"}, "Not a TV episode"),
        ({"path": "SECRET"}, "That path isn't a file in any server library."),
        ({}, "That path isn't a file in any server library."),
        ([1], "The request body must be a JSON object with a path"),
    ],
    ids=["movie", "outside-libraries", "no-path", "not-an-object"],
)
def test_season_publish_refuses_other_bodies(client, servers, media_root, tmp_path, created, body, error):
    paths = {"MOVIE": str(media_root / "movies" / "Film" / "Film.mkv"), "SECRET": str(tmp_path / "secret.mkv")}
    if isinstance(body, dict) and "path" in body:
        body = {"path": paths[body["path"]]}
    resp = client.post("/api/markers/season/publish", json=body, headers=_api_headers())
    assert (resp.status_code, resp.get_json(), created) == (400, {"error": error}, [])


def test_season_publish_refuses_when_config_is_unwritable(client, servers, media_root, created, unwritable_config):
    body = {"path": str(media_root / "tv" / "Show" / "S01E01.mkv")}
    resp = client.post("/api/markers/season/publish", json=body, headers=_api_headers())
    assert resp.status_code == 503
    assert created == []


@pytest.mark.parametrize(("found", "reason"), [("/usr/lib/jellyfin-ffmpeg/ffmpeg", ""), (None, "no chromaprint")])
@pytest.mark.parametrize(
    ("text_available", "text_reason"),
    [
        (True, ""),
        (
            False,
            "Needs the text detection model, which the Docker image includes; it isn't at "
            "/app/models/ch_PP-OCRv4_det_infer.onnx",
        ),
    ],
)
def test_local_sources_status(client, servers, monkeypatch, found, reason, text_available, text_reason):
    from media_preview_generator.markers.audio import fingerprint
    from media_preview_generator.markers.credits import textdet_helper

    asked = []
    monkeypatch.setattr(
        fingerprint, "chromaprint_status", lambda configured: asked.append(configured) or (found, reason)
    )
    monkeypatch.setattr(textdet_helper, "text_detection_status", lambda: (text_available, text_reason))
    resp = client.get("/api/markers/sources/local", headers=_api_headers())
    assert resp.get_json() == {
        "season_audio": {"available": found is not None, "ffmpeg": found, "message": reason},
        "credits_text": {"available": text_available, "message": text_reason},
    }
    # The ffmpeg jobs use: jellyfin-ffmpeg, then PATH (config.resolve_ffmpeg_path has no setting to pass).
    assert asked == [None]


@pytest.mark.parametrize("failing", ["season_audio", "credits_text"])
def test_local_sources_keeps_the_other_row_when_one_check_raises(client, servers, monkeypatch, loguru_caplog, failing):
    from media_preview_generator.markers.audio import fingerprint
    from media_preview_generator.markers.credits import textdet_helper

    def boom(*_args):
        raise RuntimeError(f"probe failed token={PLEX_TOKEN}")

    ffmpeg = "/usr/lib/jellyfin-ffmpeg/ffmpeg"
    monkeypatch.setattr(
        fingerprint, "chromaprint_status", boom if failing == "season_audio" else (lambda configured: (ffmpeg, ""))
    )
    monkeypatch.setattr(
        textdet_helper, "text_detection_status", boom if failing == "credits_text" else (lambda: (True, ""))
    )

    resp = _secret_free(client.get("/api/markers/sources/local", headers=_api_headers()))

    assert resp.status_code == 200
    expected = {
        "season_audio": {"available": True, "ffmpeg": ffmpeg, "message": ""},
        "credits_text": {"available": True, "message": ""},
    }
    expected[failing] = {
        "season_audio": {
            "available": None,
            "ffmpeg": None,
            "message": "Couldn't check whether season audio can run here",
        },
        "credits_text": {"available": None, "message": "Couldn't check whether credit text can run here"},
    }[failing]
    assert resp.get_json() == expected
    assert "RuntimeError" in loguru_caplog.text and PLEX_TOKEN not in loguru_caplog.text


# --------------------------------------------------------------------------- auth


def test_every_route_needs_authentication(app, servers, created):
    client = app.test_client()
    routes = [
        (method, re.sub(r"<[^>]+>", "plex-1", rule.rule))
        for rule in app.url_map.iter_rules()
        if rule.rule.startswith("/api/markers")
        for method in sorted(rule.methods - {"HEAD", "OPTIONS"})
    ]
    assert routes

    answered = {
        (method, url): client.open(url, method=method, json={"path": "/x"}).status_code for method, url in routes
    }

    assert {route: status for route, status in answered.items() if status != 401} == {}
    assert created == []


def test_bearer_token_is_accepted(app, servers, monkeypatch):
    from media_preview_generator.markers import inspect

    monkeypatch.setattr(inspect, "server_status_payload", lambda server, config: {"ok": True})
    resp = app.test_client().get("/api/markers/servers/plex-1/status", headers=_api_headers())
    assert resp.status_code == 200


# --------------------------------------------------------------------------- plugin install forgets the capability


@pytest.mark.parametrize("route", ["install-plugin", "uninstall-plugin"])
@pytest.mark.parametrize("outcome", ["ok", "raises"])
def test_plugin_install_routes_forget_the_cached_capability(client, servers, monkeypatch, route, outcome):
    from media_preview_generator.markers import inspect
    from media_preview_generator.servers.base import ServerType
    from media_preview_generator.servers.jellyfin import JellyfinServer
    from tests.markers.fakes import server_config

    def plugin_call(self):
        if outcome == "raises":
            raise RuntimeError("Jellyfin said no")
        return {"ok": True, "steps": [], "error": ""}

    monkeypatch.setattr(JellyfinServer, route.replace("-", "_"), plugin_call)
    jf, plex = server_config("jf-1", ServerType.JELLYFIN), server_config("plex-1", ServerType.PLEX)
    for cfg in (jf, plex):
        inspect._CAPABILITY_CACHE.get(cfg, "status", lambda: {"state": "ready", "message": "", "details": {}})
    resp = client.post(f"/api/servers/jf-1/{route}", headers=_api_headers())
    assert resp.status_code == 200
    expected = {"ok": True, "steps": [], "error": ""} if outcome == "ok" else {"ok": False, "error": "Jellyfin said no"}
    assert resp.get_json() == expected
    # Only the changed server's answer is dropped, so only its status is checked again.
    checked: list[str] = []
    for cfg in (jf, plex):
        inspect._CAPABILITY_CACHE.get(cfg, "status", lambda cfg=cfg: checked.append(cfg.id))
    assert checked == ["jf-1"]


@pytest.mark.parametrize(
    ("answer", "manual"),
    [
        ({"ok": True, "steps": [{"step": "catalog", "ok": True, "detail": "listed"}], "error": "", "manual": False}, False),
        ({"ok": False, "steps": [], "error": "install it by hand", "manual": True}, True),
    ],
    ids=["catalog", "by-hand"],
)  # fmt: skip
def test_emby_plugin_install_answers_the_clients_result_and_forgets_the_capability(
    client, servers, monkeypatch, answer, manual
):
    from media_preview_generator.markers import inspect
    from media_preview_generator.servers.base import ServerType
    from media_preview_generator.servers.emby import EmbyServer
    from tests.markers.fakes import server_config

    calls = []
    monkeypatch.setattr(EmbyServer, "install_plugin", lambda self: calls.append(self.id) or answer)
    emby = server_config("emby-1", ServerType.EMBY)
    inspect._CAPABILITY_CACHE.get(emby, "status", lambda: {"state": "needs_plugin", "message": "", "details": {}})
    resp = client.post("/api/servers/emby-1/install-plugin", headers=_api_headers())
    assert resp.status_code == 200
    assert resp.get_json() == answer and resp.get_json()["manual"] is manual
    assert calls == ["emby-1"]
    again = {"state": "ready", "message": "", "details": {}}
    assert inspect._CAPABILITY_CACHE.get(emby, "status", lambda: again) == again  # checked again, not the old answer


def test_plugin_install_is_refused_for_plex(client, servers, monkeypatch):
    resp = client.post("/api/servers/plex-1/install-plugin", headers=_api_headers())
    assert resp.status_code == 400
    assert resp.get_json() == {"ok": False, "error": "plugin install is for Jellyfin and Emby servers"}


# --------------------------------------------------------------------------- the Plex marker agent


def test_the_status_payload_names_the_agent_but_never_its_key(client, servers, monkeypatch):
    from media_preview_generator.markers import inspect

    # Only the settings half is under test here; the capability check itself needs a live Plex.
    monkeypatch.setattr(inspect, "_preview_capability", lambda server, config, settings: {"state": "ready"})
    resp = _secret_free(client.get("/api/markers/servers/plex-1/status", headers=_api_headers()))
    agent = resp.get_json()["settings"]["plex"]["agent"]
    assert agent == {
        "enabled": True,
        "node_id": "n1",
        "node_name": "Plex box",
        "url": "http://plex-host.lan:9494",
        "has_token": True,
    }


@pytest.mark.parametrize(
    ("query", "forgets"),
    [("", False), ("?refresh=1", True), ("?refresh=0", False), ("?refresh=true", True)],
    ids=["no-param", "refresh-1", "refresh-0", "refresh-true"],
)
def test_check_again_drops_the_cached_answer_first(client, servers, monkeypatch, query, forgets):
    # The Edit tab's "Check again" button exists to ask the agent again, not to re-read a few-seconds-old answer.
    from media_preview_generator.markers import inspect

    calls = []

    def payload(server, config):
        calls.append("payload")
        return {"server_id": config.id}

    monkeypatch.setattr(inspect, "forget_capability", lambda server_id: calls.append(f"forget {server_id}"))
    monkeypatch.setattr(inspect, "server_status_payload", payload)
    resp = client.get(f"/api/markers/servers/plex-1/status{query}", headers=_api_headers())
    assert resp.status_code == 200
    assert calls == (["forget plex-1", "payload"] if forgets else ["payload"])
