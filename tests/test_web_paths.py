"""Which folders the web routes accept a path from: the shared rule, and the preview viewer's roots per server type."""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

from media_preview_generator.servers import ServerRegistry
from media_preview_generator.web.routes._paths import clean_absolute_path, library_roots, path_under_roots
from media_preview_generator.web.settings_manager import get_settings_manager
from tests.conftest import write_bif

SHARED_FLASK_APP = True


@pytest.mark.parametrize(
    ("sent", "cleaned"),
    [
        ("/media/a.mkv", "/media/a.mkv"),
        ("  /media//tv/../a.mkv ", "/media/a.mkv"),
        ("/..", "/"),
        ("media/a.mkv", None),
        ("../media/a.mkv", None),
        ("/media/a\x00.mkv", None),
        ("", None),
        ("   ", None),
        (None, None),
        (5, None),
        (["/media/a.mkv"], None),
    ],
)
def test_only_an_absolute_path_without_null_bytes_is_kept(sent, cleaned):
    assert clean_absolute_path(sent) == cleaned


@pytest.mark.parametrize(
    ("path", "roots", "found"),
    [
        ("/media/a.mkv", ["/media"], "/media/a.mkv"),
        ("/media/a.mkv", ["/tv", "/media/"], "/media/a.mkv"),
        ("/media", ["/media/"], "/media"),
        ("/media/a.mkv", ["/"], "/media/a.mkv"),
        ("/", ["/"], "/"),
        ("/media2/a.mkv", ["/media"], None),
        ("/media/../etc/passwd", ["/media"], None),
        ("/media", ["/media/tv"], None),
        ("media/a.mkv", ["/"], None),
        ("/media/a.mkv", ["media"], None),
        ("/media/a.mkv", [], None),
    ],
)
def test_a_path_is_accepted_only_inside_a_root(path, roots, found):
    assert path_under_roots(path, roots) == found


def _server(server_type: str, **overrides) -> dict:
    return {
        "id": server_type,
        "type": server_type,
        "name": server_type,
        "enabled": True,
        "url": "http://server",
        "auth": {},
        "libraries": [],
        "path_mappings": [],
        "output": {},
        **overrides,
    }


def _library(name: str, folder: Path | str, *, enabled: bool = True) -> dict:
    return {"id": name, "name": name, "remote_paths": [str(folder)], "enabled": enabled}


def test_library_roots_are_every_enabled_servers_folders_as_this_app_sees_them():
    registry = ServerRegistry.from_settings(
        [
            _server(
                "emby",
                libraries=[_library("mapped", "/remote/tv"), _library("off", "/media/films", enabled=False)],
                path_mappings=[{"remote_prefix": "/remote", "local_prefix": "/local"}],
            ),
            _server("jellyfin", enabled=False, libraries=[_library("hidden", "/hidden")]),
        ]
    )

    assert library_roots(registry) == ["/local/tv", "/media/films"]


def _save_servers(*servers: dict) -> None:
    get_settings_manager().set("media_servers", list(servers))


def _sheets(video_folder: Path) -> Path:
    """A film's trickplay folder with one 20x20 sheet of 2x2 thumbnails, as Jellyfin keeps it beside the video."""
    folder = video_folder / "Film.trickplay" / "10 - 2x2"
    folder.mkdir(parents=True)
    Image.new("RGB", (20, 20), (200, 0, 0)).save(folder / "0.jpg", "JPEG")
    return folder


@pytest.fixture
def get(client, auth_headers):
    return lambda url, **query: client.get(url, query_string=query, headers=auth_headers)


@pytest.fixture
def frame(get):
    """The status of the viewer's request for a trickplay folder's first thumbnail."""

    def status(sheets_dir: Path) -> int:
        query = {"server_id": "jellyfin", "sheets_dir": str(sheets_dir), "index": 0, "tile_width": 2, "tile_height": 2}
        return get("/api/bif/trickplay/frame", **query).status_code

    return status


def test_jellyfin_without_mappings_shows_trickplay_inside_its_library_only(frame, get, tmp_path):
    inside, outside = _sheets(tmp_path / "films"), _sheets(tmp_path / "elsewhere")
    _save_servers(_server("jellyfin", libraries=[_library("films", tmp_path / "films")]))

    assert frame(inside) == 200
    assert frame(outside) == 403
    assert get("/api/bif/trickplay/info", server_id="jellyfin", path=str(inside)).status_code == 200
    assert get("/api/bif/trickplay/info", server_id="jellyfin", path=str(outside)).status_code == 400


def test_a_library_no_mapping_covers_is_shown_beside_one_that_is_mapped(frame, tmp_path):
    mapped, unmapped = _sheets(tmp_path / "local" / "tv"), _sheets(tmp_path / "films")
    _save_servers(
        _server(
            "jellyfin",
            libraries=[_library("tv", "/remote/tv"), _library("films", tmp_path / "films")],
            path_mappings=[{"remote_prefix": "/remote", "local_prefix": str(tmp_path / "local")}],
        )
    )

    assert frame(mapped) == 200
    assert frame(unmapped) == 200


@pytest.mark.parametrize(
    "server",
    [
        _server("jellyfin", libraries=[_library("all", "/")]),
        _server("jellyfin", path_mappings=[{"remote_prefix": "/remote", "local_prefix": "/"}]),
    ],
    ids=["library", "mapping"],
)
def test_the_disk_root_is_a_folder_like_any_other(frame, get, tmp_path, server):
    _save_servers(server)
    bif = write_bif(tmp_path / "Film-320-10.bif", frames=1)

    assert frame(_sheets(tmp_path)) == 200
    assert get("/api/bif/frame", path=bif, index=0).status_code == 200


def test_trickplay_reached_through_a_symlinked_library_is_shown(frame, tmp_path):
    _sheets(tmp_path / "disk1")
    (tmp_path / "films").symlink_to(tmp_path / "disk1")
    _save_servers(_server("jellyfin", libraries=[_library("films", tmp_path / "films")]))

    assert frame(tmp_path / "films" / "Film.trickplay" / "10 - 2x2") == 200


def test_off_media_jellyfin_shows_trickplay_from_its_config_folder(frame, tmp_path):
    sheets = _sheets(tmp_path / "jellyfin-config")
    output = {"save_with_media": False, "jellyfin_config_folder": str(tmp_path / "jellyfin-config")}
    _save_servers(_server("jellyfin", output=output))

    assert frame(sheets) == 200


@pytest.mark.parametrize("previews_on", [True, False])
def test_an_emby_preview_is_shown_whatever_the_librarys_preview_switch(get, tmp_path, previews_on):
    bif = write_bif(tmp_path / "films" / "Film-320-10.bif", frames=1)
    _save_servers(_server("emby", libraries=[_library("films", tmp_path / "films", enabled=previews_on)]))

    assert get("/api/bif/info", path=bif).status_code == 200
    assert get("/api/bif/frame", path=bif, index=0).status_code == 200


def test_a_plex_preview_is_shown_from_each_servers_own_config_folder(get, tmp_path):
    first, second = (write_bif(tmp_path / name / "Media" / "index-sd.bif", frames=1) for name in ("plex1", "plex2"))
    _save_servers(
        _server("plex", output={"plex_config_folder": str(tmp_path / "plex1")}),
        _server("plex", id="plex-2", output={"plex_config_folder": str(tmp_path / "plex2")}),
    )

    assert get("/api/bif/frame", path=first, index=0).status_code == 200
    assert get("/api/bif/frame", path=second, index=0).status_code == 200


def test_a_preview_of_a_disabled_server_or_outside_every_folder_is_refused(get, tmp_path):
    hidden = write_bif(tmp_path / "hidden" / "Film-320-10.bif", frames=1)
    outside = write_bif(tmp_path / "Film-320-10.bif", frames=1)
    _save_servers(
        _server("emby", enabled=False, libraries=[_library("hidden", tmp_path / "hidden")]),
        _server("jellyfin", libraries=[_library("films", tmp_path / "films")]),
    )

    assert get("/api/bif/frame", path=hidden, index=0).status_code == 400
    assert get("/api/bif/frame", path=outside, index=0).status_code == 400


@pytest.mark.parametrize(
    "url",
    [
        "/api/settings/validate-local-path",
        "/api/settings/validate-plex-config-folder",
        "/api/settings/validate-jellyfin-config-folder",
    ],
)
def test_a_folder_field_refuses_a_path_without_its_leading_slash(client, auth_headers, tmp_path, monkeypatch, url):
    (tmp_path / "data").mkdir()
    monkeypatch.chdir(tmp_path)

    body = client.post(url, json={"path": "data"}, headers=auth_headers).get_json()

    assert body["exists"] is False
    assert body["error"] == "Invalid path. Enter the full path, starting with /."


def test_the_setup_check_refuses_paths_without_their_leading_slash(client, auth_headers, tmp_path, monkeypatch):
    (tmp_path / "data" / "Media" / "localhost").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)

    body = client.post(
        "/api/setup/validate-paths",
        json={
            "plex_config_folder": "data",
            "path_mappings": [{"remote_prefix": "/remote", "local_prefix": "data"}],
        },
        headers=auth_headers,
    ).get_json()

    assert body["valid"] is False
    assert body["errors"] == [
        "Invalid Plex config folder. Enter the full path, starting with /.",
        "Row 1 (/remote → data): invalid path. Enter the full path, starting with /.",
    ]
