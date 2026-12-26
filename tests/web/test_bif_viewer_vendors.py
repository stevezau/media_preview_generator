"""The route that cuts one thumbnail out of Jellyfin's trickplay sheets."""

from __future__ import annotations

import threading
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from media_preview_generator.web.routes import api_bif
from media_preview_generator.web.settings_manager import get_settings_manager

SHARED_FLASK_APP = "signed_in"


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


def _frame(get, sheets: Path, **query):
    return get("/api/bif/trickplay/frame", server_id="server-1", sheets_dir=str(sheets), **query)


def test_a_trickplay_frame_is_cut_from_its_place_on_its_sheet(get, sheets):
    resp = _frame(get, sheets, index=4, tile_width=2, tile_height=2)

    assert resp.status_code == 200
    with Image.open(BytesIO(resp.data)) as thumbnail:
        red, green, _blue = thumbnail.convert("RGB").getpixel((8, 4))
        assert thumbnail.size == (16, 8)
    assert green > 150 > red


def test_only_so_many_sheets_are_decoded_at_once(get, sheets, monkeypatch):
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(api_bif, "_sheet_slots", slots)
    answers: list[int] = []
    page = threading.Thread(
        target=lambda: answers.append(_frame(get, sheets, index=0, tile_width=2, tile_height=2).status_code)
    )

    with slots:
        page.start()
        page.join(0.5)
        assert answers == []
    page.join(10)

    assert answers == [200]


@pytest.mark.parametrize("tiles", [{"tile_width": 33, "tile_height": 2}, {"tile_width": 2, "tile_height": 17}])
def test_more_thumbnails_than_a_sheet_has_pixels_is_a_bad_request(get, sheets, tiles):
    resp = _frame(get, sheets, index=0, **tiles)

    assert resp.status_code == 400
    assert resp.get_json() == {
        "error": f"A sheet of 32x16 pixels can't hold {tiles['tile_width']}x{tiles['tile_height']} thumbnails"
    }


def test_as_many_thumbnails_as_a_sheet_has_pixels_are_served(get, sheets):
    assert _frame(get, sheets, index=0, tile_width=32, tile_height=16).status_code == 200
