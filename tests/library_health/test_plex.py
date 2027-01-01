"""Tests for library_health.plex."""

import json
import os
import tracemalloc
import unicodedata
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from dataclasses import replace
from functools import partial
from unittest.mock import MagicMock

import pytest
import requests
from loguru import logger

from media_preview_generator.library_health import plex
from media_preview_generator.library_health.models import CellState, CheckCancelled, Feature
from media_preview_generator.loudness import undecodable
from media_preview_generator.loudness.analyze import ANALYSIS_VERSION, ln_fields
from media_preview_generator.loudness.plex_db import VERSION_FIELD
from media_preview_generator.markers.publishers.plex_chapters import chapter_images_folder, chapter_manifest_path
from media_preview_generator.output.plex_bundle import PlexBundleAdapter
from media_preview_generator.plex_db.codec import encode_extra_data
from media_preview_generator.plex_db.database import LocalPlexDb
from media_preview_generator.plex_db.errors import PublishError
from media_preview_generator.plex_db.remote import RemotePlexDb
from media_preview_generator.servers import plex_library
from media_preview_generator.servers.base import Library
from media_preview_generator.servers.plex import PlexServer
from media_preview_generator.voice.guard import RemoteVoiceDb
from tests.conftest import CTIME_ONLY_CHANGES, change_ctime_only, change_source
from tests.helpers.plex_rows import read_rows
from tests.library_health.plex_fixture import (
    _FULL_LOUDNESS,
    _MARKERS_ON,
    _REPORT,
    _THUMB,
    _cell,
    _cfg,
    _episode,
    _lib,
    _movie,
    _photo_item,
    _with_chapters,
)

from .plex_fixture import SD_FLAG, FakeLocalDb, build_plex_db, write_bif

_NATIVE_PARTIAL = encode_extra_data({"ln:loudness": "-23.00"})


def _media_folder(tmp_path):
    """Plex's Media folder as any real one is: there, with bundles in it."""
    (tmp_path / "plex" / "Media" / "localhost" / "0").mkdir(parents=True, exist_ok=True)


def _run(monkeypatch, tmp_path, cfg, items, nothing_found=None, cancel=lambda: False, unreadable=None, older=None):
    db_path = tmp_path / "plex.db"
    build_plex_db(db_path, items)
    _media_folder(tmp_path)
    monkeypatch.setattr(plex, "_open_db", lambda _cfg: FakeLocalDb(db_path))
    return plex.count_plex(
        cfg,
        MagicMock(),
        nothing_found=nothing_found or {},
        cancel_check=cancel,
        progress=lambda *_: None,
        unreadable=unreadable,
        older=older,
    )


def test_counts_previews_loudness_markers(monkeypatch, tmp_path):
    write_bif(tmp_path / "plex", "aa11")
    write_bif(tmp_path / "plex", "bb22")
    items = [
        _movie("A", "/m/a.mkv", "aa11", SD_FLAG, [_FULL_LOUDNESS], ["credits"]),
        _movie("B", "/m/b.mkv", "bb22", '{"ma:container":"mkv"}', [None]),
        _movie("C", "/m/c.mkv", None, None, [None]),
    ]

    result = _run(monkeypatch, tmp_path, _cfg(tmp_path, [_lib()]), items)

    previews = _cell(result, "1", Feature.PREVIEWS)
    assert (previews.total, previews.done, previews.not_showing, previews.todo) == (3, 2, 1, 1)
    loudness = _cell(result, "1", Feature.LOUDNESS)
    assert (loudness.total, loudness.done) == (3, 1)
    assert _cell(result, "1", Feature.INTRO).state == CellState.NOT_APPLICABLE
    credits = _cell(result, "1", Feature.CREDITS)
    assert (credits.total, credits.done, credits.todo) == (3, 1, 2)
    assert result.access == plex.ACCESS_DIRECT
    assert {t.library_id for t in result.todo} == {"1"}
    flagged = [t for t in result.todo if t.feature == Feature.PREVIEWS and t.not_showing]
    assert [t.path for t in flagged] == ["/m/b.mkv"]


def test_a_made_preview_waiting_for_plexs_window_is_counted_waiting_not_not_showing(monkeypatch, tmp_path):
    from media_preview_generator.processing import plex_held_rereads

    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    plex_held_rereads.hold("s1", "/m/b.mkv", item_id="2", library_id="1")
    write_bif(tmp_path / "plex", "bb22")
    write_bif(tmp_path / "plex", "cc33")
    items = [
        _movie("B", "/m/b.mkv", "bb22", '{"ma:container":"mkv"}'),
        _movie("C", "/m/c.mkv", "cc33", '{"ma:container":"mkv"}'),
    ]

    result = _run(monkeypatch, tmp_path, _cfg(tmp_path, [_lib()]), items)

    previews = _cell(result, "1", Feature.PREVIEWS)
    assert (previews.total, previews.done, previews.waiting, previews.not_showing) == (2, 2, 1, 1)
    flagged = [t.path for t in result.todo if t.feature == Feature.PREVIEWS and t.not_showing]
    assert flagged == ["/m/c.mkv"]


def test_a_made_preview_plex_is_about_to_read_is_counted_waiting(monkeypatch, tmp_path):
    asked_for = []

    def queued(server_id):
        asked_for.append(server_id)
        return {"/m/b.mkv"}

    monkeypatch.setattr(plex, "queued_plex_refresh_paths", queued)
    write_bif(tmp_path / "plex", "bb22")

    result = _run(monkeypatch, tmp_path, _cfg(tmp_path, [_lib()]), [_movie("B", "/m/b.mkv", "bb22", None)])

    previews = _cell(result, "1", Feature.PREVIEWS)
    assert (previews.waiting, previews.not_showing) == (1, 0)
    assert asked_for == ["s1"]


def test_a_path_held_for_another_server_is_still_not_showing(monkeypatch, tmp_path):
    from media_preview_generator.processing import plex_held_rereads

    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    plex_held_rereads.hold("other", "/m/b.mkv", item_id=None, library_id=None)
    write_bif(tmp_path / "plex", "bb22")

    result = _run(monkeypatch, tmp_path, _cfg(tmp_path, [_lib()]), [_movie("B", "/m/b.mkv", "bb22", None)])

    previews = _cell(result, "1", Feature.PREVIEWS)
    assert (previews.waiting, previews.not_showing) == (0, 1)


def test_cell_results_saved_before_waiting_existed_read_as_zero():
    from media_preview_generator.library_health.models import Cell

    old = {"state": "counted", "total": 3, "done": 2, "not_showing": 1}
    cell = Cell.from_dict(old)
    assert cell.waiting == 0
    assert Cell.from_dict(Cell(CellState.COUNTED, waiting=4).to_dict()).waiting == 4


def test_incomplete_native_loudness_is_todo(monkeypatch, tmp_path):
    items = [_movie("A", "/m/a.mkv", audio=[_NATIVE_PARTIAL])]

    result = _run(monkeypatch, tmp_path, _cfg(tmp_path, [_lib()]), items)

    loudness = _cell(result, "1", Feature.LOUDNESS)
    assert (loudness.total, loudness.done, loudness.todo) == (1, 0, 1)


def test_part_with_one_unanalysed_audio_stream_is_todo(monkeypatch, tmp_path):
    items = [_movie("A", "/m/a.mkv", audio=[_FULL_LOUDNESS, None])]

    result = _run(monkeypatch, tmp_path, _cfg(tmp_path, [_lib()]), items)

    assert _cell(result, "1", Feature.LOUDNESS).done == 0


def test_null_index_audio_stream_ignored_for_loudness(monkeypatch, tmp_path):
    part = {"file": "/m/a.mkv", "hash": None, "extra_data": None, "audio": [_FULL_LOUDNESS], "unindexed_audio": [None]}
    items = [_movie("A", "", parts=[part])]

    result = _run(monkeypatch, tmp_path, _cfg(tmp_path, [_lib()]), items)

    loudness = _cell(result, "1", Feature.LOUDNESS)
    assert (loudness.total, loudness.done) == (1, 1)


def test_url_encoded_loudness_counts_as_done(monkeypatch, tmp_path):
    url_form = encode_extra_data({**ln_fields(_REPORT), VERSION_FIELD: ANALYSIS_VERSION}, url_form=True)
    assert "ln%3A" in url_form
    items = [_movie("A", "/m/a.mkv", audio=[url_form])]

    result = _run(monkeypatch, tmp_path, _cfg(tmp_path, [_lib()]), items)

    assert _cell(result, "1", Feature.LOUDNESS).done == 1


def test_part_without_audio_excluded_from_loudness_total(monkeypatch, tmp_path):
    items = [_movie("A", "/m/a.mkv", audio=[_FULL_LOUDNESS]), _movie("Silent", "/m/s.mkv")]

    result = _run(monkeypatch, tmp_path, _cfg(tmp_path, [_lib()]), items)

    assert _cell(result, "1", Feature.LOUDNESS).total == 1
    assert _cell(result, "1", Feature.PREVIEWS).total == 2


def test_nothing_found_matches_a_path_in_another_unicode_form(monkeypatch, tmp_path):
    items = [_episode("Pilot", unicodedata.normalize("NFD", "/tv/Engaño.mkv"))]
    found = {unicodedata.normalize("NFC", "/tv/Engaño.mkv"): {Feature.INTRO}}

    result = _run(monkeypatch, tmp_path, _cfg(tmp_path, [_lib("2", "TV", "show")]), items, nothing_found=found)

    intro = _cell(result, "2", Feature.INTRO)
    assert (intro.nothing_found, intro.todo) == (1, 0)


def test_nothing_found_from_markers_db(monkeypatch, tmp_path):
    items = [_episode("Pilot", "/tv/e.mkv"), _episode("Two", "/tv/f.mkv", tags=["intro"])]
    found = {"/tv/e.mkv": {Feature.INTRO}}

    result = _run(monkeypatch, tmp_path, _cfg(tmp_path, [_lib("2", "TV", "show")]), items, nothing_found=found)

    intro = _cell(result, "2", Feature.INTRO)
    assert (intro.total, intro.done, intro.nothing_found, intro.todo) == (2, 1, 1, 0)
    credits = _cell(result, "2", Feature.CREDITS)
    assert (credits.nothing_found, credits.todo) == (0, 2)
    titles = {t.title for t in result.todo}
    assert "Show S01E03: Pilot" in titles


def test_excluded_paths_left_out(monkeypatch, tmp_path):
    items = [_movie("A", "/m/a.mkv"), _movie("Trash", "/m/skip/b.mkv")]
    cfg = _cfg(tmp_path, [_lib()], exclude_paths=[{"value": "/m/skip", "type": "path"}])

    result = _run(monkeypatch, tmp_path, cfg, items)

    assert _cell(result, "1", Feature.PREVIEWS).total == 1
    assert all("skip" not in t.path for t in result.todo)


def test_library_not_in_settings_ignored(monkeypatch, tmp_path):
    items = [_movie("A", "/m/a.mkv"), _movie("Other", "/o/x.mkv", section=99)]

    result = _run(monkeypatch, tmp_path, _cfg(tmp_path, [_lib()]), items)

    assert [lib.library_id for lib in result.libraries] == ["1"]
    assert _cell(result, "1", Feature.PREVIEWS).total == 1
    assert all(t.path != "/o/x.mkv" for t in result.todo)


def test_unmapped_path_still_counted(monkeypatch, tmp_path):
    items = [_movie("A", "/plex/only/a.mkv")]
    cfg = _cfg(tmp_path, [_lib()], path_mappings=[{"plex_prefix": "/other", "local_prefix": "/mnt"}])

    result = _run(monkeypatch, tmp_path, cfg, items)

    assert _cell(result, "1", Feature.PREVIEWS).total == 1
    assert result.todo[0].path == "/plex/only/a.mkv"


def test_multi_part_item_counts_each_part_markers_shared(monkeypatch, tmp_path):
    parts = [
        {"file": "/m/cd1.mkv", "hash": None, "extra_data": None, "audio": []},
        {"file": "/m/cd2.mkv", "hash": None, "extra_data": None, "audio": []},
    ]
    items = [_movie("Two parts", "", tags=["credits"], parts=parts)]

    result = _run(monkeypatch, tmp_path, _cfg(tmp_path, [_lib()]), items)

    assert _cell(result, "1", Feature.PREVIEWS).total == 2
    credits = _cell(result, "1", Feature.CREDITS)
    assert (credits.total, credits.done) == (2, 2)


_AGENT_ON = {
    **_MARKERS_ON,
    "plex": {"db_write_confirmed_at": "2026-01-01", "agent": {"enabled": True, "node_id": "n1"}},
}


def test_open_db_is_the_plex_helper_when_one_is_set_up(tmp_path):
    cfg = _cfg(tmp_path, [_lib()])
    cfg.markers = _AGENT_ON
    assert isinstance(plex._open_db(cfg), RemotePlexDb)


def test_open_db_is_none_without_a_plex_config_folder(tmp_path):
    cfg = _cfg(tmp_path, [_lib()])
    cfg.output = {}
    assert plex._open_db(cfg) is None


def test_open_db_is_the_local_database_with_agent_off_and_a_folder(tmp_path):
    db = plex._open_db(_cfg(tmp_path, [_lib()]))
    assert isinstance(db, LocalPlexDb)


def _api_server():
    """A Plex client for the API count: the real paged listing over a connection the test answers."""
    server = MagicMock()
    server.listing_videos = partial(PlexServer.listing_videos, server)
    return server


def _listed_keys(server):
    return [call.args[0] for call in server.connect.return_value.query.call_args_list]


def test_database_on_a_network_share_counts_previews_through_the_api_and_says_why(monkeypatch, tmp_path):
    # Docker Desktop on Windows mounts Plex's folder over 9p, where SQLite can't map the WAL's -shm file: opening the
    # database there fails with a bare "disk I/O error" on every library (#407).
    root = ET.fromstring(
        '<MediaContainer><Video ratingKey="7" type="movie" title="A"><Media>'
        '<Part file="/m/a.mkv" indexes="sd"/></Media></Video></MediaContainer>'
    )
    server = _api_server()
    server.connect.return_value.query.return_value = root
    monkeypatch.setattr(plex, "filesystem_type", lambda _path: "9p")
    monkeypatch.setattr(plex, "_read_rows", MagicMock(side_effect=AssertionError("must not open the database")))

    result = plex.count_plex(
        _cfg(tmp_path, [_lib()]), server, nothing_found={}, cancel_check=lambda: False, progress=lambda *_: None
    )

    assert _cell(result, "1", Feature.PREVIEWS).done == 1
    assert "network share (9p)" in result.access
    loudness = _cell(result, "1", Feature.LOUDNESS)
    assert loudness.state == CellState.UNAVAILABLE
    assert "network share (9p)" in loudness.reason


def test_the_api_count_counts_a_file_no_job_could_read_as_cant_not_todo(tmp_path):
    root = ET.fromstring(
        "<MediaContainer>"
        '<Video ratingKey="7" type="movie" title="A"><Media><Part file="/plex/a.mkv"/></Media></Video>'
        '<Video ratingKey="8" type="movie" title="B"><Media><Part file="/plex/b.mkv"/></Media></Video>'
        '<Video ratingKey="9" type="movie" title="C"><Media><Part file="/plex/c.mkv" indexes="sd"/></Media></Video>'
        "</MediaContainer>"
    )
    server = _api_server()
    server.connect.return_value.query.return_value = root
    cfg = _cfg(tmp_path, [_lib()], path_mappings=[{"plex_prefix": "/plex", "local_prefix": "/m"}])
    cfg.output = {}

    result = plex.count_plex(
        cfg,
        server,
        nothing_found={},
        cancel_check=lambda: False,
        progress=lambda *_: None,
        unreadable={Feature.PREVIEWS: frozenset({"/m/a.mkv", "/m/c.mkv"}), Feature.LOUDNESS: frozenset({"/m/b.mkv"})},
    )

    previews = _cell(result, "1", Feature.PREVIEWS)
    assert (previews.total, previews.done, previews.cant_do, previews.todo) == (3, 1, 1, 1)
    assert [t.path for t in result.todo] == ["/m/b.mkv"]


def test_unreadable_marker_results_are_an_error_and_the_rest_is_still_counted(monkeypatch, tmp_path):
    db_path = tmp_path / "plex.db"
    build_plex_db(db_path, [_episode("Pilot", "/tv/e.mkv", tags=["intro"])])
    monkeypatch.setattr(plex, "_open_db", lambda _cfg: FakeLocalDb(db_path))

    result = plex.count_plex(
        _cfg(tmp_path, [_lib("2", "TV", "show")]),
        MagicMock(),
        nothing_found={},
        cancel_check=lambda: False,
        progress=lambda *_: None,
        markers_error="Couldn't read markers.db",
    )

    for feature in (Feature.INTRO, Feature.CREDITS):
        cell = _cell(result, "2", feature)
        assert (cell.state, cell.reason) == (CellState.ERROR, "Couldn't read markers.db")
    assert _cell(result, "2", Feature.PREVIEWS).todo == 1
    assert not [t for t in result.todo if t.feature in (Feature.INTRO, Feature.CREDITS)]


def test_without_the_database_intro_and_credits_need_it_whatever_state_the_marker_results_are_in(tmp_path):
    server = _api_server()
    server.connect.return_value.query.return_value = ET.fromstring("<MediaContainer/>")
    cfg = _cfg(tmp_path, [_lib("2", "TV", "show")])
    cfg.output = {}

    result = plex.count_plex(
        cfg,
        server,
        nothing_found={},
        cancel_check=lambda: False,
        progress=lambda *_: None,
        markers_error="Couldn't read markers.db",
    )

    intro = _cell(result, "2", Feature.INTRO)
    assert (intro.state, intro.reason) == (CellState.UNAVAILABLE, plex.NEEDS_DATABASE)


def test_database_on_a_local_disk_is_read_directly(monkeypatch, tmp_path):
    monkeypatch.setattr(plex, "filesystem_type", lambda _path: "ext4")
    assert plex._network_share(_cfg(tmp_path, [_lib()])) is None


def test_show_library_uses_episode_type_and_movie_library_uses_movie_type(tmp_path):
    server = _api_server()
    server.connect.return_value.query.return_value = ET.fromstring("<MediaContainer/>")
    cfg = _cfg(tmp_path, [_lib("1"), _lib("2", "Shows", "show")])
    cfg.output = {}

    plex.count_plex(cfg, server, nothing_found={}, cancel_check=lambda: False, progress=lambda *_: None)

    queried = [call.args[0] for call in server.connect.return_value.query.call_args_list]
    assert queried == [
        "/library/sections/1/all?type=1&sort=addedAt:desc,id:asc",
        "/library/sections/2/all?type=4&sort=addedAt:desc,id:asc",
    ]
    result = plex.count_plex(cfg, server, nothing_found={}, cancel_check=lambda: False, progress=lambda *_: None)
    loudness = _cell(result, "1", Feature.LOUDNESS)
    assert loudness.state == CellState.UNAVAILABLE
    assert "Plex's database" in loudness.reason


def test_an_unreachable_helper_counts_previews_through_the_api_and_says_why(monkeypatch, tmp_path):
    root = ET.fromstring(
        '<MediaContainer><Video ratingKey="7" type="movie" title="A"><Media>'
        '<Part file="/m/a.mkv" indexes="sd"/><Part file="/m/b.mkv"/></Media></Video></MediaContainer>'
    )
    server = _api_server()
    server.connect.return_value.query.return_value = root
    session = MagicMock()
    session.get.side_effect = requests.ConnectionError("refused")
    monkeypatch.setattr(plex, "_open_db", lambda _cfg: RemotePlexDb("http://agent:9", "k", session=session))
    monkeypatch.setattr(plex, "_read_rows", MagicMock(side_effect=AssertionError("must not ask for the rows")))

    cfg = _cfg(tmp_path, [_lib()])
    cfg.markers = _AGENT_ON
    result = plex.count_plex(cfg, server, nothing_found={}, cancel_check=lambda: False, progress=lambda *_: None)

    previews = _cell(result, "1", Feature.PREVIEWS)
    assert (previews.total, previews.done, previews.todo) == (2, 1, 1)
    assert _listed_keys(server) == ["/library/sections/1/all?type=1&sort=addedAt:desc,id:asc"]
    loudness = _cell(result, "1", Feature.LOUDNESS)
    assert loudness.state == CellState.UNAVAILABLE and "Plex database node" in loudness.reason
    assert _cell(result, "1", Feature.INTRO).state == CellState.NOT_APPLICABLE
    assert result.access == plex.ACCESS_API_ONLY
    assert result.todo[0].library_id == "1"


def test_db_error_marks_cells_error(monkeypatch, tmp_path):
    class LockedDb:
        @contextmanager
        def database(self, *, read_only, deadline):
            raise PublishError("locked")
            yield

    monkeypatch.setattr(plex, "_open_db", lambda _cfg: LockedDb())

    result = plex.count_plex(
        _cfg(tmp_path, [_lib()]), MagicMock(), nothing_found={}, cancel_check=lambda: False, progress=lambda *_: None
    )

    previews = _cell(result, "1", Feature.PREVIEWS)
    assert previews.state == CellState.ERROR
    assert "locked" in previews.reason
    assert _cell(result, "1", Feature.INTRO).state == CellState.NOT_APPLICABLE


def test_cancel_stops_early(monkeypatch, tmp_path):
    items = [_movie("A", "/m/a.mkv", "aa11")]

    with pytest.raises(CheckCancelled):
        _run(monkeypatch, tmp_path, _cfg(tmp_path, [_lib()]), items, cancel=lambda: True)


def _count_library(monkeypatch, folder, total):
    """Build a ``total``-item library under ``folder``, count it, and return (result, SQL statements)."""
    items = []
    for i in range(total):
        bundle_hash = f"{i:040x}"
        if i % 20 == 0:
            write_bif(folder / "plex", bundle_hash)
        items.append(_movie(f"M{i}", f"/m/{i}.mkv", bundle_hash, SD_FLAG, [_FULL_LOUDNESS if i % 2 else None]))
    db_path = folder / "plex.db"
    build_plex_db(db_path, items)
    statements: list[str] = []
    monkeypatch.setattr(plex, "_open_db", lambda _cfg: FakeLocalDb(db_path, statements=statements))

    result = plex.count_plex(
        _cfg(folder, [_lib()]), MagicMock(), nothing_found={}, cancel_check=lambda: False, progress=lambda *_: None
    )
    return result, statements


def test_counting_a_large_library_runs_one_query_per_table_however_many_items(monkeypatch, tmp_path):
    small, large = 100, 2_000
    (tmp_path / "small").mkdir()
    (tmp_path / "large").mkdir()
    _, small_statements = _count_library(monkeypatch, tmp_path / "small", small)
    result, large_statements = _count_library(monkeypatch, tmp_path / "large", large)

    assert _cell(result, "1", Feature.PREVIEWS).total == large
    assert _cell(result, "1", Feature.PREVIEWS).done == large // 20
    assert _cell(result, "1", Feature.LOUDNESS).done == large // 2
    # A per-item query would make the counts differ.
    assert len(large_statements) == len(small_statements)


def test_a_local_database_is_read_straight_into_the_lookups_without_a_second_copy(monkeypatch, tmp_path):
    # Copying every row into lists before the lookups cost big libraries about 40% more peak memory per check.
    monkeypatch.setattr(plex, "skipped_count_by_part_hash", lambda _ffmpeg: {})
    items = [
        _with_chapters(
            _movie(f"M{i}", f"/m/{i}.mkv", f"{i:040x}", SD_FLAG, [_FULL_LOUDNESS], tags=("intro",)),
            [(0, ""), (300_000, "media://x")],
        )
        for i in range(2000)
    ]
    db_path = tmp_path / "plex.db"
    build_plex_db(db_path, items)

    tracemalloc.start()
    try:
        rows = plex._read_rows(FakeLocalDb(db_path), [1], want_markers=True, want_chapters=True)
        kept, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert len(rows.parts) == 2000 and len(rows.chapters) == 2000 and len(rows.markers) == 2000
    assert peak <= kept * 1.15, f"reading the rows peaked at {peak / kept:.2f}x what the lookups keep"


def test_an_undecodable_audio_stream_does_not_keep_the_part_to_do(monkeypatch, tmp_path):
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(plex, "ffmpeg_identity", lambda _binary: "ffmpeg-a")
    items = [_movie("A", "/m/a.mkv", "aa11", audio=[_FULL_LOUDNESS, _FULL_LOUDNESS, None])]

    result = _run(monkeypatch, tmp_path, _cfg(tmp_path, [_lib()]), items)
    assert (_cell(result, "1", Feature.LOUDNESS).done, _cell(result, "1", Feature.LOUDNESS).todo) == (0, 1)

    undecodable.record("aa11", 3, "av3a", "no decoder", "ffmpeg-b")
    (tmp_path / "plex.db").unlink()
    result = _run(monkeypatch, tmp_path, _cfg(tmp_path, [_lib()]), items)
    assert _cell(result, "1", Feature.LOUDNESS).done == 0  # another ffmpeg's record doesn't count

    undecodable.record("aa11", 3, "av3a", "no decoder", "ffmpeg-a")
    (tmp_path / "plex.db").unlink()
    result = _run(monkeypatch, tmp_path, _cfg(tmp_path, [_lib()]), items)
    assert (_cell(result, "1", Feature.LOUDNESS).done, _cell(result, "1", Feature.LOUDNESS).todo) == (1, 0)


def _chapters_cfg(tmp_path):
    cfg = _cfg(tmp_path, [_lib()])
    cfg.output["chapter_thumbnails"] = True
    return cfg


# Plex bundle hashes (40 hex digits): the chapter folder is only worked out for one.
_FAILED_HASH, _PAST_HASH, _OPEN_HASH, _NEW_HASH = "f1" * 20, "a1" * 20, "b1" * 20, "c1" * 20


def _write_manifest(tmp_path, bundle_hash, media_path, **fields):
    from media_preview_generator.output.plex_hash import get_source_fingerprint

    folder = chapter_images_folder(str(tmp_path / "plex"), bundle_hash)
    folder.mkdir(parents=True, exist_ok=True)
    source = fields.pop("source", None) or list(get_source_fingerprint(media_path))
    chapter_manifest_path(folder).write_text(json.dumps({"source": source, **fields}))


def test_chapters_count_done_none_todo_and_cant_do(monkeypatch, tmp_path):
    split = [
        {"file": "/m/f1.mkv", "hash": None, "extra_data": None, "audio": []},
        {"file": "/m/f2.mkv", "hash": None, "extra_data": None, "audio": []},
    ]
    items = [
        _with_chapters(_movie("A", "/m/a.mkv"), [(0, _THUMB), (60_000, "media://plex-own.jpg")]),
        _movie("B", "/m/b.mkv"),
        _with_chapters(_movie("C", "/m/c.mkv"), [(0, _THUMB), (60_000, "")]),
        _with_chapters(_movie("D", "/m/d.mkv"), [(0, _THUMB), (700_000, None)]),
        _with_chapters(_movie("E", "/m/e.mkv"), [(650_000, ""), (700_000, "")]),
        _with_chapters(_movie("F", "", parts=split), [(0, "")]),
    ]

    result = _run(monkeypatch, tmp_path, _chapters_cfg(tmp_path), items)

    cell = _cell(result, "1", Feature.CHAPTERS)
    # A and D done (D's only bare chapter starts after the end); B none; E all past the end and F split: can't do.
    assert (cell.total, cell.done, cell.nothing_found, cell.cant_do, cell.todo) == (7, 2, 1, 3, 1)
    assert [t.path for t in result.todo if t.feature == Feature.CHAPTERS] == ["/m/c.mkv"]


# Plex names a bundle after a 40 hex digit hash.
_FAILED, _PAST, _OPEN, _NEW = ("f" * 40, "a" * 40, "b" * 40, "c" * 40)


def test_chapter_manifest_marks_failed_files_and_real_past_end(monkeypatch, tmp_path):
    media = {name: tmp_path / f"{name}.mkv" for name in ("failed", "past", "open", "new")}
    for path in media.values():
        path.write_bytes(b"video")
    _write_manifest(tmp_path, _FAILED_HASH, media["failed"], failed="decoder crashed")
    _write_manifest(tmp_path, _PAST_HASH, media["past"], images={"2": {"past_end": True}})
    _write_manifest(tmp_path, _OPEN_HASH, media["open"], images={"2": {"sha256": "x"}})
    bare = [(0, _THUMB), (590_000, "")]
    items = [
        _with_chapters(_movie(name, str(path), bundle_hash), bare)
        for (name, path), bundle_hash in zip(
            media.items(), (_FAILED_HASH, _PAST_HASH, _OPEN_HASH, _NEW_HASH), strict=True
        )
    ]

    result = _run(monkeypatch, tmp_path, _chapters_cfg(tmp_path), items)

    cell = _cell(result, "1", Feature.CHAPTERS)
    assert (cell.done, cell.cant_do, cell.todo) == (1, 1, 2)
    assert sorted(t.title for t in result.todo if t.feature == Feature.CHAPTERS) == ["new", "open"]


def _manifest_part(tmp_path):
    media = tmp_path / "failed.mkv"
    media.write_bytes(b"video")
    _write_manifest(tmp_path, _FAILED_HASH, media, failed="decoder crashed")
    return media, plex._Part("1", 1, 1, str(media), "failed", _FAILED_HASH, "")


@pytest.mark.parametrize("how", CTIME_ONLY_CHANGES)
def test_chapter_manifest_still_describes_a_file_whose_change_time_moved(tmp_path, how):
    """A hard link, chmod or *arr re-import moves the change time, not the content the manifest describes."""
    media, part = _manifest_part(tmp_path)

    change_ctime_only(media, how)

    assert plex._chapter_manifest_state(str(tmp_path / "plex"), part, set()) == "cant_do"


def test_chapter_manifest_still_describes_a_moved_file(tmp_path):
    """Unraid's mover or a remount gives the file a new inode with the same bytes and mtime (#414)."""
    media, part = _manifest_part(tmp_path)

    change_source(media, "inode")

    assert plex._chapter_manifest_state(str(tmp_path / "plex"), part, set()) == "cant_do"


def test_chapter_manifest_describes_an_identical_copy_with_another_modified_time(tmp_path):
    """Plex names the folder after the content, so a copy shares it, as the chapter step reads it (#420)."""
    media, part = _manifest_part(tmp_path)
    copy = tmp_path / "copy.mkv"
    copy.write_bytes(media.read_bytes())
    os.utime(copy, ns=(1_000_000_000, 1_000_000_000))

    assert plex._chapter_manifest_state(str(tmp_path / "plex"), replace(part, path=str(copy)), set()) == "cant_do"


def test_a_changed_file_is_a_to_do_in_its_new_folder(tmp_path):
    """A changed file gets a new Plex hash, so a new folder with no manifest yet."""
    _media, part = _manifest_part(tmp_path)

    assert plex._chapter_manifest_state(str(tmp_path / "plex"), replace(part, bundle_hash="f2" * 20), set()) == "todo"


def test_chapters_off_skips_the_chapter_queries(monkeypatch, tmp_path):
    items = [_with_chapters(_movie("A", "/m/a.mkv"), [(0, "")])]
    cfg = _cfg(tmp_path, [_lib()])
    db_path = tmp_path / "plex.db"
    build_plex_db(db_path, items)
    _media_folder(tmp_path)
    statements: list[str] = []
    monkeypatch.setattr(plex, "_open_db", lambda _cfg: FakeLocalDb(db_path, statements=statements))

    result = plex.count_plex(cfg, MagicMock(), nothing_found={}, cancel_check=lambda: False, progress=lambda *_: None)

    cell = _cell(result, "1", Feature.CHAPTERS)
    assert cell.state == CellState.OFF
    assert not [t for t in result.todo if t.feature == Feature.CHAPTERS]
    assert any("media_parts" in sql for sql in statements)
    assert not [sql for sql in statements if "tag_type = 9" in sql or "MAX(mdi.duration)" in sql]


def test_files_a_job_found_it_can_never_do_count_as_cant_not_todo(monkeypatch, tmp_path):
    items = [_episode("A", "/tv/a.mkv"), _episode("B", "/tv/b.mkv")]
    unreadable = {
        Feature.PREVIEWS: frozenset({"/tv/a.mkv"}),
        Feature.INTRO: frozenset({"/tv/a.mkv"}),
        Feature.CREDITS: frozenset({"/tv/a.mkv"}),
    }

    result = _run(monkeypatch, tmp_path, _cfg(tmp_path, [_lib("2", "TV", "show")]), items, unreadable=unreadable)

    for feature in (Feature.PREVIEWS, Feature.INTRO, Feature.CREDITS):
        cell = _cell(result, "2", feature)
        assert (cell.total, cell.cant_do, cell.todo) == (2, 1, 1), feature
        assert [t.path for t in result.todo if t.feature == feature] == ["/tv/b.mkv"], feature


def test_a_video_no_job_could_decode_counts_its_chapter_thumbnails_as_cant(monkeypatch, tmp_path):
    items = [
        _with_chapters(_movie("A", "/m/a.mkv"), [(0, _THUMB), (60_000, "")]),
        _with_chapters(_movie("B", "/m/b.mkv"), [(0, _THUMB), (60_000, "")]),
    ]

    result = _run(
        monkeypatch, tmp_path, _chapters_cfg(tmp_path), items, unreadable={Feature.PREVIEWS: frozenset({"/m/a.mkv"})}
    )

    cell = _cell(result, "1", Feature.CHAPTERS)
    assert (cell.cant_do, cell.todo) == (1, 1)
    assert [t.path for t in result.todo if t.feature == Feature.CHAPTERS] == ["/m/b.mkv"]


def test_an_unreadable_file_that_already_has_its_preview_is_done(monkeypatch, tmp_path):
    write_bif(tmp_path / "plex", "aa11")
    items = [_movie("A", "/m/a.mkv", "aa11", SD_FLAG, [None])]

    result = _run(
        monkeypatch,
        tmp_path,
        _cfg(tmp_path, [_lib()]),
        items,
        unreadable={Feature.PREVIEWS: frozenset({"/m/a.mkv"})},
    )

    cell = _cell(result, "1", Feature.PREVIEWS)
    assert (cell.done, cell.cant_do, cell.todo) == (1, 0, 0)


def _two_versions(own_first, own_second, thumbs, file_prefix="/m/x"):
    """One title with two versions (media ids 1 and 2): each version's own chapters, and the shared rows' thumbnails."""

    def own(starts):
        chapter_list = {"Chapters": {"Chapter": [{"start": str(start)} for start in starts]}}
        return json.dumps({"pv:chapters": json.dumps(chapter_list)})

    first = {"file": f"{file_prefix}1.mkv", "hash": None, "extra_data": own(own_first), "audio": []}
    second = {"file": f"{file_prefix}2.mkv", "hash": None, "extra_data": own(own_second), "audio": []}
    item = _movie("X", "", parts=[first])
    item["more_versions"] = [[second]]
    return _with_chapters(item, [(0, thumbs[0]), (60_000, thumbs[1])])


def test_chapters_shown_from_another_version_are_cant_for_the_other_version_only(monkeypatch, tmp_path):
    # Plex shows version 2's thumbnail on chapter 1; chapter 2 has none.
    other = "/library/media/2/chapterImages/1?mpgChapter=abc"
    items = [_two_versions([0, 60], [0, 60], (other, ""))]

    result = _run(monkeypatch, tmp_path, _chapters_cfg(tmp_path), items)

    cell = _cell(result, "1", Feature.CHAPTERS)
    assert (cell.total, cell.cant_do, cell.todo) == (2, 1, 1)
    assert [t.path for t in result.todo if t.feature == Feature.CHAPTERS] == ["/m/x2.mkv"]


def test_chapters_the_shared_rows_took_from_another_version_are_cant_for_this_one(monkeypatch, tmp_path):
    # No thumbnails yet; version 1's own chapters are the shared rows, version 2's differ.
    items = [_two_versions([0, 60], [0, 300], ("", ""))]

    result = _run(monkeypatch, tmp_path, _chapters_cfg(tmp_path), items)

    cell = _cell(result, "1", Feature.CHAPTERS)
    assert (cell.total, cell.cant_do, cell.todo) == (2, 1, 1)
    assert [t.path for t in result.todo if t.feature == Feature.CHAPTERS] == ["/m/x1.mkv"]


def test_a_title_with_one_version_ignores_the_version_rule(monkeypatch, tmp_path):
    items = [_with_chapters(_movie("A", "/m/a.mkv"), [(0, ""), (60_000, "")])]

    result = _run(monkeypatch, tmp_path, _chapters_cfg(tmp_path), items)

    assert _cell(result, "1", Feature.CHAPTERS).cant_do == 0


def test_an_older_node_without_chapter_version_rows_skips_the_version_rule():
    raw = {
        "parts": [
            [1, 10, 1, 100, "/m/x1.mkv", None, None, "X", None, None, 1, None, 1],
            [1, 10, 1, 101, "/m/x2.mkv", None, None, "X", None, None, 1, None, 2],
        ],
        "audio_counts": [],
        "loudness_streams": [],
        "markers": [],
        "durations": [],
        "chapters": [[10, 2, "1:0,2:60000"]],
    }

    rows = plex._rows_from(raw, {})
    part = plex._Part("1", 10, 100, "/m/x1.mkv", "X", "", "", 1)

    assert rows.chapters[10].starts is None
    assert plex._chapter_state("", part, rows, plex.Counter({1: 1, 2: 1})) == "todo"


def test_a_chapter_versions_row_with_a_non_numeric_media_id_is_ignored_not_fatal():
    raw = {
        "parts": [
            [1, 10, 1, 100, "/m/x1.mkv", None, None, "X", None, None, 1, None, 1],
            [1, 10, 1, 101, "/m/x2.mkv", None, None, "X", None, None, 1, None, 2],
        ],
        "audio_counts": [],
        "loudness_streams": [],
        "markers": [],
        "durations": [],
        "chapters": [[10, 2, "1:0,2:60000"]],
        "chapter_versions": [[10, "0,60000", "2,abc"]],
    }

    rows = plex._rows_from(raw, {})

    assert rows.chapters[10].starts == [0, 60000]
    assert rows.chapters[10].shown_from == {2}


def test_a_file_a_loudness_job_cant_measure_counts_as_cant_not_todo(monkeypatch, tmp_path):
    items = [
        _movie("A", "/m/a.mkv", audio=[None]),
        _movie("B", "/m/b.mkv", audio=[None]),
        _movie("C", "/m/c.mkv", audio=[_FULL_LOUDNESS]),
    ]
    # C was measured after its failure was recorded: measured wins.
    unreadable = {Feature.LOUDNESS: frozenset({"/m/a.mkv", "/m/c.mkv"})}

    result = _run(monkeypatch, tmp_path, _cfg(tmp_path, [_lib()]), items, unreadable=unreadable)

    cell = _cell(result, "1", Feature.LOUDNESS)
    assert (cell.total, cell.done, cell.cant_do, cell.todo) == (3, 1, 1, 1)
    assert [t.path for t in result.todo if t.feature == Feature.LOUDNESS] == ["/m/b.mkv"]


_VOICE_ON = {"enabled": True, "library_ids": None}
_VOICE_MARK = encode_extra_data({"pv:voiceActivityDetectionVersion": "2"})


class _VoiceDb(RemoteVoiceDb):
    def __init__(self, part_ids=(), error=None):
        self.calls = 0
        self._part_ids = frozenset(part_ids)
        self._error = error

    def blob_part_ids(self, *, deadline):
        self.calls += 1
        if self._error:
            raise self._error
        return self._part_ids


def _voice_run(monkeypatch, tmp_path, items, voice_db, unreadable=None):
    monkeypatch.setattr(plex, "create_voice_db", lambda cfg, server, **kw: voice_db)
    return _run(monkeypatch, tmp_path, _cfg(tmp_path, [_lib()], voice=_VOICE_ON), items, unreadable=unreadable)


def test_voice_done_needs_mark_and_blob(monkeypatch, tmp_path):
    # Part ids are 1..4 in item order: mark and blob, mark only, blob only, neither.
    items = [
        _movie("Both", "/m/a.mkv", extra=_VOICE_MARK, audio=[None]),
        _movie("MarkOnly", "/m/b.mkv", extra=_VOICE_MARK, audio=[None]),
        _movie("BlobOnly", "/m/c.mkv", audio=[None]),
        _movie("Neither", "/m/d.mkv", audio=[None]),
    ]
    voice_db = _VoiceDb({1, 3})

    result = _voice_run(monkeypatch, tmp_path, items, voice_db)

    cell = _cell(result, "1", Feature.VOICE)
    assert (cell.state, cell.total, cell.done, cell.todo) == (CellState.COUNTED, 4, 1, 3)
    assert {t.path for t in result.todo if t.feature == Feature.VOICE} == {"/m/b.mkv", "/m/c.mkv", "/m/d.mkv"}
    assert voice_db.calls == 1


def test_voice_blob_ids_read_once_for_every_library(monkeypatch, tmp_path):
    voice_db = _VoiceDb()
    monkeypatch.setattr(plex, "create_voice_db", lambda cfg, server, **kw: voice_db)
    items = [_movie("A", "/m/a.mkv", audio=[None]), _movie("B", "/t/b.mkv", audio=[None], section=2)]

    _run(monkeypatch, tmp_path, _cfg(tmp_path, [_lib(), _lib("2", "Other")], voice=_VOICE_ON), items)

    assert voice_db.calls == 1


def test_voice_no_audio_not_counted(monkeypatch, tmp_path):
    items = [_movie("A", "/m/a.mkv", extra=_VOICE_MARK, audio=[None]), _movie("Silent", "/m/s.mkv")]

    result = _voice_run(monkeypatch, tmp_path, items, _VoiceDb({1}))

    cell = _cell(result, "1", Feature.VOICE)
    assert (cell.total, cell.done) == (1, 1)
    assert _cell(result, "1", Feature.PREVIEWS).total == 2


def test_voice_cant_do(monkeypatch, tmp_path):
    from media_preview_generator.library_health.markers_db import nfc_path

    items = [_movie("A", "/m/a.mkv", audio=[None]), _movie("B", "/m/b.mkv", audio=[None])]
    unreadable = {Feature.VOICE: frozenset({nfc_path("/m/a.mkv")})}

    result = _voice_run(monkeypatch, tmp_path, items, _VoiceDb(), unreadable=unreadable)

    cell = _cell(result, "1", Feature.VOICE)
    assert (cell.total, cell.done, cell.cant_do, cell.todo) == (2, 0, 1, 1)
    assert [t.path for t in result.todo if t.feature == Feature.VOICE] == ["/m/b.mkv"]


def test_voice_unreadable_mark_is_not_done(monkeypatch, tmp_path):
    items = [_movie("A", "/m/a.mkv", extra=encode_extra_data({"pv:voiceActivityDetectionVersion": "x"}), audio=[None])]

    result = _voice_run(monkeypatch, tmp_path, items, _VoiceDb({1}))

    assert _cell(result, "1", Feature.VOICE).done == 0


def test_voice_unavailable_old_node(monkeypatch, tmp_path):
    error = PublishError("Voice activity needs Plex database node 1.3.0 or newer. Update the node to 1.3.0.")
    items = [_movie("A", "/m/a.mkv", audio=[None])]

    result = _voice_run(monkeypatch, tmp_path, items, _VoiceDb(error=error))

    cell = _cell(result, "1", Feature.VOICE)
    assert cell.state == CellState.UNAVAILABLE
    assert "1.3.0" in cell.reason
    assert _cell(result, "1", Feature.PREVIEWS).total == 1
    assert not [t for t in result.todo if t.feature == Feature.VOICE]


def test_voice_off_does_not_open_the_blobs_database(monkeypatch, tmp_path):
    monkeypatch.setattr(plex, "create_voice_db", MagicMock(side_effect=AssertionError("voice is off")))

    result = _run(monkeypatch, tmp_path, _cfg(tmp_path, [_lib()]), [_movie("A", "/m/a.mkv", audio=[None])])

    assert _cell(result, "1", Feature.VOICE).state == CellState.OFF


def test_a_photo_library_counts_its_videos_but_not_photos_or_movie_extras(monkeypatch, tmp_path):
    two_versions = _with_chapters(_photo_item(12, "clip", "/p/clip.mp4"), [(0, ""), (30_000, "")])
    two_versions["more_versions"] = [[{"file": "/p/clip2.mp4", "hash": None, "extra_data": None, "audio": [None]}]]
    extra = _with_chapters(_photo_item(12, "trailer", "/m/trailer.mkv", section=1), [(0, "")])
    extra["more_versions"] = [[{"file": "/m/trailer2.mkv", "hash": None, "extra_data": None, "audio": []}]]
    items = [
        two_versions,
        _photo_item(13, "photo", "/p/photo.jpg"),
        _photo_item(14, "album", "/p/album"),
        _movie("A", "/m/a.mkv"),
        extra,
    ]
    cfg = _chapters_cfg(tmp_path)
    cfg.libraries = [_lib(), _lib("9", "Phone", "photo")]

    result = _run(monkeypatch, tmp_path, cfg, items)

    assert _cell(result, "9", Feature.PREVIEWS).total == 2
    assert _cell(result, "1", Feature.PREVIEWS).total == 1
    assert sorted({t.path for t in result.todo}) == ["/m/a.mkv", "/p/clip.mp4", "/p/clip2.mp4"]
    assert _cell(result, "9", Feature.CHAPTERS).state == CellState.NOT_APPLICABLE
    assert _cell(result, "1", Feature.CHAPTERS).total == 1


def test_the_chapter_queries_read_clips_of_photo_libraries_only(tmp_path):
    def clip(title, section):
        item = _with_chapters(_photo_item(12, title, f"/{title}.mp4", section=section), [(0, "")])
        item["more_versions"] = [[{"file": f"/{title}2.mp4", "hash": None, "extra_data": None, "audio": []}]]
        return item

    build_plex_db(tmp_path / "plex.db", [clip("phone", 9), clip("extra", 1)])
    with FakeLocalDb(tmp_path / "plex.db").database(read_only=True, deadline=0) as conn:
        rows = read_rows(conn, [1, 9], want_markers=False, want_chapters=True)

    assert [row[0] for row in rows["chapters"]] == [1]
    assert [row[0] for row in rows["chapter_versions"]] == [1]
    assert {row[4] for row in rows["parts"]} == {"/phone.mp4", "/phone2.mp4"}


def test_the_api_count_lists_a_photo_librarys_videos_including_albums(tmp_path):
    server = _api_server()
    server.connect.return_value.query.return_value = ET.fromstring(
        '<MediaContainer><Video ratingKey="7" type="clip" title="IMG_0001"><Media>'
        '<Part file="/p/a.mp4"/></Media></Video></MediaContainer>'
    )
    cfg = _cfg(tmp_path, [_lib("9", "Phone", "photo")])
    cfg.output = {}

    result = plex.count_plex(cfg, server, nothing_found={}, cancel_check=lambda: False, progress=lambda *_: None)

    assert _listed_keys(server) == ["/library/sections/9/all?type=12&addedAt>>=0&sort=addedAt:desc,id:asc"]
    assert _cell(result, "9", Feature.PREVIEWS).total == 1
    assert [(t.title, t.item_id) for t in result.todo] == [("IMG_0001", "7")]


def _two_previews(monkeypatch, tmp_path, extra=()):
    items = [_movie("A", "/m/a.mkv", "aa11", SD_FLAG), _movie("B", "/m/b.mkv", "bb22"), *extra]
    return _run(monkeypatch, tmp_path, _cfg(tmp_path, [_lib()]), items)


@pytest.mark.parametrize("how", ["unmounted", "gone"])
def test_previews_under_a_media_folder_that_isnt_there_are_an_error_not_work_to_do(monkeypatch, tmp_path, how):
    items = [_movie("A", "/m/a.mkv", "aa11", SD_FLAG), _movie("B", "/m/b.mkv", "bb22")]
    db_path = tmp_path / "plex.db"
    build_plex_db(db_path, items)
    if how == "unmounted":
        (tmp_path / "plex" / "Media" / "localhost").mkdir(parents=True)
    monkeypatch.setattr(plex, "_open_db", lambda _cfg: FakeLocalDb(db_path))

    result = plex.count_plex(
        _cfg(tmp_path, [_lib()]), MagicMock(), nothing_found={}, cancel_check=lambda: False, progress=lambda *_: None
    )

    cell = _cell(result, "1", Feature.PREVIEWS)
    assert cell.state == CellState.ERROR
    assert cell.reason.startswith("Couldn't look for the previews of 2 of 2 files: ")
    assert not [t for t in result.todo if t.feature == Feature.PREVIEWS]


def test_a_bif_this_app_may_not_look_at_is_not_counted_missing(monkeypatch, tmp_path):
    real_stat = os.stat

    def stat(path, *args, **kwargs):
        if str(path).endswith("index-sd.bif"):
            raise PermissionError(13, "Permission denied", str(path))
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(plex.os, "stat", stat)

    result = _two_previews(monkeypatch, tmp_path)

    cell = _cell(result, "1", Feature.PREVIEWS)
    assert cell.state == CellState.ERROR
    assert "Permission denied" in cell.reason


def test_a_few_files_that_cant_be_looked_for_are_logged_and_counted_to_do(monkeypatch, tmp_path):
    real_stat = os.stat
    hashes = [f"c{n:03d}" for n in range(20)]
    for bundle_hash in hashes:
        write_bif(tmp_path / "plex", bundle_hash)
    broken = str(PlexBundleAdapter.bundle_bif_path(str(tmp_path / "plex"), hashes[0]))

    def stat(path, *args, **kwargs):
        if str(path) == broken:
            raise OSError(5, "Input/output error", str(path))
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(plex.os, "stat", stat)
    lines: list[str] = []
    sink = logger.add(lambda message: lines.append(message.record["message"]), level="WARNING")
    items = [_movie(h, f"/m/{h}.mkv", h, SD_FLAG) for h in hashes]

    result = _run(monkeypatch, tmp_path, _cfg(tmp_path, [_lib()]), items)
    logger.remove(sink)

    cell = _cell(result, "1", Feature.PREVIEWS)
    assert (cell.state, cell.done, cell.todo) == (CellState.COUNTED, 19, 1)
    assert len(lines) == 1
    assert "1 of 20 files in Movies on Plex" in lines[0]


def test_a_library_whose_previews_were_never_made_is_counted(monkeypatch, tmp_path):
    result = _two_previews(monkeypatch, tmp_path)

    cell = _cell(result, "1", Feature.PREVIEWS)
    assert (cell.state, cell.done, cell.todo) == (CellState.COUNTED, 0, 2)


@pytest.mark.parametrize("width", [12, 14])
def test_part_rows_of_another_width_are_refused_as_an_unexpected_shape(width):
    raw = {"parts": [list(range(width))], "loudness_streams": [], "audio_counts": [], "markers": [], "chapters": []}

    with pytest.raises(ValueError, match="unexpected shape"):
        plex._rows_from({**raw, "durations": []}, {})


def test_one_library_failing_in_the_database_count_does_not_hide_the_other(monkeypatch, tmp_path):
    real = plex._tally_library

    def tally(scope, *args, **kwargs):
        if scope.library_id == "1":
            raise RuntimeError("bad row")
        return real(scope, *args, **kwargs)

    monkeypatch.setattr(plex, "_tally_library", tally)
    cfg = _cfg(tmp_path, [_lib(), _lib("2", "TV", "show")])

    result = _run(monkeypatch, tmp_path, cfg, [_movie("A", "/m/a.mkv"), _episode("E", "/tv/e.mkv")])

    first = _cell(result, "1", Feature.PREVIEWS)
    assert (first.state, first.reason) == (CellState.ERROR, "bad row")
    second = _cell(result, "2", Feature.PREVIEWS)
    assert (second.state, second.total) == (CellState.COUNTED, 1)


def _api_video(number, file):
    return f'<Video type="movie" ratingKey="{number}" title="T{number}"><Media><Part file="{file}"/></Media></Video>'


def _api_count(tmp_path, cfg, query):
    server = _api_server()
    server.connect.return_value.query.side_effect = query
    return plex._count_from_api(
        cfg,
        server,
        plex.library_scopes(cfg),
        unavailable=plex.NEEDS_DATABASE,
        cancel_check=lambda: False,
        progress=lambda *_: None,
    )


def test_one_library_failing_in_the_api_count_does_not_hide_the_other(tmp_path):
    def query(key, **_kwargs):
        if "/sections/1/" in key:
            raise requests.ConnectionError("refused")
        return ET.fromstring(f"<MediaContainer>{_api_video(1, '/tv/a.mkv')}</MediaContainer>")

    libraries, todo = _api_count(tmp_path, _cfg(tmp_path, [_lib(), _lib("2", "TV", "show")]), query)

    first = libraries[0].cells[Feature.PREVIEWS]
    assert (first.state, first.reason) == (CellState.ERROR, "refused")
    assert libraries[1].cells[Feature.PREVIEWS].state == CellState.COUNTED
    assert [t.path for t in todo] == ["/tv/a.mkv"]


def test_the_api_count_maps_paths_and_leaves_excluded_files_out(tmp_path):
    cfg = _cfg(
        tmp_path,
        [_lib()],
        path_mappings=[{"remote_prefix": "/plex", "local_prefix": "/local"}],
        exclude_paths=[{"value": "/local/skip", "type": "path"}],
    )
    videos = _api_video(1, "/plex/a.mkv") + _api_video(2, "/plex/skip/b.mkv")

    libraries, todo = _api_count(
        tmp_path, cfg, lambda _key, **_kwargs: ET.fromstring(f"<MediaContainer>{videos}</MediaContainer>")
    )

    assert libraries[0].cells[Feature.PREVIEWS].total == 1
    assert [t.path for t in todo] == ["/local/a.mkv"]


def test_an_error_from_plex_is_shown_without_the_password_in_its_url(tmp_path):
    def query(_key, **_kwargs):
        raise requests.HTTPError("500 Server Error for url: http://user:hunter2@host:32400/library")

    libraries, _todo = _api_count(tmp_path, _cfg(tmp_path, [_lib()]), query)

    reason = libraries[0].cells[Feature.PREVIEWS].reason
    assert "****@host" in reason and "hunter2" not in reason


def _paged_answer(videos):
    def query(_key, *, headers, **_kwargs):
        start, size = int(headers["X-Plex-Container-Start"]), int(headers["X-Plex-Container-Size"])
        return ET.fromstring(f"<MediaContainer>{''.join(videos[start : start + size])}</MediaContainer>")

    return query


def test_the_api_count_asks_for_a_library_a_page_at_a_time(monkeypatch, tmp_path):
    monkeypatch.setattr(plex_library, "_LIST_ITEMS_PAGE_SIZE", 2)
    server = _api_server()
    server.connect.return_value.query.side_effect = _paged_answer([_api_video(n, f"/m/{n}.mkv") for n in range(5)])
    cfg = _cfg(tmp_path, [_lib()])
    cfg.output = {}

    result = plex.count_plex(cfg, server, nothing_found={}, cancel_check=lambda: False, progress=lambda *_: None)

    headers = [call.kwargs["headers"] for call in server.connect.return_value.query.call_args_list]
    assert [h["X-Plex-Container-Start"] for h in headers] == ["0", "2", "4"]
    assert _cell(result, "1", Feature.PREVIEWS).total == 5


def test_a_page_cut_short_is_asked_for_again(monkeypatch, tmp_path):
    monkeypatch.setattr("media_preview_generator.servers.plex_client.time.sleep", lambda _seconds: None)
    server = _api_server()
    answer = ET.fromstring(f"<MediaContainer>{_api_video(1, '/m/a.mkv')}</MediaContainer>")
    server.connect.return_value.query.side_effect = [ET.ParseError("cut short"), answer]
    cfg = _cfg(tmp_path, [_lib()])
    cfg.output = {}

    result = plex.count_plex(cfg, server, nothing_found={}, cancel_check=lambda: False, progress=lambda *_: None)

    assert _cell(result, "1", Feature.PREVIEWS).total == 1


@pytest.mark.parametrize("fails", [False, True], ids=["between-pages", "while-waiting-to-try-again"])
def test_a_cancel_stops_the_api_count_before_the_next_page(monkeypatch, tmp_path, fails):
    monkeypatch.setattr(plex_library, "_LIST_ITEMS_PAGE_SIZE", 2)
    monkeypatch.setattr("media_preview_generator.servers.plex_client.time.sleep", lambda _seconds: None)
    cancelled = []
    answer = _paged_answer([_api_video(n, f"/m/{n}.mkv") for n in range(6)])

    def query(key, **kwargs):
        cancelled.append(True)
        if fails:
            raise requests.ConnectionError("refused")
        return answer(key, **kwargs)

    server = _api_server()
    server.connect.return_value.query.side_effect = query
    cfg = _cfg(tmp_path, [_lib()])
    cfg.output = {}

    with pytest.raises(CheckCancelled):
        plex.count_plex(cfg, server, nothing_found={}, cancel_check=lambda: bool(cancelled), progress=lambda *_: None)

    assert server.connect.return_value.query.call_count == 1


def test_older_answers_count_only_the_files_the_cell_counts_as_finished(monkeypatch, tmp_path):
    items = [
        _episode("Done", "/tv/done.mkv", tags=["intro"]),
        _episode("Nothing", "/tv/nothing.mkv"),
        _episode("Todo", "/tv/todo.mkv"),
        _episode("Unreadable", "/tv/bad.mkv"),
        _episode("Current", "/tv/current.mkv", tags=["intro"]),
    ]
    cfg = _cfg(tmp_path, [_lib("2", "TV", "show")])
    found = {"/tv/nothing.mkv": {Feature.INTRO}}
    unreadable = {Feature.INTRO: frozenset({"/tv/bad.mkv"})}
    older = {
        Feature.INTRO: frozenset({"/tv/done.mkv", "/tv/nothing.mkv", "/tv/todo.mkv", "/tv/bad.mkv", "/tv/gone.mkv"})
    }

    without = _run(monkeypatch, tmp_path, cfg, items, nothing_found=found, unreadable=unreadable)
    (tmp_path / "plex.db").unlink()
    with_older = _run(monkeypatch, tmp_path, cfg, items, nothing_found=found, unreadable=unreadable, older=older)

    intro = _cell(with_older, "2", Feature.INTRO)
    assert (intro.older, intro.done, intro.nothing_found, intro.cant_do, intro.todo) == (2, 2, 1, 1, 1)
    assert _cell(with_older, "2", Feature.CREDITS).older == 0
    assert _cell(without, "2", Feature.INTRO).older == 0
    assert _cell(without, "2", Feature.INTRO).todo == intro.todo
    assert with_older.todo == without.todo


def test_older_answers_match_a_path_in_another_unicode_form(monkeypatch, tmp_path):
    items = [_episode("Pilot", unicodedata.normalize("NFD", "/tv/Engaño.mkv"), tags=["credits"])]
    older = {Feature.CREDITS: frozenset({unicodedata.normalize("NFC", "/tv/Engaño.mkv")})}

    result = _run(monkeypatch, tmp_path, _cfg(tmp_path, [_lib("2", "TV", "show")]), items, older=older)

    assert _cell(result, "2", Feature.CREDITS).older == 1


def _full_item(title, file, *, done=False, looked=False):
    """An episode with audio and a missing chapter thumbnail: every feature counts it."""
    item = _episode(title, file, tags=["intro", "credits"] if done else [])
    mark = _VOICE_MARK if done else None
    item["parts"] = [{"file": file, "hash": None, "extra_data": mark, "audio": [_FULL_LOUDNESS if done else None]}]
    return _with_chapters(item, [(0, ""), (60_000, "")])


def _folder_run(monkeypatch, tmp_path, items, *, voice_parts=(), **kwargs):
    cfg = _cfg(
        tmp_path,
        [Library(id="2", name="TV", remote_paths=("/tv",), enabled=True, kind="show")],
        voice=_VOICE_ON,
        exclude_paths=[{"value": "/new/skip", "type": "path"}],
    )
    cfg.output["chapter_thumbnails"] = True
    monkeypatch.setattr(plex, "create_voice_db", lambda cfg, server, **kw: _VoiceDb(set(voice_parts)))
    return _run(monkeypatch, tmp_path, cfg, items, **kwargs)


_SAVED_FOLDER_FEATURES = (Feature.LOUDNESS, Feature.VOICE, Feature.INTRO, Feature.CREDITS)


def test_files_outside_the_saved_folders_are_not_to_do(monkeypatch, tmp_path):
    items = [_full_item("In", "/tv/a.mkv"), _full_item("New", "/new/films/b.mkv")]

    result = _folder_run(monkeypatch, tmp_path, items)

    for feature in _SAVED_FOLDER_FEATURES:
        cell = _cell(result, "2", feature)
        assert (cell.total, cell.not_covered, cell.todo) == (2, 1, 1), feature
        assert (cell.not_covered_folders, cell.not_covered_more_folders) == (("/new/films",), False), feature
        assert [t.path for t in result.todo if t.feature == feature] == ["/tv/a.mkv"], feature
    for feature in (Feature.PREVIEWS, Feature.CHAPTERS):
        cell = _cell(result, "2", feature)
        assert (cell.not_covered, cell.not_covered_folders, cell.todo) == (0, (), 2), feature
        assert [t.path for t in result.todo if t.feature == feature] == ["/tv/a.mkv", "/new/films/b.mkv"], feature


def test_done_nothing_found_and_unreadable_outside_files_keep_their_count(monkeypatch, tmp_path):
    items = [
        _full_item("Done", "/new/done.mkv", done=True),
        _full_item("Looked", "/new/looked.mkv"),
        _full_item("Broken", "/new/broken.mkv"),
    ]
    looked = {"/new/looked.mkv": {Feature.INTRO, Feature.CREDITS}}
    unreadable = {feature: frozenset({"/new/broken.mkv"}) for feature in _SAVED_FOLDER_FEATURES}

    result = _folder_run(monkeypatch, tmp_path, items, voice_parts={1}, nothing_found=looked, unreadable=unreadable)

    for feature in (Feature.LOUDNESS, Feature.VOICE):
        cell = _cell(result, "2", feature)
        assert (cell.done, cell.cant_do, cell.not_covered, cell.todo) == (1, 1, 1, 0), feature
    for feature in (Feature.INTRO, Feature.CREDITS):
        cell = _cell(result, "2", feature)
        assert (cell.done, cell.nothing_found, cell.cant_do, cell.not_covered) == (1, 1, 1, 0), feature
        assert cell.not_covered_folders == (), feature


def test_excluded_outside_file_is_not_counted_at_all(monkeypatch, tmp_path):
    items = [_full_item("In", "/tv/a.mkv"), _full_item("Skipped", "/new/skip/b.mkv")]

    result = _folder_run(monkeypatch, tmp_path, items)

    for feature in _SAVED_FOLDER_FEATURES:
        cell = _cell(result, "2", feature)
        assert (cell.total, cell.not_covered, cell.not_covered_folders) == (1, 0, ()), feature


def test_outside_files_are_not_counted_as_older_results(monkeypatch, tmp_path):
    items = [
        _full_item("In", "/tv/a.mkv", done=True),
        _full_item("Done", "/new/done.mkv", done=True),
        _full_item("Looked", "/new/looked.mkv"),
    ]
    looked = {"/new/looked.mkv": {Feature.INTRO, Feature.CREDITS}}
    everything = frozenset({"/tv/a.mkv", "/new/done.mkv", "/new/looked.mkv"})

    result = _folder_run(
        monkeypatch,
        tmp_path,
        items,
        nothing_found=looked,
        older={Feature.INTRO: everything, Feature.CREDITS: everything},
    )

    for feature in (Feature.INTRO, Feature.CREDITS):
        cell = _cell(result, "2", feature)
        assert (cell.done, cell.nothing_found, cell.older) == (2, 1, 1), feature
