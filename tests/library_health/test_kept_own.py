"""A file whose server shows its own marker, because it is set to keep it, never counts as older there."""

from __future__ import annotations

import sqlite3
from unittest.mock import MagicMock

import pytest

from media_preview_generator.library_health import plex
from media_preview_generator.library_health import runner as runner_module
from media_preview_generator.library_health.models import CellState, Feature
from media_preview_generator.library_health.runner import HealthRunner
from media_preview_generator.library_health.store import HealthStore
from media_preview_generator.marker_types import FileIdentity, MarkerType, Source
from media_preview_generator.markers.audio.season_files import SEASON_AUDIO_ANSWER_VERSION
from media_preview_generator.markers.credits.detector_due import CREDITS_TEXT_VERSION
from media_preview_generator.markers.store import MarkerStore
from media_preview_generator.servers.base import Library, ServerConfig, ServerType
from tests.library_health.embyish_fixture import FakeEmbyishServer, embyish_item
from tests.library_health.plex_fixture import FakeLocalDb, _episode, build_plex_db
from tests.library_health.runner_helpers import FakeRegistry

SERVER_ID = "s1"
FILES = ["/media/f1.mkv", "/media/f2.mkv"]
_PLEX = {"db_write_confirmed_at": "2026-09-13T00:00:00+00:00"}
KEEP = {
    ServerType.PLEX: {"plex": {**_PLEX, "on_plex_redetect": "keep_plex"}},
    ServerType.EMBY: {"emby": {"on_emby_redetect": "keep_emby"}},
    ServerType.JELLYFIN: {"emby": {"on_emby_redetect": "keep_emby"}},
}
RESTORE = {
    ServerType.PLEX: {"plex": {**_PLEX, "on_plex_redetect": "restore"}},
    ServerType.EMBY: {"emby": {"on_emby_redetect": "restore"}},
}


@pytest.fixture
def markers_db(tmp_path):
    """A markers.db where an earlier version answered both files' intro and credits."""
    store = MarkerStore(str(tmp_path / "markers.db"))
    for path in FILES:
        rec = store.upsert_file(FileIdentity(path, 1, 1), duration_ms=1_500_000, season_key=None, is_movie=False)
        store.replace_evidence(rec.id, Source.SEASON_AUDIO, [], version=SEASON_AUDIO_ANSWER_VERSION - 1)
        store.replace_evidence(rec.id, Source.CREDITS_TEXT, [], version=CREDITS_TEXT_VERSION - 1)
    store.close()
    return store.db_path


def _keep_items(db_path, server_id, item_id, *types):
    store = MarkerStore(db_path)
    store.set_item_publish_state(server_id, item_id, [], "written", kept_types=types)
    store.close()


def _server(server_type, tmp_path, monkeypatch):
    """Two episodes that have an intro and credits on the server, and the id of the first."""
    if server_type is ServerType.PLEX:
        db = tmp_path / "plex.db"
        build_plex_db(db, [_episode(f"E{n}", path, tags=["intro", "credits"]) for n, path in enumerate(FILES)])
        monkeypatch.setattr(plex, "_open_db", lambda _cfg: FakeLocalDb(db))
        return MagicMock(), "3"  # the show and the season take the ids before it
    chapters = [{"MarkerType": "IntroStart"}, {"MarkerType": "CreditsStart"}]
    segments = [{"Type": "Intro"}, {"Type": "Outro"}]
    server = FakeEmbyishServer(
        [embyish_item(1, Chapters=chapters), embyish_item(2, Chapters=chapters)],
        segments={"i1": segments, "i2": segments},
    )
    return server, "i1"


def _check(tmp_path, markers_db, server_type, server, markers):
    cfg = ServerConfig(
        id=SERVER_ID,
        type=server_type,
        name="Server",
        enabled=True,
        url="http://x",
        auth={},
        libraries=[Library(id="2", name="TV", remote_paths=(), enabled=False, kind="show")],
        output={"plex_config_folder": str(tmp_path / "plex")},
        markers={"enabled": True, "library_ids": None, **markers},
    )
    store = HealthStore(str(tmp_path / "health.db"))
    runner = HealthRunner(
        store, registry_factory=lambda: FakeRegistry([(cfg, server)]), markers_db_path=lambda: markers_db
    )
    runner.start_check()
    runner.wait(5)
    cells = store.load()[0].libraries[0].cells
    return {feature: (cells[feature].done, cells[feature].older) for feature in (Feature.INTRO, Feature.CREDITS)}


@pytest.mark.parametrize("server_type", [ServerType.PLEX, ServerType.EMBY])
@pytest.mark.parametrize("keeps", [True, False], ids=["keep", "restore"])
def test_a_kept_type_is_left_out_only_while_the_server_keeps_its_own(
    tmp_path, monkeypatch, markers_db, server_type, keeps
):
    server, first = _server(server_type, tmp_path, monkeypatch)
    _keep_items(markers_db, SERVER_ID, first, MarkerType.INTRO)

    found = _check(tmp_path, markers_db, server_type, server, (KEEP if keeps else RESTORE)[server_type])

    assert found == {Feature.INTRO: (2, 1 if keeps else 2), Feature.CREDITS: (2, 2)}


def test_jellyfin_never_keeps_its_own(tmp_path, monkeypatch, markers_db):
    server, first = _server(ServerType.JELLYFIN, tmp_path, monkeypatch)
    _keep_items(markers_db, SERVER_ID, first, MarkerType.INTRO, MarkerType.CREDITS)

    found = _check(tmp_path, markers_db, ServerType.JELLYFIN, server, KEEP[ServerType.JELLYFIN])

    assert found == {Feature.INTRO: (2, 2), Feature.CREDITS: (2, 2)}


@pytest.mark.parametrize("server_type", [ServerType.PLEX, ServerType.EMBY])
def test_another_servers_kept_item_changes_nothing(tmp_path, monkeypatch, markers_db, server_type):
    server, first = _server(server_type, tmp_path, monkeypatch)
    _keep_items(markers_db, "other", first, MarkerType.INTRO, MarkerType.CREDITS)

    found = _check(tmp_path, markers_db, server_type, server, KEEP[server_type])

    assert found == {Feature.INTRO: (2, 2), Feature.CREDITS: (2, 2)}


def test_kept_items_that_cant_be_read_keep_the_last_older_count(tmp_path, monkeypatch, markers_db, loguru_caplog):
    server, first = _server(ServerType.PLEX, tmp_path, monkeypatch)
    _keep_items(markers_db, SERVER_ID, first, MarkerType.INTRO)
    _check(tmp_path, markers_db, ServerType.PLEX, server, KEEP[ServerType.PLEX])
    monkeypatch.setattr(runner_module, "kept_items", MagicMock(side_effect=sqlite3.OperationalError("locked")))

    found = _check(tmp_path, markers_db, ServerType.PLEX, server, KEEP[ServerType.PLEX])

    assert found == {Feature.INTRO: (2, 1), Feature.CREDITS: (2, 2)}
    cells = HealthStore(str(tmp_path / "health.db")).load()[0].libraries[0].cells
    assert cells[Feature.INTRO].state is CellState.COUNTED
    assert loguru_caplog.text.count("results of earlier versions") == 1
