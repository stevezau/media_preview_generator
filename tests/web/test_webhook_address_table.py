"""One table over every webhook address: the same payloads to each, and everything that comes out.

Each row of ``tests/data/webhook_address_table.json`` is one delivery (address and payload) with the answer, the jobs
as they were created and as they started, the webhook history, the Intro & Credits and audio jobs asked for, the early
library refreshes and the server card. The media servers' own APIs are the only stand-ins below the app.

Set ``MPG_WRITE_WEBHOOK_TABLE=1`` to write the file again after a change that is meant to alter an address.
"""

from __future__ import annotations

import io
import json
import os
import re
import threading
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.web import webhook_batching, webhook_history
from media_preview_generator.web.jobs import get_job_manager
from media_preview_generator.web.settings_manager import get_settings_manager

pytest_plugins = ["tests.helpers.webhook_fixtures"]

SHARED_FLASK_APP = True
_TOKEN = "table-token-12345678"
_NOW = datetime.now(UTC)
_TABLE = Path(__file__).parents[1] / "data" / "webhook_address_table.json"

_ADDRESSES = [
    "radarr",
    "sonarr",
    "sportarr",
    "custom",
    "plex",
    "incoming",
    "server/plex-1",
    "server/emby-1",
    "server/jelly-1",
    "server/nope",
]


def _library(root: str) -> list[dict]:
    return [{"id": "1", "name": "Library", "remote_paths": [root], "enabled": True}]


_SERVERS = [
    {
        "id": "plex-1",
        "type": "plex",
        "name": "Plex One",
        "enabled": True,
        "url": "http://plex-1:32400",
        "server_identity": "mid-plex",
        "auth": {"token": "t"},
        "libraries": _library("/data"),
    },
    {
        "id": "emby-1",
        "type": "emby",
        "name": "Emby One",
        "enabled": True,
        "url": "http://emby-1:8096",
        "server_identity": "mid-emby",
        "auth": {"method": "api_key", "api_key": "k"},
        "libraries": _library("/data"),
    },
    {
        "id": "jelly-1",
        "type": "jellyfin",
        "name": "Jelly One",
        "enabled": True,
        "url": "http://jelly-1:8096",
        "server_identity": "mid-jelly",
        "auth": {"method": "api_key", "api_key": "k"},
        "libraries": _library("/data"),
    },
]


def _multipart(event: dict, *, as_field: bool = False) -> dict:
    text = json.dumps(event)
    part = text if as_field else (io.BytesIO(text.encode()), "payload.json")
    return {"data": {"payload": part}, "content_type": "multipart/form-data"}


def _plex(event: str = "library.new", uuid: str = "mid-plex", **metadata) -> dict:
    return {"event": event, "Server": {"uuid": uuid}, "Metadata": metadata}


_INLINE = {"Media": [{"Part": [{"file": "/data/movies/Inline (2020)/Inline.mkv"}]}]}


def _json(body) -> dict:
    return {"data": json.dumps(body), "content_type": "application/json"}


_RADARR = {
    "eventType": "Download",
    "movie": {"title": "Movie", "folderPath": "/data/movies/Movie (2020)"},
    "movieFile": {"id": 7, "relativePath": "Movie.mkv"},
    "deletedFiles": [{"relativePath": "Old.mkv"}],
}
_SONARR = {
    "eventType": "Download",
    "downloadId": "d1",
    "series": {"title": "Show", "path": "/data/tv/Show"},
    "episodes": [{"seasonNumber": 1, "episodeNumber": 2}],
    "episodeFile": {"id": 8, "path": "/data/tv/Show/S01E02.mkv"},
}
_IMPORT_COMPLETE = {
    "eventType": "Download",
    "series": {"title": "Show", "path": "/data/tv/Show"},
    "episodeFiles": [{"relativePath": "S01E01.mkv"}, {"relativePath": "S01E03.mkv"}],
}
_CUSTOM = {"file_paths": ["/data/tv/a.mkv", "/data/tv/b.mkv"], "title": "Two"}

_PAYLOADS: dict[str, dict] = {
    "radarr-download": _json(_RADARR),
    "radarr-grab": _json({"eventType": "Grab", "movie": {"title": "Movie"}}),
    "radarr-no-path": _json({"eventType": "Download", "movie": {"title": "Movie"}}),
    "sonarr-download": _json(_SONARR),
    "sonarr-import-complete": _json(_IMPORT_COMPLETE),
    "sportarr-flat": _json({"eventType": "Download", "eventTitle": "Race", "filePath": "/data/tv/race.mkv"}),
    "arr-test": _json({"eventType": "Test"}),
    "custom-files": _json(_CUSTOM),
    "custom-one-regenerate": _json({"file_path": "/data/tv/a.mkv", "regenerate": True}),
    "path": _json({"path": "/data/tv/c.mkv"}),
    "path-outside-libraries": _json({"path": "/elsewhere/c.mkv"}),
    "plex-inline": _multipart(_plex(ratingKey="11", type="movie", title="Inline", year=2020, **_INLINE)),
    "plex-lookup": _multipart(_plex(ratingKey="12", type="movie", title="Looked")),
    "plex-lookup-as-field": _multipart(_plex(ratingKey="12", type="movie", title="Looked"), as_field=True),
    "plex-raw-json": _json(_plex(ratingKey="12", type="movie", title="Looked")),
    "plex-show": _multipart(_plex(ratingKey="20", type="show", title="Show")),
    "plex-episode": _multipart(
        _plex(ratingKey="21", type="episode", title="Pilot", grandparentTitle="Show", parentIndex=1, index=1)
    ),
    "plex-unknown-item": _multipart(_plex(ratingKey="99", type="movie", title="Gone")),
    "plex-no-rating-key": _multipart(_plex(type="movie", title="Keyless")),
    "plex-other-server": _multipart(_plex(uuid="mid-friend", ratingKey="12", type="movie", title="Friend")),
    "plex-play": _multipart(_plex("media.play", ratingKey="12")),
    "plex-test-ping": _multipart({"event": "test.ping"}),
    "plex-bad-json": {"data": {"payload": "{nope"}, "content_type": "multipart/form-data"},
    "jellyfin-added": _json({"NotificationType": "ItemAdded", "ItemId": "j1", "ServerId": "mid-jelly"}),
    "emby-new": _json({"Event": "library.new", "Item": {"Id": "e1"}, "Server": {"Id": "mid-emby"}}),
    "emby-test": _json({"Event": "system.webhooktest", "Server": {"Id": "mid-emby"}}),
    "unknown-body": _json({"random": 1}),
    "not-json": {"data": "not json", "content_type": "application/json"},
    "empty": {"data": "", "content_type": "application/json"},
}


def _plex_item(files: list[str], **fields):
    item = MagicMock(media=[MagicMock(parts=[MagicMock(file=f) for f in files])])
    for name, value in fields.items():
        setattr(item, name, value)
    return item


def _fetch_item(key: int):
    from plexapi.exceptions import NotFound

    episode = dict(type="episode", grandparentTitle="Show", parentIndex=1)
    one = _plex_item(["/data/tv/Show/S01E01.mkv"], ratingKey=21, title="Pilot", index=1, **episode)
    two = _plex_item(["/data/tv/Show/S01E02.mkv"], ratingKey=22, title="Second", index=2, **episode)
    if key == 12:
        return _plex_item(
            ["/data/movies/Looked (2021)/Looked.mkv", "/data/movies/Looked (2021)/Looked 4k.mkv"],
            ratingKey=12,
            type="movie",
            title="Looked",
            year=2021,
            grandparentTitle="",
        )
    if key == 20:
        show = _plex_item([], ratingKey=20, type="show", title="Show", grandparentTitle="")
        show.episodes.return_value = [one, two]
        return show
    if key == 21:
        return one
    raise NotFound("no such item")


class _Recorder:
    """What a delivery leaves behind outside the answer."""

    def __init__(self) -> None:
        self.timers: list[tuple] = []
        self.markers: list[dict] = []
        self.refreshes: list[list[str]] = []
        self.started: dict[str, dict] = {}
        self.ids: dict[str, str] = {}

    def timer(self, delay, function, args=None, kwargs=None):
        if args:
            self.timers.append((function, args[0]))
        return MagicMock()

    def submit(self, **kwargs):
        self.markers.append(kwargs)
        return []

    def refresh(self, server, *, item_id, remote_path):
        self.refreshes.append([server.id, remote_path])
        return True

    def start(self, job_id, config):
        self.started[job_id] = config

    def normalise(self, value):
        """Job ids differ from run to run: name them by the order they were created in."""
        text = json.dumps(value, sort_keys=True)
        for job_id, name in self.ids.items():
            text = text.replace(job_id, name).replace(job_id[:8], name)
        return json.loads(re.sub(r"(started|ignored) (\d+)s ago", r"\1 Ns ago", text))


class _StoppedClock(datetime):
    """The time the deliveries arrive: a wait measured on a running clock is a second short on a slow machine."""

    @classmethod
    def now(cls, tz: tzinfo | None = None) -> datetime:
        return _NOW.astimezone(tz)


@pytest.fixture
def world(shared_flask_app, clean_webhook_state, monkeypatch):
    seen = _Recorder()
    monkeypatch.setattr(webhook_batching, "datetime", _StoppedClock)
    settings = get_settings_manager()
    settings.set("media_servers", _SERVERS)
    settings.set("webhook_secret", _TOKEN)
    settings.set("webhook_enabled", True)
    settings.set("webhook_delay", 60)
    settings.set("webhook_retry_count", 3)
    settings.set("webhook_retry_delay", 45)
    webhook_history._server_contact.clear()
    plex = MagicMock()
    plex.fetchItem.side_effect = _fetch_item
    monkeypatch.setattr("media_preview_generator.servers.plex_client.plex_server", lambda *a, **kw: plex)
    monkeypatch.setattr(
        "media_preview_generator.servers.plex_client.retry_plex_call", lambda fn, *a, **kw: fn(*a, **kw)
    )
    for vendor in ("Emby", "Jellyfin"):
        monkeypatch.setattr(
            f"media_preview_generator.servers.{vendor.lower()}.{vendor}Server.resolve_item_to_remote_paths",
            lambda self, item_id, vendor=vendor: [(item_id, f"/data/movies/{vendor} (2022)/{vendor}.mkv")],
        )
    for name in ("plex.PlexServer", "emby.EmbyServer", "jellyfin.JellyfinServer"):
        monkeypatch.setattr(
            f"media_preview_generator.servers.{name}.trigger_refresh",
            lambda self, *, item_id, remote_path: seen.refresh(self, item_id=item_id, remote_path=remote_path),
        )
    monkeypatch.setattr("media_preview_generator.markers.triggers.submit_webhook_jobs", seen.submit)
    monkeypatch.setattr("media_preview_generator.jobs.start.start_job_async", seen.start)
    with patch.object(threading, "Timer", side_effect=seen.timer):
        yield shared_flask_app.test_client(), seen


def _join_refreshes() -> None:
    for thread in threading.enumerate():
        if thread.name.startswith("early-scan-"):
            thread.join(timeout=10)


def _wait_s(config: dict) -> int | None:
    if "webhook_fire_at" not in config:
        return None
    return round(datetime.fromisoformat(config["webhook_fire_at"]).timestamp() - _NOW.timestamp())


def _job_view(job, seen: _Recorder) -> dict:
    seen.ids.setdefault(job.id, f"job{len(seen.ids) + 1}")
    config = dict(job.config)
    wait = _wait_s(config)
    for volatile in ("webhook_fire_at", "webhook_batch_opened_at"):
        config.pop(volatile, None)
    return {
        "name": job.library_name,
        "status": job.status.value,
        "kind": job.kind,
        "priority": job.priority,
        "server": [job.server_id, job.server_name, job.server_type],
        "wait_s": wait,
        "config": config,
    }


def _history() -> list[dict]:
    return [{k: v for k, v in entry.items() if k != "timestamp"} for entry in webhook_history.webhook_history]


def _deliver(client, seen: _Recorder, address: str, payload: str, query: str = "") -> dict:
    spec = dict(_PAYLOADS[payload])
    if isinstance(spec["data"], dict):
        part = spec["data"]["payload"]
        if isinstance(part, tuple):
            spec["data"] = {"payload": (io.BytesIO(part[0].getvalue()), part[1])}
    response = client.post(f"/api/webhooks/{address}{query}", headers={"X-Auth-Token": _TOKEN}, **spec)
    _join_refreshes()
    jobs = sorted(get_job_manager().get_all_jobs(), key=lambda job: job.created_at)
    for job in jobs:
        seen.ids.setdefault(job.id, f"job{len(seen.ids) + 1}")
    body = response.get_json(silent=True)
    return {"status": response.status_code, "body": body}


def _outcome(client, seen: _Recorder, deliveries: list[tuple[str, str, str]]) -> dict:
    answers = [_deliver(client, seen, *delivery) for delivery in deliveries]
    jobs = sorted(get_job_manager().get_all_jobs(), key=lambda job: job.created_at)
    created = [_job_view(job, seen) for job in jobs]
    at_receipt = _history()
    contact = {
        server["id"]: {
            outcome: entry and entry["detail"]
            for outcome, entry in webhook_history.get_server_contact(server["id"]).items()
        }
        for server in _SERVERS
    }
    # Let every wait end, as its timer would.
    for function, key in list(seen.timers):
        function(key)
    started = {seen.ids[job_id]: config for job_id, config in seen.started.items()}
    return seen.normalise(
        {
            "answers": answers,
            "jobs": created,
            "history": at_receipt,
            "started": started,
            "history_after": _history()[len(at_receipt) :],
            "other_jobs": seen.markers,
            "refreshes": sorted(seen.refreshes),
            "contact": {server: seen_ for server, seen_ in contact.items() if any(seen_.values())},
        }
    )


def _single_deliveries() -> dict[str, list[tuple[str, str, str]]]:
    return {f"{address} {payload}": [(address, payload, "")] for address in _ADDRESSES for payload in _PAYLOADS}


def _sequences() -> dict[str, list[tuple[str, str, str]]]:
    """Query parameters, repeats and files that arrive close together."""
    cases: dict[str, list[tuple[str, str, str]]] = {}
    for address, payload in [
        ("radarr", "radarr-download"),
        ("sonarr", "sonarr-download"),
        ("sportarr", "sportarr-flat"),
        ("custom", "custom-files"),
        ("plex", "plex-lookup"),
        ("incoming", "plex-lookup"),
        ("incoming", "path"),
        ("server/plex-1", "plex-lookup"),
        ("server/emby-1", "emby-new"),
    ]:
        for query in ("?delay=30", "?delay=0", "?regenerate=true", "?server_id=plex-1", "?server_id=emby-1"):
            cases[f"{address} {payload} {query}"] = [(address, payload, query)]
        cases[f"{address} {payload} ?server_id=gone"] = [(address, payload, "?server_id=gone")]
        cases[f"{address} {payload} twice"] = [(address, payload, "")] * 2
    for address, first, second in [
        ("radarr", "radarr-download", "radarr-download"),
        ("sonarr", "sonarr-download", "sonarr-import-complete"),
        ("sonarr", "sonarr-import-complete", "sonarr-download"),
        ("custom", "custom-files", "custom-one-regenerate"),
        ("plex", "plex-inline", "plex-episode"),
        ("incoming", "path", "custom-files"),
        ("incoming", "sonarr-download", "sonarr-import-complete"),
        ("incoming", "plex-inline", "plex-episode"),
        ("server/plex-1", "plex-inline", "plex-episode"),
    ]:
        cases[f"{address} {first} then {second}"] = [(address, first, ""), (address, second, "")]
    cases["radarr then incoming"] = [("radarr", "radarr-download", ""), ("incoming", "radarr-download", "")]
    cases["plex then incoming"] = [("plex", "plex-lookup", ""), ("incoming", "plex-lookup", "")]
    return cases


def _switched_off() -> dict[str, list[tuple[str, str, str]]]:
    payloads = ("radarr-download", "radarr-grab", "custom-files", "plex-lookup", "plex-play", "plex-test-ping")
    payloads += ("emby-new", "emby-test", "arr-test", "unknown-body", "not-json")
    return {f"off {address} {payload}": [(address, payload, "")] for address in _ADDRESSES for payload in payloads}


_CASES = {**_single_deliveries(), **_sequences(), **_switched_off()}
_written: dict[str, dict] = {}


@pytest.fixture(scope="module")
def table():
    writing = os.environ.get("MPG_WRITE_WEBHOOK_TABLE") == "1"
    yield {} if writing else json.loads(_TABLE.read_text())
    if writing:
        lines = [f"{json.dumps(name)}: {json.dumps(_written[name], sort_keys=True)}" for name in _CASES]
        _TABLE.write_text("{\n" + ",\n".join(lines) + "\n}\n")


@pytest.mark.parametrize("name", _CASES)
def test_every_address_answers_each_payload_as_the_table_says(world, table, name):
    client, seen = world
    if name.startswith("off "):
        get_settings_manager().set("webhook_enabled", False)

    outcome = _outcome(client, seen, _CASES[name])

    if os.environ.get("MPG_WRITE_WEBHOOK_TABLE") == "1":
        _written[name] = outcome
    else:
        assert outcome == table[name]


@pytest.mark.parametrize("address", _ADDRESSES)
@pytest.mark.parametrize(
    "headers",
    [{}, {"X-Auth-Token": "wrong"}, {"Authorization": f"Bearer {_TOKEN}"}],
    ids=["none", "wrong", "bearer"],
)
def test_every_address_signs_in_the_same_way(world, address, headers):
    client, _seen = world

    response = client.post(f"/api/webhooks/{address}", headers=headers, **_json({"eventType": "Test"}))

    if headers.get("Authorization"):
        assert response.status_code != 401
    else:
        assert (response.status_code, response.get_json()) == (401, {"error": "Authentication required"})
    assert client.post(f"/api/webhooks/{address}?token={_TOKEN}", **_json({"eventType": "Test"})).status_code != 401


def test_the_table_reaches_both_ways_of_queueing():
    """A table of nothing but refusals would stay green through any change."""
    table = json.loads(_TABLE.read_text())

    modes = {job["config"].get("webhook_delay_mode") for row in table.values() for job in row["jobs"]}

    assert modes >= {None, "vendor"}
    assert any(len(job["config"]["webhook_paths"]) > 1 for row in table.values() for job in row["jobs"])
    assert any(row["refreshes"] for row in table.values())
