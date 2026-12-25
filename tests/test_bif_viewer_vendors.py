"""The per-server preview search for Emby and Jellyfin, and the two routes that read Jellyfin's trickplay sheets."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from media_preview_generator.servers.base import MediaItem
from media_preview_generator.servers.emby import EmbyServer
from media_preview_generator.servers.jellyfin import JellyfinServer
from media_preview_generator.web.settings_manager import get_settings_manager
from tests.conftest import write_bif

SHARED_FLASK_APP = "signed_in"

GUID = "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"


@pytest.fixture
def get(client, auth_headers):
    return lambda url, **query: client.get(url, query_string=query, headers=auth_headers)


@pytest.fixture
def films(tmp_path) -> Path:
    """A library folder the server knows as ``/remote``."""
    folder = tmp_path / "films"
    folder.mkdir()
    return folder


@pytest.fixture
def configure(films):
    """Save one server of a type, with the library and its path mapping."""

    def save(server_type: str, output: dict) -> None:
        server = {
            "id": "server-1",
            "type": server_type,
            "name": server_type,
            "enabled": True,
            "url": "http://server",
            "auth": {"api_key": "key"},
            "libraries": [{"id": "1", "name": "Films", "remote_paths": ["/remote"], "enabled": True}],
            "path_mappings": [{"remote_prefix": "/remote", "local_prefix": str(films)}],
            "output": output,
        }
        get_settings_manager().set("media_servers", [server])

    return save


@pytest.fixture
def search(get, monkeypatch):
    """The rows found for a film that the server's own search returns."""

    def find(server_class: type, item_id: str = "42") -> list[dict]:
        item = MediaItem(id=item_id, library_id="1", title="Film", remote_path="/remote/Film.mkv")
        monkeypatch.setattr(server_class, "search_items", lambda self, query, limit: [item])
        resp = get("/api/bif/servers/server-1/search", q="film")
        assert resp.status_code == 200
        return resp.get_json()["results"]

    return find


@pytest.mark.parametrize("made", [True, False])
def test_an_emby_row_names_the_bif_beside_the_video(configure, search, films, made, set_frame_interval):
    set_frame_interval(5)
    configure("emby", {"width": 480})
    bif = films / "Film-480-5.bif"
    if made:
        write_bif(bif, frames=1)

    (row,) = search(EmbyServer)

    assert row["media_file"] == str(films / "Film.mkv")
    assert row["preview_kind"] == "bif"
    assert row["preview_path"] == str(bif)
    assert row["preview_exists"] is made


@pytest.mark.parametrize(
    ("config_folder", "item_id"), [("", GUID), ("/jellyfin", "not-a-guid")], ids=["no-config-folder", "bad-id"]
)
def test_an_off_media_jellyfin_row_without_a_known_place_has_no_preview(configure, search, config_folder, item_id):
    configure("jellyfin", {"save_with_media": False, "jellyfin_config_folder": config_folder})

    (row,) = search(JellyfinServer, item_id)

    assert (row["preview_kind"], row["preview_path"], row["preview_exists"]) == ("trickplay", "", False)


@pytest.mark.parametrize(("server_type", "server_class"), [("emby", EmbyServer), ("jellyfin", JellyfinServer)])
def test_a_search_the_server_fails_is_a_502(configure, get, monkeypatch, server_type, server_class):
    configure(server_type, {})

    def refuse(self, query, limit):
        raise ConnectionError("connection refused")

    monkeypatch.setattr(server_class, "search_items", refuse)

    resp = get("/api/bif/servers/server-1/search", q="film")

    assert resp.status_code == 502
    assert resp.get_json() == {"error": "search failed: connection refused", "results": []}


def test_a_failed_search_answers_without_the_token_in_the_librarys_message(configure, get, monkeypatch):
    configure("emby", {})

    def refuse(self, query, limit):
        raise ConnectionError("GET http://emby:8096/Items?api_key=s3cr3t-token failed")

    monkeypatch.setattr(EmbyServer, "search_items", refuse)

    resp = get("/api/bif/servers/server-1/search", q="film")

    assert "s3cr3t-token" not in resp.get_json()["error"]


@pytest.fixture
def sheets(configure, films) -> Path:
    """Jellyfin's trickplay folder of a film: two sheets of 2x2 thumbnails, the second with one thumbnail."""
    configure("jellyfin", {})
    folder = films / "Film.trickplay" / "20 - 2x2"
    folder.mkdir(parents=True)
    Image.new("RGB", (32, 16), (200, 0, 0)).save(folder / "0.jpg", "JPEG")
    # Thumbnails of 16x8 fall on JPEG's 8x8 blocks, so the empty ones stay exactly black.
    last = Image.new("RGB", (32, 16), (0, 0, 0))
    last.paste((0, 200, 0), (0, 0, 16, 8))
    last.save(folder / "1.jpg", "JPEG", quality=95, subsampling=0)
    return folder


@pytest.mark.parametrize(("sent", "interval_ms"), [({}, 10000), ({"interval_ms": "2500"}, 2500)])
def test_trickplay_info_describes_the_sheets(get, sheets, sent, interval_ms):
    resp = get("/api/bif/trickplay/info", server_id="server-1", path=str(sheets), **sent)

    assert resp.status_code == 200
    info = resp.get_json()
    assert info["interval_ms"] == interval_ms
    assert (info["tile_width"], info["tile_height"], info["frames_per_sheet"]) == (2, 2, 4)
    assert (info["thumb_width"], info["thumb_height"]) == (16, 8)
    assert (info["sheet_count"], info["thumbnail_count"]) == (2, 5)
    assert info["sheets_dir"] == info["manifest_path"] == str(sheets)
    assert [sheet["path"] for sheet in info["sheets"]] == [str(sheets / "0.jpg"), str(sheets / "1.jpg")]


def test_trickplay_info_refuses_an_interval_that_is_not_a_number(get, sheets):
    resp = get("/api/bif/trickplay/info", server_id="server-1", path=str(sheets), interval_ms="ten")

    assert resp.status_code == 400
    assert resp.get_json() == {"error": "interval_ms must be an integer"}


def _frame(get, sheets: Path, **query):
    return get("/api/bif/trickplay/frame", server_id="server-1", sheets_dir=str(sheets), **query)


def test_a_trickplay_frame_is_cut_from_its_place_on_its_sheet(get, sheets):
    resp = _frame(get, sheets, index=4, tile_width=2, tile_height=2)

    assert resp.status_code == 200
    with Image.open(BytesIO(resp.data)) as thumbnail:
        red, green, _blue = thumbnail.convert("RGB").getpixel((8, 4))
        assert thumbnail.size == (16, 8)
    assert green > 150 > red


@pytest.mark.parametrize("tiles", [{"tile_width": 33, "tile_height": 2}, {"tile_width": 2, "tile_height": 17}])
def test_more_thumbnails_than_a_sheet_has_pixels_is_a_bad_request(get, sheets, tiles):
    resp = _frame(get, sheets, index=0, **tiles)

    assert resp.status_code == 400
    assert resp.get_json() == {
        "error": f"A sheet of 32x16 pixels can't hold {tiles['tile_width']}x{tiles['tile_height']} thumbnails"
    }


def test_as_many_thumbnails_as_a_sheet_has_pixels_are_served(get, sheets):
    assert _frame(get, sheets, index=0, tile_width=32, tile_height=16).status_code == 200
