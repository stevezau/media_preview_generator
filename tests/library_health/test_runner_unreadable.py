"""What the runner hands the counters about files and results that can't be read, on every server type."""

import os
import sqlite3
from functools import partial
from unittest.mock import MagicMock

import pytest
import requests

from media_preview_generator.library_health.models import Cell, CellState, Feature, LibraryResult, ServerResult
from media_preview_generator.library_health.runner import HealthRunner
from media_preview_generator.library_health.store import HealthStore
from media_preview_generator.markers.store import MarkerStore
from media_preview_generator.servers._embyish import EmbyApiClient
from media_preview_generator.servers.base import Library, ServerConfig, ServerType

from .plex_fixture import FakeLocalDb, build_plex_db

_MARKERS_ON = {"enabled": True, "library_ids": None, "plex": {"db_write_confirmed_at": "2026-01-01"}}
_SERVER_TYPES = [ServerType.PLEX, ServerType.EMBY, ServerType.JELLYFIN]


@pytest.fixture
def video(tmp_path):
    path = tmp_path / "e.mkv"
    path.write_bytes(b"broken")
    return str(path)


@pytest.fixture
def store(tmp_path):
    return HealthStore(str(tmp_path / "library_health.db"))


@pytest.fixture
def check(tmp_path, monkeypatch, video, store):
    """Runs one real check of a server whose TV library holds ``video``, with nothing made for it yet."""
    from media_preview_generator.library_health import plex

    db_path = tmp_path / "plex.db"
    part = {"file": video, "hash": None, "extra_data": None, "audio": []}
    episode = {"section": 2, "type": 4, "title": "Pilot", "show": "Show", "season_index": 1, "index": 1}
    build_plex_db(db_path, [{**episode, "parts": [part], "tags": []}])
    monkeypatch.setattr(plex, "_open_db", lambda _cfg: FakeLocalDb(db_path))

    def run(server_type: ServerType, markers_db: str) -> tuple[HealthRunner, ServerResult]:
        cfg = ServerConfig(
            id="s1",
            type=server_type,
            name="Server",
            enabled=True,
            url="http://x",
            auth={},
            libraries=[Library(id="2", name="TV", remote_paths=("/",), enabled=True, kind="show")],
            output={"plex_config_folder": str(tmp_path / "plex")},
            markers=_MARKERS_ON,
        )
        response = MagicMock(spec=requests.Response)
        response.json.return_value = {"Items": [{"Id": "i1", "Name": "Pilot", "Path": video}], "TotalRecordCount": 1}
        server = MagicMock()
        server._request.return_value = response
        server.iter_items = partial(EmbyApiClient.iter_items, server)
        server._get_json_object = partial(EmbyApiClient._get_json_object, server)
        server.get_media_segments.return_value = []
        registry = MagicMock()
        registry.configs.return_value = [cfg]
        registry.get.return_value = server
        runner = HealthRunner(store, registry_factory=lambda: registry, markers_db_path=lambda: markers_db)
        runner.start_check()
        runner.wait(10)
        [result] = store.load()
        return runner, result

    return run


def _nothing_found_for(path: str, db: str) -> None:
    MarkerStore(db).close()
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO files (id, canonical_path, size, mtime_ns, updated_at) VALUES (1, ?, 1, 1, 'now')", (path,)
    )
    conn.execute(
        "INSERT INTO decisions (file_id, type, status, reason, settings_fingerprint, decided_at) "
        "VALUES (1, 'intro', 'no_evidence', '', 'fp', 'now')"
    )
    conn.commit()
    conn.close()


@pytest.mark.parametrize("server_type", _SERVER_TYPES)
def test_recorded_failures_and_nothing_found_answers_reach_every_counter(check, store, video, tmp_path, server_type):
    info = os.stat(video)
    for feature in (Feature.PREVIEWS, Feature.CREDITS):
        store.record_failure(feature, video, info.st_size, info.st_mtime_ns, "no frames")
    markers_db = str(tmp_path / "markers.db")
    _nothing_found_for(video, markers_db)

    _runner, result = check(server_type, markers_db)

    cells = result.libraries[0].cells
    assert (cells[Feature.PREVIEWS].cant_do, cells[Feature.PREVIEWS].todo) == (1, 0)
    assert (cells[Feature.CREDITS].cant_do, cells[Feature.CREDITS].todo) == (1, 0)
    assert (cells[Feature.INTRO].nothing_found, cells[Feature.INTRO].todo) == (1, 0)


@pytest.mark.parametrize("server_type", _SERVER_TYPES)
def test_a_damaged_markers_db_keeps_the_last_good_intro_and_credits_numbers(check, store, tmp_path, server_type):
    old = {f: Cell(CellState.COUNTED, total=9, done=4, nothing_found=5) for f in (Feature.INTRO, Feature.CREDITS)}
    store.replace_server(
        ServerResult("s1", "Server", server_type.value, [LibraryResult("2", "TV", "show", 9, old)], [])
    )
    damaged = tmp_path / "markers.db"
    damaged.write_bytes(b"not a database at all" * 100)

    runner, result = check(server_type, str(damaged))

    cells = result.libraries[0].cells
    for feature in (Feature.INTRO, Feature.CREDITS):
        cell = cells[feature]
        assert (cell.state, cell.total, cell.done, cell.nothing_found) == (CellState.ERROR, 9, 4, 5), feature
        assert "Intro & Credits results" in cell.reason
    # The rest of the check went ahead.
    assert (cells[Feature.PREVIEWS].state, cells[Feature.PREVIEWS].todo) == (CellState.COUNTED, 1)
    assert (runner.last_error(), runner.server_error("s1")) == ("", "")
