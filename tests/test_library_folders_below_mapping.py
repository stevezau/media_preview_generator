"""A server's library folder ``/plexmedia`` whose path mappings name folders inside it (``/plexmedia/movies``, ``/plexmedia/tv``).

Ownership resolves such a library to both local folders (``servers.ownership.library_local_folders``). These are the
other places that translate a library folder, which must find the same ones.
"""

from __future__ import annotations

from types import SimpleNamespace

from media_preview_generator.markers import missing
from media_preview_generator.nodes import mappings as nm
from media_preview_generator.nodes.protocol import PathMapping
from media_preview_generator.servers.base import Library, ServerConfig, ServerType
from media_preview_generator.servers.ownership import library_index
from media_preview_generator.web import job_details
from media_preview_generator.web.routes import api_markers


def _rows(tmp_path) -> list[dict[str, str]]:
    return [
        {"remote_prefix": "/plexmedia/movies", "local_prefix": str(tmp_path / "disk1" / "movies")},
        {"remote_prefix": "/plexmedia/tv", "local_prefix": str(tmp_path / "disk2" / "tv")},
    ]


def _config(tmp_path) -> ServerConfig:
    return ServerConfig(
        id="p1",
        type=ServerType.PLEX,
        name="Home",
        enabled=True,
        url="http://plex",
        auth={},
        libraries=[Library("1", "All", ("/plexmedia",))],
        path_mappings=_rows(tmp_path),
    )


def _video(tmp_path, *parts: str) -> str:
    path = tmp_path.joinpath(*parts)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    return str(path)


def test_a_missing_file_lies_under_the_mapped_folder_inside_the_library(tmp_path):
    folder = str(tmp_path / "disk2" / "tv")

    assert missing.disk_roots(f"{folder}/Show/e1.mkv", [_config(tmp_path)]) == (folder,)


def test_the_markers_routes_accept_files_under_each_mapped_folder(tmp_path):
    registry = SimpleNamespace(configs=lambda: [_config(tmp_path)])

    roots = api_markers._library_roots(registry)

    assert {str(tmp_path / "disk1" / "movies"), str(tmp_path / "disk2" / "tv")} <= set(roots)


def test_a_jobs_file_under_a_mapped_folder_is_counted_in_the_library(tmp_path):
    configs = [_config(tmp_path)]
    path = str(tmp_path / "disk1" / "movies" / "Film" / "film.mkv")

    matches = job_details._library_matches(path, configs, library_index(configs))

    assert [(m.server_id, m.library_id) for m in matches] == [("p1", "1")]


class _SeesEverything:
    def access_check(self, mappings, files):
        return {"results": [{"path": f["path"], "ok": True} for f in files]}


def test_test_access_checks_each_mapped_folder_and_lists_no_folder_that_isnt_one(tmp_path):
    movie = _video(tmp_path, "disk1", "movies", "Film", "film.mkv")
    episode = _video(tmp_path, "disk2", "tv", "Show", "e1.mkv")
    server = {
        "id": "p1",
        "type": "plex",
        "name": "Home",
        "enabled": True,
        "url": "http://plex",
        "libraries": [{"id": "1", "name": "All", "remote_paths": ["/plexmedia"]}],
        "path_mappings": _rows(tmp_path),
    }

    result = nm.run_test_access(_SeesEverything(), [PathMapping(str(tmp_path), "/node")], [server])

    assert [(lib["app_root"], lib["ok"], [f["path"] for f in lib["files"]]) for lib in result["libraries"]] == [
        (str(tmp_path / "disk1" / "movies"), True, [movie]),
        (str(tmp_path / "disk2" / "tv"), True, [episode]),
    ]
