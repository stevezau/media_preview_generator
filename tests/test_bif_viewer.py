"""Tests for BIF reader module and BIF viewer API endpoints."""

import os
import struct
from pathlib import Path

import pytest

from media_preview_generator.bif_reader import (
    read_bif_frame,
    read_bif_metadata,
    unpack_bif_to_jpegs,
)
from tests.conftest import write_bif
from tests.helpers.sign_in import sign_in

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_FRAME_DATA = [b"\xff\xd8\xff" + bytes([i] * 50) for i in range(5)]


def _write_test_bif(path: str, frames: list[bytes] = _FRAME_DATA, interval_ms: int = 2000) -> str:
    """``write_bif`` with this module's frames and interval."""
    return write_bif(path, jpegs=frames, multiplier_ms=interval_ms)


# ---------------------------------------------------------------------------
# BIF reader unit tests
# ---------------------------------------------------------------------------


class TestReadBifMetadata:
    """Test read_bif_metadata()."""

    def test_valid_bif(self, tmp_path):
        bif = _write_test_bif(str(tmp_path / "test.bif"))
        meta = read_bif_metadata(bif)

        assert meta.version == 0
        assert meta.frame_count == 5
        assert meta.frame_interval_ms == 2000
        assert len(meta.frame_offsets) == 5
        assert len(meta.frame_sizes) == 5
        assert all(s == 53 for s in meta.frame_sizes)
        assert meta.file_size > 0

    def test_single_frame(self, tmp_path):
        data = [b"\xff\xd8\xff\xe0"]
        bif = _write_test_bif(str(tmp_path / "one.bif"), frames=data)
        meta = read_bif_metadata(bif)
        assert meta.frame_count == 1
        assert meta.frame_sizes == [4]

    def test_file_not_found(self):
        with pytest.raises(FileNotFoundError):
            read_bif_metadata("/nonexistent/path.bif")

    def test_bad_magic(self, tmp_path):
        bad = tmp_path / "bad.bif"
        bad.write_bytes(b"\x00" * 128)
        with pytest.raises(ValueError, match="bad magic"):
            read_bif_metadata(str(bad))

    def test_truncated_header_raises(self, tmp_path):
        """A file shorter than the 64-byte header raises instead of returning made-up metadata."""
        bad = tmp_path / "truncated.bif"
        # Valid magic, but only 8 bytes total — every subsequent uint32
        # read should fail.
        bad.write_bytes(b"\x89BIF\r\n\x1a\n")
        with pytest.raises(ValueError, match="truncated"):
            read_bif_metadata(str(bad))

    def test_truncated_index_table_raises(self, tmp_path):
        """A cut-short index table raises ValueError: the routes answer 400 to ValueError, not to struct.error."""
        bad = tmp_path / "short_index.bif"
        with open(bad, "wb") as f:
            f.write(b"\x89BIF\r\n\x1a\n")
            f.write(struct.pack("<III", 0, 2, 1000))
            f.write(b"\x00" * 44)
            # One entry of the two the header promises.
            f.write(struct.pack("<II", 0, 80))
        with pytest.raises(ValueError, match="truncated"):
            read_bif_metadata(str(bad))

    def test_missing_sentinel_in_index_table_raises(self, tmp_path):
        """Without the 0xFFFFFFFF sentinel the last frame's size would be wrong, so the file is refused."""
        magic = bytes([0x89, 0x42, 0x49, 0x46, 0x0D, 0x0A, 0x1A, 0x0A])
        version = 0
        count = 1
        interval_ms = 1000
        bad = tmp_path / "no_sentinel.bif"
        with open(bad, "wb") as f:
            f.write(magic)
            f.write(struct.pack("<I", version))
            f.write(struct.pack("<I", count))
            f.write(struct.pack("<I", interval_ms))
            f.write(b"\x00" * 44)
            # Index entry: timestamp=0, offset=80
            f.write(struct.pack("<I", 0))
            f.write(struct.pack("<I", 80))
            # Sentinel slot is filled with WRONG values (not 0xFFFFFFFF).
            f.write(struct.pack("<I", 0))  # should be 0xFFFFFFFF
            f.write(struct.pack("<I", 84))
            # Frame data
            f.write(b"\xff\xd8\xff\xe0")
        with pytest.raises(ValueError, match="sentinel"):
            read_bif_metadata(str(bad))

    def test_reference_bif(self, reference_bif):
        """Validate parsing against the checked-in reference fixture."""
        meta = read_bif_metadata(reference_bif)
        assert meta.version == 0
        assert meta.frame_count == 3
        assert meta.frame_interval_ms == 5000
        assert meta.frame_sizes == [3, 3, 3]


class TestReadBifFrame:
    """Test read_bif_frame()."""

    def test_extract_each_frame(self, tmp_path):
        bif = _write_test_bif(str(tmp_path / "test.bif"))
        meta = read_bif_metadata(bif)
        for i, expected in enumerate(_FRAME_DATA):
            assert read_bif_frame(bif, i, meta) == expected

    def test_without_preloaded_metadata(self, tmp_path):
        bif = _write_test_bif(str(tmp_path / "test.bif"))
        assert read_bif_frame(bif, 0) == _FRAME_DATA[0]

    def test_index_out_of_range(self, tmp_path):
        bif = _write_test_bif(str(tmp_path / "test.bif"))
        with pytest.raises(IndexError):
            read_bif_frame(bif, 999)

    def test_negative_index(self, tmp_path):
        bif = _write_test_bif(str(tmp_path / "test.bif"))
        with pytest.raises(IndexError):
            read_bif_frame(bif, -1)


class TestUnpackBifToJpegs:
    """Round-trip every JPEG inside a BIF back to disk so the
    multi-server dispatcher can reuse Plex's existing BIF instead of
    re-running FFmpeg for sibling publishers (Jellyfin trickplay, etc.).
    """

    def test_writes_one_jpeg_per_frame(self, tmp_path):
        bif = _write_test_bif(str(tmp_path / "in.bif"))
        out = tmp_path / "frames"
        out.mkdir()

        count = unpack_bif_to_jpegs(bif, str(out))

        assert count == 5
        files = sorted(os.listdir(str(out)))
        assert files == ["00001.jpg", "00002.jpg", "00003.jpg", "00004.jpg", "00005.jpg"], (
            f"unpacked filenames must be 1-indexed and zero-padded so the FFmpeg-shaped consumer can walk them: {files!r}"
        )
        # Spot-check that the bytes round-trip identically — no JPEG
        # re-encoding step is involved, so byte equality is the contract.
        with open(str(out / "00001.jpg"), "rb") as f:
            assert f.read() == _FRAME_DATA[0]
        with open(str(out / "00005.jpg"), "rb") as f:
            assert f.read() == _FRAME_DATA[4]

    def test_returns_zero_when_bif_empty(self, tmp_path):
        bif = _write_test_bif(str(tmp_path / "empty.bif"), frames=[])
        out = tmp_path / "frames"
        out.mkdir()
        assert unpack_bif_to_jpegs(bif, str(out)) == 0
        assert os.listdir(str(out)) == []


# ---------------------------------------------------------------------------
# Web route / API fixtures
# ---------------------------------------------------------------------------


SHARED_FLASK_APP = "api_token"
MODULE_APP_SETTINGS = {"setup_complete": True}
MODULE_APP_AUTH_TOKEN = "test-token-12345678"


@pytest.fixture()
def app(shared_flask_app, tmp_path):
    from media_preview_generator.web.settings_manager import get_settings_manager

    get_settings_manager().set("plex_config_folder", str(tmp_path / "plex"))
    return shared_flask_app


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def authed_client(client):
    sign_in(client)
    return client


def _api_headers() -> dict:
    return {"Authorization": "Bearer test-token-12345678"}


def _configure_server(server_id: str, server_type: str, **fields) -> str:
    """Save one enabled server entry, the only one in settings; ``fields`` override the defaults. Returns its id."""
    from media_preview_generator.web.settings_manager import get_settings_manager

    entry = {
        "id": server_id,
        "type": server_type,
        "name": server_id,
        "enabled": True,
        "url": "http://server.test",
        "auth": {},
        "libraries": [],
        "path_mappings": [],
    }
    get_settings_manager().set("media_servers", [{**entry, **fields}])
    return server_id


def _configure_jellyfin_server(local_prefix: Path) -> str:
    return _configure_server(
        "jf-1",
        "jellyfin",
        url="http://x:8096",
        path_mappings=[{"remote_prefix": "/jf", "local_prefix": str(local_prefix)}],
        output={"adapter": "jellyfin_trickplay", "width": 320, "frame_interval": 5},
    )


def _outside_paths(tmp_path: Path, root: Path, name: str) -> dict[str, str]:
    """``name`` in folders outside ``root``, spelled the ways a request could try to pass them off as inside."""
    return {
        "outside": str(tmp_path / "outside" / name),
        "dot-dot": f"{root}/../outside/{name}",
        "name-prefix": str(tmp_path / f"{root.name}-sibling" / name),
    }


_OUTSIDE = ["outside", "dot-dot", "name-prefix"]


@pytest.fixture()
def sample_bif(tmp_path):
    """Write a test BIF inside the tmp_path tree (under PLEX_DATA_ROOT)."""
    bif_dir = tmp_path / "plex" / "Media" / "localhost" / "a" / "bcdef.bundle" / "Contents" / "Indexes"
    bif_dir.mkdir(parents=True)
    return _write_test_bif(str(bif_dir / "index-sd.bif"))


# ---------------------------------------------------------------------------
# BIF viewer page route tests
# ---------------------------------------------------------------------------


class TestBifViewerPage:
    def test_requires_auth(self, client):
        # @login_required uses Flask's redirect() which is 302 by default —
        # pinning the status code catches a regression that flips to a 308
        # (permanent route move) where bookmarks would behave differently.
        resp = client.get("/bif-viewer", follow_redirects=False)
        assert resp.status_code == 302
        assert "/login" in resp.headers.get("Location", "")

    def test_old_address_redirects_to_the_inspector_when_authenticated(self, authed_client):
        # The Preview Inspector and its Intro & Credits tab are one Inspector page now.
        resp = authed_client.get("/bif-viewer?bif=/plex/x.bif", follow_redirects=False)
        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("/inspector?bif=%2Fplex%2Fx.bif")

    def test_inspector_renders_when_authenticated(self, authed_client):
        resp = authed_client.get("/inspector")
        assert resp.status_code == 200
        assert b'id="inspQuery"' in resp.data


# ---------------------------------------------------------------------------
# BIF info endpoint tests
# ---------------------------------------------------------------------------


class TestBifInfoEndpoint:
    def test_requires_auth(self, client, sample_bif):
        resp = client.get(f"/api/bif/info?path={sample_bif}")
        assert resp.status_code == 401

    def test_returns_metadata(self, client, sample_bif):
        resp = client.get(f"/api/bif/info?path={sample_bif}", headers=_api_headers())
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["frame_count"] == 5
        assert data["frame_interval_ms"] == 2000
        assert data["file_size"] > 0
        assert "created_at" in data
        assert "avg_frame_size" in data

    def test_missing_path(self, client):
        resp = client.get("/api/bif/info", headers=_api_headers())
        assert resp.status_code == 400

    def test_truncated_bif_answers_400(self, client, sample_bif):
        """A BIF cut short is a file the viewer can't read, not a server error."""
        magic = bytes([0x89, 0x42, 0x49, 0x46, 0x0D, 0x0A, 0x1A, 0x0A])
        Path(sample_bif).write_bytes(magic + struct.pack("<III", 0, 2, 1000) + b"\x00" * 44)

        resp = client.get(f"/api/bif/info?path={sample_bif}", headers=_api_headers())

        assert resp.status_code == 400
        assert "Couldn't read BIF" in resp.get_json()["error"]

    def test_media_file_path_gets_helpful_message(self, client):
        """A media file's path in place of a .bif gets an error that points to the search box."""
        from media_preview_generator.utils import VIDEO_EXTENSIONS

        # Drive the loop from the app's one list so adding/removing an extension
        # is automatically covered without hand-maintaining the test list.
        # Mixed-case `.MP4` separately verifies the helper's .lower() pass.
        cases = sorted(VIDEO_EXTENSIONS) + [".MP4"]
        for ext in cases:
            resp = client.get(
                f"/api/bif/info?path=/data/movies/Foo{ext}",
                headers=_api_headers(),
            )
            assert resp.status_code == 400, ext
            assert "media file path" in resp.get_json()["error"], ext
            assert "search box" in resp.get_json()["error"], ext

    def test_non_media_invalid_path_keeps_generic_message(self, client):
        """Non-media extensions retain the generic rejection message."""
        resp = client.get(
            "/api/bif/info?path=/etc/passwd",
            headers=_api_headers(),
        )
        assert resp.status_code == 400
        assert resp.get_json()["error"] == "Invalid or missing BIF file path"

    def test_suspect_frames_detected(self, client, tmp_path):
        """Frames under 500 bytes are flagged as suspect."""
        frames = [b"\xff" * 500, b"\xff\xd8" + bytes(10), b"\xff" * 600]
        bif_dir = tmp_path / "plex" / "test"
        bif_dir.mkdir(parents=True)
        bif_path = _write_test_bif(str(bif_dir / "index-sd.bif"), frames=frames)

        resp = client.get(f"/api/bif/info?path={bif_path}", headers=_api_headers())
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["suspect_frame_count"] == 1
        assert data["suspect_frame_indices"] == [1]

    @pytest.mark.parametrize("route", ["info", "frame"])
    @pytest.mark.parametrize("spelling", _OUTSIDE)
    def test_a_bif_outside_the_allowed_folders_is_refused(self, client, tmp_path, route, spelling):
        path = _outside_paths(tmp_path, tmp_path / "plex", "index-sd.bif")[spelling]
        real = Path(os.path.normpath(path))
        real.parent.mkdir(parents=True)
        _write_test_bif(str(real))

        resp = client.get(f"/api/bif/{route}", query_string={"path": path, "index": 0}, headers=_api_headers())

        assert resp.status_code == 400
        assert resp.get_json()["error"] == "Invalid or missing BIF file path"

    def test_allow_list_accepts_legacy_plex_prefix(self, client, tmp_path):
        """The allow-list maps a library folder through a ``plex_prefix`` mapping, as ownership does."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        # Build a real BIF inside a tmp tree and point a server entry
        # at it via the legacy plex_prefix key.
        media_dir = tmp_path / "media"
        media_dir.mkdir()
        bif_dir = media_dir / "Movies"
        bif_dir.mkdir()
        bif_path = _write_test_bif(str(bif_dir / "test.bif"))

        get_settings_manager().set(
            "media_servers",
            [
                {
                    "id": "emby-legacy",
                    "type": "emby",
                    "name": "Emby Legacy",
                    "enabled": True,
                    "url": "http://emby:8096",
                    "auth": {"api_key": "k"},
                    "libraries": [
                        {"id": "movies", "name": "Movies", "remote_paths": ["/em-media/Movies"], "enabled": True}
                    ],
                    "path_mappings": [{"plex_prefix": "/em-media", "local_prefix": str(media_dir)}],
                    "output": {"adapter": "emby_sidecar", "width": 320, "frame_interval": 5},
                }
            ],
        )

        resp = client.get(f"/api/bif/info?path={bif_path}", headers=_api_headers())
        assert resp.status_code == 200, resp.get_data(as_text=True)


# ---------------------------------------------------------------------------
# BIF frame endpoint tests
# ---------------------------------------------------------------------------


class TestBifFrameEndpoint:
    def test_requires_auth(self, client, sample_bif):
        resp = client.get(f"/api/bif/frame?path={sample_bif}&index=0")
        assert resp.status_code == 401

    def test_returns_jpeg(self, client, sample_bif):
        resp = client.get(f"/api/bif/frame?path={sample_bif}&index=0", headers=_api_headers())
        assert resp.status_code == 200
        assert resp.content_type == "image/jpeg"
        assert resp.data == _FRAME_DATA[0]

    def test_second_frame(self, client, sample_bif):
        resp = client.get(f"/api/bif/frame?path={sample_bif}&index=1", headers=_api_headers())
        assert resp.status_code == 200
        assert resp.data == _FRAME_DATA[1]

    def test_out_of_range(self, client, sample_bif):
        resp = client.get(f"/api/bif/frame?path={sample_bif}&index=999", headers=_api_headers())
        assert resp.status_code == 400

    def test_invalid_index(self, client, sample_bif):
        resp = client.get(f"/api/bif/frame?path={sample_bif}&index=abc", headers=_api_headers())
        assert resp.status_code == 400


# ---------------------------------------------------------------------------
# Trickplay frame and allowed-folder tests
# ---------------------------------------------------------------------------


class TestMultiServerTrickplayFrame:
    """``/api/bif/trickplay/frame`` — tile-sheet slicing."""

    def test_unknown_server_returns_404(self, client):
        resp = client.get(
            "/api/bif/trickplay/frame?server_id=missing&sheets_dir=/tmp/x&index=0",
            headers=_api_headers(),
        )
        assert resp.status_code == 404

    def test_returns_jpeg_slice_from_real_sheet(self, client, tmp_path):
        """End-to-end slice: build a known tile sheet, slice, verify pixel values."""
        from PIL import Image

        # Build a 2x2 grid of 4 distinct-coloured 50x50 tiles → 100x100 sheet.
        sheets_dir = tmp_path / "trickplay" / "Movie-320"
        sheets_dir.mkdir(parents=True)
        sheet = Image.new("RGB", (100, 100), (0, 0, 0))
        colours = [(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0)]
        for idx, c in enumerate(colours):
            row = idx // 2
            col = idx % 2
            tile = Image.new("RGB", (50, 50), c)
            sheet.paste(tile, (col * 50, row * 50))
        sheet.save(sheets_dir / "0.jpg", "JPEG", quality=95)

        server_id = _configure_jellyfin_server(tmp_path)

        resp = client.get(
            f"/api/bif/trickplay/frame?server_id={server_id}&sheets_dir={sheets_dir}&index=2&tile_width=2&tile_height=2",
            headers=_api_headers(),
        )
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert resp.mimetype == "image/jpeg"
        assert resp.data[:3] == b"\xff\xd8\xff"  # JPEG SOI

        # Decode + check the dominant colour matches tile #2 (blue).
        from io import BytesIO

        decoded = Image.open(BytesIO(resp.data)).convert("RGB")
        # Sample the centre pixel — JPEG quantisation may shift colours
        # slightly; assert blue dominates (B > R + G).
        r, g, b = decoded.getpixel((25, 25))
        assert b > r and b > g, f"Expected blue tile, got RGB=({r},{g},{b})"

    @pytest.mark.parametrize("spelling", _OUTSIDE)
    def test_sheets_outside_the_server_folders_are_refused(self, client, tmp_path, spelling):
        from PIL import Image

        folder = _outside_paths(tmp_path, tmp_path / "media", "320 - 10x10")[spelling]
        os.makedirs(os.path.normpath(folder))
        Image.new("RGB", (100, 100)).save(os.path.join(os.path.normpath(folder), "0.jpg"), "JPEG")
        server_id = _configure_jellyfin_server(tmp_path / "media")

        resp = client.get(
            "/api/bif/trickplay/frame",
            query_string={"server_id": server_id, "sheets_dir": folder, "index": 0},
            headers=_api_headers(),
        )

        assert resp.status_code == 403


class TestJellyfinOffMediaViewer:
    """The BIF viewer must read off-media trickplay from the Jellyfin config
    dir (GUID-keyed) and allow that root, not just media-adjacent paths."""

    def _cfg(self, output):
        from media_preview_generator.servers.base import ServerConfig, ServerType

        return ServerConfig(id="j", type=ServerType.JELLYFIN, name="J", enabled=True, url="x", auth={}, output=output)

    def test_allowed_roots_includes_config_folder_off_media(self):
        from media_preview_generator.web.routes.api_bif import _allowed_roots_for_server

        cfg = self._cfg({"save_with_media": False, "jellyfin_config_folder": "/jellyfin-config"})
        assert "/jellyfin-config" in _allowed_roots_for_server(cfg)

    def test_allowed_roots_excludes_config_folder_media_adjacent(self):
        from media_preview_generator.web.routes.api_bif import _allowed_roots_for_server

        cfg = self._cfg({"jellyfin_config_folder": "/jellyfin-config"})  # save_with_media default True
        assert "/jellyfin-config" not in _allowed_roots_for_server(cfg)
