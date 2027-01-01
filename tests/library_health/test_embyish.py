"""Tests for library_health.embyish."""

import os
import unicodedata
from dataclasses import replace
from pathlib import Path

import pytest
import requests
from loguru import logger

from media_preview_generator.library_health import embyish
from media_preview_generator.library_health.embyish import count_embyish
from media_preview_generator.library_health.models import CellState, CheckCancelled, Feature
from media_preview_generator.servers import _embyish as client_module
from media_preview_generator.servers.base import Library, ServerConfig, ServerType
from tests.library_health.embyish_fixture import FakeEmbyishServer as _Server
from tests.library_health.embyish_fixture import embyish_item as _item

_MARKERS_ON = {"enabled": True, "library_ids": None}


def _cfg(server_type=ServerType.JELLYFIN, kind="show", markers=None, extra_libraries=(), **kwargs) -> ServerConfig:
    return ServerConfig(
        id="s1",
        type=server_type,
        name="Server",
        enabled=True,
        url="http://x",
        auth={},
        libraries=[Library(id="L1", name="Lib", remote_paths=("/",), enabled=True, kind=kind), *extra_libraries],
        markers=_MARKERS_ON if markers is None else markers,
        **kwargs,
    )


def _run(cfg, server, nothing_found=None, cancel=lambda: False, **kwargs):
    return count_embyish(
        cfg, server, nothing_found=nothing_found or {}, cancel_check=cancel, progress=lambda *a: None, **kwargs
    )


@pytest.fixture
def warnings():
    lines: list[str] = []
    sink = logger.add(lambda message: lines.append(message.record["message"]), level="WARNING")
    yield lines
    logger.remove(sink)


def _cells(result):
    return result.libraries[0].cells


def test_jellyfin_previews_from_trickplay_field():
    server = _Server([_item(1, Trickplay={"i1": {"320": {}}}), _item(2)])
    result = _run(_cfg(markers={"enabled": False}), server)
    cell = _cells(result)[Feature.PREVIEWS]
    assert (cell.total, cell.done, cell.todo) == (2, 1, 1)
    assert [t.item_id for t in result.todo] == ["i2"]
    assert result.todo[0].library_id == "L1"
    assert server.calls[0]["Fields"] == "Path,Trickplay,MediaSources"


def test_library_walk_counts_collection_movies_not_their_boxset():
    server = _Server([_item(1)])
    _run(_cfg(kind="movie", markers={"enabled": False}), server)
    assert server.calls[0]["CollapseBoxSetItems"] == "false"


def test_jellyfin_segments_intro_outro():
    server = _Server(
        [_item(1), _item(2)],
        segments={"i1": [{"Type": "Intro"}, {"Type": "Outro"}], "i2": [{"Type": "Commercial"}]},
    )
    result = _run(_cfg(), server, nothing_found={"/media/f2.mkv": {Feature.CREDITS}})
    cells = _cells(result)
    assert (cells[Feature.INTRO].total, cells[Feature.INTRO].done) == (2, 1)
    assert (cells[Feature.CREDITS].done, cells[Feature.CREDITS].nothing_found, cells[Feature.CREDITS].todo) == (1, 1, 0)
    assert {(t.feature, t.item_id) for t in result.todo if t.feature != Feature.PREVIEWS} == {(Feature.INTRO, "i2")}


def test_nothing_found_matches_a_path_in_another_unicode_form():
    server = _Server([_item(1, path=unicodedata.normalize("NFD", "/media/Engaño.mkv"))], segments={"i1": []})
    result = _run(_cfg(), server, nothing_found={unicodedata.normalize("NFC", "/media/Engaño.mkv"): {Feature.CREDITS}})
    credits = _cells(result)[Feature.CREDITS]
    assert (credits.nothing_found, credits.todo) == (1, 0)


def test_jellyfin_segment_errors_threshold(warnings):
    items = [_item(n) for n in range(10)]
    segments = {f"i{n}": [{"Type": "Intro"}] for n in range(8)}  # i8, i9 return None: 20% failed
    result = _run(_cfg(), _Server(items, segments))
    for feature in (Feature.INTRO, Feature.CREDITS):
        assert _cells(result)[feature].state == CellState.ERROR
        assert "didn't answer for 2 files" in _cells(result)[feature].reason
    assert not [t for t in result.todo if t.feature in (Feature.INTRO, Feature.CREDITS)]
    assert len(warnings) == 1
    assert "2 of 10 files" in warnings[0]


def test_jellyfin_few_segment_errors_count_as_todo_and_are_logged(warnings):
    items = [_item(n) for n in range(20)]
    segments = {f"i{n}": [{"Type": "Intro"}, {"Type": "Outro"}] for n in range(19)}
    result = _run(_cfg(), _Server(items, segments))
    assert _cells(result)[Feature.INTRO].state == CellState.COUNTED
    assert _cells(result)[Feature.INTRO].todo == 1
    assert len(warnings) == 1
    assert "1 of 20 files in Lib on Server" in warnings[0]
    assert "to do" in warnings[0]


def test_jellyfin_answering_for_every_file_logs_nothing(warnings):
    _run(_cfg(), _Server([_item(1)], segments={"i1": []}))
    assert warnings == []


@pytest.mark.parametrize(
    ("server_type", "server"),
    [
        (ServerType.EMBY, _Server([_item(1), _item(2)])),
        (ServerType.JELLYFIN, _Server([_item(1), _item(2)], segments={"i1": [], "i2": []})),
    ],
    ids=["emby", "jellyfin"],
)
def test_a_file_a_job_could_not_read_counts_as_cant_not_todo(tmp_path, server_type, server):
    videos = [str(tmp_path / f"f{n}.mkv") for n in (1, 2)]
    for video, item in zip(videos, server.items, strict=True):
        Path(video).write_bytes(b"v")
        item["Path"] = video
    broken = frozenset({videos[0]})
    unreadable = {Feature.PREVIEWS: broken, Feature.INTRO: broken}

    result = _run(_cfg(server_type), server, unreadable=unreadable)

    cells = _cells(result)
    for feature in (Feature.PREVIEWS, Feature.INTRO):
        assert (cells[feature].total, cells[feature].cant_do, cells[feature].todo) == (2, 1, 1), feature
    # The credits step never failed on it, so its credits are still to do.
    assert (cells[Feature.CREDITS].cant_do, cells[Feature.CREDITS].todo) == (0, 2)
    assert {(t.feature, t.item_id) for t in result.todo} == {
        (Feature.PREVIEWS, "i2"),
        (Feature.INTRO, "i2"),
        (Feature.CREDITS, "i1"),
        (Feature.CREDITS, "i2"),
    }


def test_what_an_unreadable_file_already_has_still_counts_as_done():
    server = _Server([_item(1, Trickplay={"i1": {"320": {}}})], segments={"i1": [{"Type": "Intro"}]})
    broken = frozenset({"/media/f1.mkv"})
    unreadable = {Feature.PREVIEWS: broken, Feature.INTRO: broken, Feature.CREDITS: broken}

    result = _run(_cfg(), server, nothing_found={"/media/f1.mkv": {Feature.CREDITS}}, unreadable=unreadable)

    cells = _cells(result)
    assert (cells[Feature.PREVIEWS].done, cells[Feature.PREVIEWS].cant_do) == (1, 0)
    assert (cells[Feature.INTRO].done, cells[Feature.INTRO].cant_do) == (1, 0)
    assert (cells[Feature.CREDITS].nothing_found, cells[Feature.CREDITS].cant_do) == (1, 0)


@pytest.mark.parametrize("server_type", [ServerType.EMBY, ServerType.JELLYFIN])
def test_unreadable_marker_results_are_an_error_not_work_to_do(tmp_path, server_type):
    video = tmp_path / "f1.mkv"
    video.write_bytes(b"v")
    server = _Server([_item(1, str(video), Trickplay={"i1": {"320": {}}})], segments={"i1": []})

    result = _run(_cfg(server_type), server, markers_error="Couldn't read markers.db")

    cells = _cells(result)
    for feature in (Feature.INTRO, Feature.CREDITS):
        assert (cells[feature].state, cells[feature].reason) == (CellState.ERROR, "Couldn't read markers.db")
    assert cells[Feature.PREVIEWS].state == CellState.COUNTED
    assert {t.feature for t in result.todo} <= {Feature.PREVIEWS}


def test_emby_markers_from_chapters():
    chapters = [{"MarkerType": "Chapter"}, {"MarkerType": "IntroStart"}, {"MarkerType": "IntroEnd"}]
    server = _Server([_item(1, Chapters=chapters), _item(2, Chapters=[{"MarkerType": "CreditsStart"}])])
    result = _run(_cfg(ServerType.EMBY), server)
    cells = _cells(result)
    assert (cells[Feature.INTRO].done, cells[Feature.INTRO].todo) == (1, 1)
    assert (cells[Feature.CREDITS].done, cells[Feature.CREDITS].todo) == (1, 1)
    assert server.calls[0]["Fields"] == "Path,Chapters"
    assert cells[Feature.LOUDNESS].state == CellState.NOT_APPLICABLE


def _emby_media(tmp_path: Path) -> list[dict]:
    (tmp_path / "Film (2000).mkv").write_bytes(b"v")
    (tmp_path / "Film (2000)-320-10.bif").write_bytes(b"bif")
    (tmp_path / "Other (2001).mkv").write_bytes(b"v")
    (tmp_path / "Empty (2002).mkv").write_bytes(b"v")
    (tmp_path / "Empty (2002)-320-10.bif").write_bytes(b"")
    return [
        _item(n, str(tmp_path / f"{name}.mkv"))
        for n, name in enumerate(["Film (2000)", "Other (2001)", "Empty (2002)"])
    ]


def test_emby_previews_from_sidecar_files(tmp_path):
    server = _Server(_emby_media(tmp_path))
    result = _run(_cfg(ServerType.EMBY, kind="movies", markers={"enabled": False}, output={}), server)
    cell = _cells(result)[Feature.PREVIEWS]
    assert (cell.total, cell.done, cell.todo) == (3, 1, 2)
    assert {t.item_id for t in result.todo} == {"i1", "i2"}


def test_emby_sidecars_are_looked_for_at_the_preview_width_and_the_global_interval(tmp_path, set_frame_interval):
    set_frame_interval(5)
    for name in ("Film-320-5.bif", "Other-320-10.bif", "Other-480-10.bif", "Other-480-5.bif"):
        (tmp_path / name).write_bytes(b"bif")
    server = _Server([_item(1, str(tmp_path / "Film.mkv")), _item(2, str(tmp_path / "Other.mkv"))])
    cfg = _cfg(ServerType.EMBY, kind="movies", markers={"enabled": False}, output={})

    result = _run(cfg, server)

    assert _cells(result)[Feature.PREVIEWS].done == 1
    assert [t.item_id for t in result.todo] == ["i2"]


def test_emby_sidecars_are_looked_for_where_this_app_sees_the_video(tmp_path):
    (tmp_path / "Film-320-10.bif").write_bytes(b"bif")
    mappings = [{"remote_prefix": "/emby/movies", "local_prefix": str(tmp_path)}]
    cfg = _cfg(ServerType.EMBY, kind="movies", markers={"enabled": False}, path_mappings=mappings)

    result = _run(cfg, _Server([_item(1, "/emby/movies/Film.mkv"), _item(2, "/emby/movies/Other.mkv")]))

    assert _cells(result)[Feature.PREVIEWS].done == 1
    assert [t.path for t in result.todo] == [str(tmp_path / "Other.mkv")]


def test_jellyfin_nothing_found_is_matched_by_this_apps_path():
    mappings = [{"remote_prefix": "/jf/tv", "local_prefix": "/media/tv"}]
    server = _Server([_item(1, "/jf/tv/a.mkv")], segments={"i1": []})

    result = _run(_cfg(path_mappings=mappings), server, nothing_found={"/media/tv/a.mkv": {Feature.INTRO}})

    assert (_cells(result)[Feature.INTRO].nothing_found, _cells(result)[Feature.CREDITS].todo) == (1, 1)


@pytest.mark.parametrize("server_type", [ServerType.EMBY, ServerType.JELLYFIN])
def test_a_library_with_everything_off_is_never_asked_about(server_type):
    off = Library(id="L1", name="Lib", remote_paths=(), enabled=False, kind="show")
    cfg = replace(_cfg(server_type, markers={"enabled": False}), libraries=[off])
    server = _Server([_item(1)])

    result = _run(cfg, server)

    assert server.calls == []
    assert _cells(result)[Feature.PREVIEWS].state == CellState.OFF
    assert (result.libraries[0].total, result.todo) == (0, [])


def test_jellyfin_trickplay_ids_match_with_or_without_dashes_in_any_case():
    dashed, plain = "0123ABCD-4567-89ab-CDEF-0123456789ab", "0123abcd456789abcdef0123456789ab"
    items = [
        {"Id": dashed, "Name": "A", "Path": "/media/a.mkv", "Trickplay": {plain: {"320": {}}}},
        {"Id": plain, "Name": "B", "Path": "/media/b.mkv", "Trickplay": {dashed: {"320": {}}}},
        {"Id": plain, "Name": "C", "Path": "/media/c.mkv", "Trickplay": {"f" * 32: {"320": {}}}},
    ]

    result = _run(_cfg(markers={"enabled": False}), _Server(items))

    assert [t.path for t in result.todo] == ["/media/c.mkv"]


def test_emby_scans_each_folder_once(tmp_path, monkeypatch):
    items = []
    for n in range(30):
        (tmp_path / f"v{n}.mkv").write_bytes(b"v")
        items.append(_item(n, str(tmp_path / f"v{n}.mkv")))
    scanned = []
    real = os.scandir
    monkeypatch.setattr(embyish.os, "scandir", lambda p: scanned.append(str(p)) or real(p))
    _run(_cfg(ServerType.EMBY, kind="movies", markers={"enabled": False}), _Server(items))
    assert scanned == [str(tmp_path)]


def _emby_cfg_rooted_at(root) -> ServerConfig:
    library = Library(id="L1", name="Lib", remote_paths=(str(root),), enabled=True, kind="movies")
    return replace(_cfg(ServerType.EMBY, markers={"enabled": False}), libraries=[library])


def _previews(root, *videos):
    result = _run(_emby_cfg_rooted_at(root), _Server([_item(n, str(path)) for n, path in enumerate(videos)]))
    return _cells(result)[Feature.PREVIEWS], result.todo


@pytest.mark.parametrize("mounted", [False, True], ids=["unmounted-folder-left-empty", "folder-gone"])
@pytest.mark.parametrize("parts", [("Film", "a.mkv"), ("a.mkv",)], ids=["video-in-a-folder", "video-in-the-root"])
def test_videos_under_a_media_folder_that_isnt_there_are_an_error_not_work_to_do(tmp_path, mounted, parts):
    root = tmp_path / "media"
    if not mounted:
        root.mkdir()

    cell, todo = _previews(root, root.joinpath(*parts))

    assert cell.state == CellState.ERROR
    assert cell.reason.startswith("Couldn't look for the previews of 1 of 1 files: ")
    assert todo == []


def test_videos_whose_own_folder_has_gone_from_a_mounted_library_are_to_do(tmp_path):
    (tmp_path / "Other film").mkdir()

    cell, todo = _previews(tmp_path, tmp_path / "Film" / "a.mkv")

    assert (cell.state, cell.todo, len(todo)) == (CellState.COUNTED, 1, 1)


def test_a_folder_this_app_may_not_list_is_an_error(tmp_path, monkeypatch, warnings):
    def scandir(path):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(embyish.os, "scandir", scandir)

    cell, todo = _previews(tmp_path, tmp_path / "a.mkv")

    assert cell.state == CellState.ERROR
    assert "Permission denied" in cell.reason
    assert todo == []
    assert len(warnings) == 1
    assert "1 of 1 files in Lib on Server" in warnings[0]


def test_a_few_folders_that_cant_be_listed_are_logged_and_counted_to_do(tmp_path, monkeypatch, warnings):
    videos = []
    for n in range(20):
        folder = tmp_path / f"v{n}"
        folder.mkdir()
        (folder / "a.mkv").write_bytes(b"v")
        videos.append(folder / "a.mkv")
    real = os.scandir

    def scandir(path):
        if str(path) == str(tmp_path / "v0"):
            raise OSError(116, "Stale file handle", str(path))
        return real(path)

    monkeypatch.setattr(embyish.os, "scandir", scandir)

    cell, _todo = _previews(tmp_path, *videos)

    assert (cell.state, cell.todo) == (CellState.COUNTED, 20)
    assert len(warnings) == 1
    assert "1 of 20 files" in warnings[0]


def test_an_error_from_the_server_is_shown_without_the_password_in_its_url(monkeypatch):
    monkeypatch.setattr(client_module.time, "sleep", lambda _s: None)

    class _Refusing(_Server):
        def _request(self, method, path, params=None, **kwargs):
            raise requests.HTTPError("500 Server Error for url: http://user:hunter2@host:8096/Items")

    result = _run(_cfg(markers={"enabled": False}), _Refusing([]))

    reason = _cells(result)[Feature.PREVIEWS].reason
    assert "****@host" in reason and "hunter2" not in reason


def test_paging_reads_all_pages(monkeypatch):
    monkeypatch.setattr(client_module, "_LIST_ITEMS_PAGE_SIZE", 2)
    server = _Server([_item(n, Trickplay={f"i{n}": {"1": {}}}) for n in range(5)])
    result = _run(_cfg(markers={"enabled": False}), server)
    assert [c["StartIndex"] for c in server.calls] == [0, 2, 4]
    assert _cells(result)[Feature.PREVIEWS].total == 5


def test_items_without_path_or_excluded_are_skipped():
    items = [{"Id": "x", "Name": "No path"}, _item(1, "/skip/a.mkv"), _item(2, "/media/b.mkv")]
    cfg = _cfg(markers={"enabled": False}, exclude_paths=[{"value": "/skip", "type": "path"}])
    result = _run(cfg, _Server(items))
    assert _cells(result)[Feature.PREVIEWS].total == 1


def test_episode_title():
    raw = _item(1, Type="Episode", SeriesName="Show", ParentIndexNumber=2, IndexNumber=3, Name="Pilot")
    result = _run(_cfg(markers={"enabled": False}), _Server([raw]))
    assert result.todo[0].title == "Show S02E03: Pilot"


def test_listing_failure_gives_error_cells_for_that_library(monkeypatch):
    monkeypatch.setattr(client_module.time, "sleep", lambda _s: None)
    result = _run(_cfg(), _Server([], fail_status=500))
    cells = _cells(result)
    assert cells[Feature.PREVIEWS].state == CellState.ERROR
    assert cells[Feature.LOUDNESS].state == CellState.NOT_APPLICABLE


def test_cancel_raises():
    with pytest.raises(CheckCancelled):
        _run(_cfg(), _Server([_item(1)]), cancel=lambda: True)


def test_first_page_timeout_is_retried(monkeypatch):
    slept = []
    monkeypatch.setattr(client_module.time, "sleep", slept.append)
    server = _Server([_item(1, Trickplay={"i1": {"1": {}}})], fail_first=1)
    result = _run(_cfg(markers={"enabled": False}), server)
    assert _cells(result)[Feature.PREVIEWS].state == CellState.COUNTED
    assert _cells(result)[Feature.PREVIEWS].total == 1
    assert sum(slept) == client_module._LIST_ITEMS_RETRY_BASE_WAIT_S
    assert server.timeouts == [client_module._LIST_ITEMS_TIMEOUT_S] * 2


def test_failing_library_does_not_hide_the_other(monkeypatch):
    monkeypatch.setattr(client_module.time, "sleep", lambda _s: None)
    other = Library(id="L2", name="Other", remote_paths=(), enabled=True, kind="show")
    cfg = _cfg(markers={"enabled": False}, extra_libraries=[other])
    result = _run(cfg, _Server([_item(1, Trickplay={"i1": {"1": {}}})], fail_parent="L1"))
    first, second = result.libraries
    assert first.cells[Feature.PREVIEWS].state == CellState.ERROR
    assert (second.cells[Feature.PREVIEWS].state, second.cells[Feature.PREVIEWS].total) == (CellState.COUNTED, 1)


def test_cancel_during_backoff_stops_retrying(monkeypatch):
    slept = []
    cancelled = {"on": False}

    def sleep(seconds):
        slept.append(seconds)
        cancelled["on"] = True

    monkeypatch.setattr(client_module.time, "sleep", sleep)
    server = _Server([_item(1)], fail_status=500)

    with pytest.raises(CheckCancelled):
        _run(_cfg(markers={"enabled": False}), server, cancel=lambda: cancelled["on"])
    assert len(server.calls) == 1
    assert slept == [client_module._CANCEL_SLICE_S]


def test_cancel_between_attempts_stops_before_next_request(monkeypatch):
    monkeypatch.setattr(client_module.time, "sleep", lambda _s: None)
    server = _Server([_item(1)], fail_status=500)
    state = {"cancelled": False}
    real_request = server._request

    def request(*args, **kwargs):
        state["cancelled"] = True
        return real_request(*args, **kwargs)

    server._request = request
    with pytest.raises(CheckCancelled):
        _run(_cfg(markers={"enabled": False}), server, cancel=lambda: state["cancelled"])
    assert len(server.calls) == 1


def test_jellyfin_versions_counted_once_per_source_path():
    merged = _item(
        1,
        Trickplay={"s1": {"320": {}}},
        MediaSources=[{"Id": "s1", "Path": "/media/a-1080.mkv"}, {"Id": "s2", "Path": "/media/a-4k.mkv"}],
    )
    duplicate_source = _item(
        2, MediaSources=[{"Id": "s3", "Path": "/media/b.mkv"}, {"Id": "s4", "Path": "/media/b.mkv"}]
    )
    server = _Server([merged, duplicate_source])
    result = _run(_cfg(markers={"enabled": False}), server)
    assert "MediaSources" in server.calls[0]["Fields"]
    cell = _cells(result)[Feature.PREVIEWS]
    assert (cell.total, cell.done) == (3, 1)
    assert sorted(t.path for t in result.todo) == ["/media/a-4k.mkv", "/media/b.mkv"]


def test_emby_does_not_fan_out_on_media_sources(tmp_path):
    (tmp_path / "a.mkv").write_bytes(b"v")
    raw = _item(
        1,
        str(tmp_path / "a.mkv"),
        MediaSources=[{"Id": "x", "Path": "/other/1.mkv"}, {"Id": "y", "Path": "/other/2.mkv"}],
    )
    result = _run(_cfg(ServerType.EMBY, kind="movies", markers={"enabled": False}), _Server([raw]))
    assert _cells(result)[Feature.PREVIEWS].total == 1


def test_one_unanswered_file_is_worded_as_one():
    result = _run(_cfg(), _Server([_item(1)], segments={}))

    assert _cells(result)[Feature.INTRO].reason == "Jellyfin didn't answer for 1 file"


def test_a_folder_gone_from_a_disk_mapped_inside_a_library_is_to_do(tmp_path):
    first, second = tmp_path / "disk1", tmp_path / "disk2"
    first.mkdir()
    (second / "Other film").mkdir(parents=True)
    mappings = [
        {"remote_prefix": "/srv/movies/b", "local_prefix": str(second)},
        {"remote_prefix": "/srv/movies", "local_prefix": str(first)},
    ]
    library = Library(id="L1", name="Lib", remote_paths=("/srv/movies",), enabled=True, kind="movies")
    cfg = replace(_cfg(ServerType.EMBY, markers={"enabled": False}, path_mappings=mappings), libraries=[library])

    result = _run(cfg, _Server([_item(1, "/srv/movies/b/Film/a.mkv")]))

    cell = _cells(result)[Feature.PREVIEWS]
    assert (cell.state, cell.todo) == (CellState.COUNTED, 1)


@pytest.mark.parametrize("server_type", [ServerType.EMBY, ServerType.JELLYFIN])
def test_older_answers_count_only_the_files_the_cell_counts_as_finished(server_type):
    def server():
        marked = [1, 5]
        return _Server(
            [_item(n, Chapters=[{"MarkerType": "IntroStart"}] if n in marked else []) for n in range(1, 6)],
            segments={f"i{n}": [{"Type": "Intro"}] if n in marked else [] for n in range(1, 6)},
        )

    found = {"/media/f2.mkv": {Feature.INTRO}}
    unreadable = {Feature.INTRO: frozenset({"/media/f4.mkv"})}
    older = {Feature.INTRO: frozenset(f"/media/f{n}.mkv" for n in (1, 2, 3, 4, 9))}

    without = _run(_cfg(server_type), server(), nothing_found=found, unreadable=unreadable)
    with_older = _run(_cfg(server_type), server(), nothing_found=found, unreadable=unreadable, older=older)

    intro = _cells(with_older)[Feature.INTRO]
    assert (intro.older, intro.done, intro.nothing_found, intro.cant_do, intro.todo) == (2, 2, 1, 1, 1)
    assert _cells(with_older)[Feature.CREDITS].older == 0
    assert _cells(without)[Feature.INTRO].older == 0
    assert _cells(without)[Feature.INTRO].todo == intro.todo
    assert with_older.todo == without.todo


@pytest.mark.parametrize("server_type", [ServerType.EMBY, ServerType.JELLYFIN])
def test_marker_files_outside_the_saved_folders(server_type, tmp_path):
    inside, new = tmp_path / "tv" / "a.mkv", tmp_path / "new" / "b.mkv"
    for video in (inside, new):
        video.parent.mkdir()
        video.write_bytes(b"v")
    library = Library(id="L1", name="Lib", remote_paths=(str(inside.parent),), enabled=True, kind="show")
    cfg = replace(_cfg(server_type), libraries=[library])
    server = _Server([_item(1, str(inside)), _item(2, str(new))], segments={"i1": [], "i2": []})

    result = _run(cfg, server)

    for feature in (Feature.INTRO, Feature.CREDITS):
        cell = _cells(result)[feature]
        assert (cell.total, cell.not_covered, cell.todo) == (2, 1, 1), feature
        assert cell.not_covered_folders == (str(new.parent),), feature
        assert [t.path for t in result.todo if t.feature == feature] == [str(inside)], feature
    previews = _cells(result)[Feature.PREVIEWS]
    assert (previews.not_covered, previews.todo) == (0, 2)
    assert [t.path for t in result.todo if t.feature == Feature.PREVIEWS] == [str(inside), str(new)]


@pytest.mark.parametrize("server_type", [ServerType.EMBY, ServerType.JELLYFIN])
def test_marker_results_outside_the_saved_folders_are_not_older(server_type):
    library = Library(id="L1", name="Lib", remote_paths=("/media/tv",), enabled=True, kind="show")
    cfg = replace(_cfg(server_type), libraries=[library])
    paths = ["/media/tv/a.mkv", "/media/new/done.mkv", "/media/new/looked.mkv"]
    server = _Server(
        [_item(n, path, Chapters=[{"MarkerType": "IntroStart"}] if n < 3 else []) for n, path in enumerate(paths, 1)],
        segments={"i1": [{"Type": "Intro"}], "i2": [{"Type": "Intro"}], "i3": []},
    )

    result = _run(
        cfg,
        server,
        nothing_found={"/media/new/looked.mkv": {Feature.INTRO}},
        older={Feature.INTRO: frozenset(paths)},
    )

    intro = _cells(result)[Feature.INTRO]
    assert (intro.done, intro.nothing_found, intro.older) == (2, 1, 1)
