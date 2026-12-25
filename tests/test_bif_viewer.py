"""Tests for BIF reader module and BIF viewer API endpoints."""

import array
import os
import struct
from pathlib import Path
from unittest.mock import MagicMock, PropertyMock, patch

import pytest

from media_preview_generator.bif_reader import (
    read_bif_frame,
    read_bif_metadata,
    unpack_bif_to_jpegs,
)
from tests.sign_in import sign_in

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_FRAME_DATA = [b"\xff\xd8\xff" + bytes([i] * 50) for i in range(5)]


def _write_test_bif(path: str, frames: list[bytes] = _FRAME_DATA, interval_ms: int = 2000) -> str:
    """Write a minimal valid BIF file and return its path."""
    magic = [0x89, 0x42, 0x49, 0x46, 0x0D, 0x0A, 0x1A, 0x0A]
    version = 0
    count = len(frames)

    with open(path, "wb") as f:
        array.array("B", magic).tofile(f)
        f.write(struct.pack("<I", version))
        f.write(struct.pack("<I", count))
        f.write(struct.pack("<I", interval_ms))
        array.array("B", [0x00] * 44).tofile(f)

        table_size = 8 + (8 * count)
        image_offset = 64 + table_size

        for i, frame in enumerate(frames):
            f.write(struct.pack("<I", i))
            f.write(struct.pack("<I", image_offset))
            image_offset += len(frame)

        f.write(struct.pack("<I", 0xFFFFFFFF))
        f.write(struct.pack("<I", image_offset))

        for frame in frames:
            f.write(frame)

    return path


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


def _configure_plex_server(
    plex_config_dir: str, *, libraries: list[dict] | None = None, path_mappings: list[dict] | None = None
) -> str:
    from media_preview_generator.web.settings_manager import get_settings_manager

    get_settings_manager().set("plex_config_folder", plex_config_dir)
    return _configure_server(
        "plex-1",
        "plex",
        url="http://plex.test:32400",
        auth={"token": "tok"},
        verify_ssl=False,
        libraries=libraries or [],
        path_mappings=path_mappings or [],
    )


def _configure_jellyfin_server(local_prefix: Path, *, output: dict | None = None) -> str:
    return _configure_server(
        "jf-1",
        "jellyfin",
        url="http://x:8096",
        path_mappings=[{"remote_prefix": "/jf", "local_prefix": str(local_prefix)}],
        output={"adapter": "jellyfin_trickplay", "width": 320, "frame_interval": 5, **(output or {})},
    )


def _tree_get(*media_parts: str):
    """A ``requests.get`` that answers every item's ``/tree`` with these ``<MediaPart>`` elements."""

    def fake_get(url, **_kwargs):
        assert url.endswith("/tree"), url
        content = f'<?xml version="1.0"?><MediaContainer>{"".join(media_parts)}</MediaContainer>'.encode()
        return MagicMock(content=content)

    return fake_get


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

    def test_invalid_path_rejected(self, client):
        resp = client.get("/api/bif/info?path=/etc/passwd", headers=_api_headers())
        assert resp.status_code == 400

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

        # Drive the loop from the constant so adding/removing an extension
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
# BIF search endpoint tests
# ---------------------------------------------------------------------------


class TestParseSeasonEpisode:
    """Test _parse_season_episode() pattern extraction."""

    def test_full_season_episode(self):
        from media_preview_generator.web.routes.api_bif import _parse_season_episode

        base, season, ep = _parse_season_episode("Rooster Fighter S01E02")
        assert base == "Rooster Fighter"
        assert season == 1
        assert ep == 2

    def test_season_only(self):
        from media_preview_generator.web.routes.api_bif import _parse_season_episode

        base, season, ep = _parse_season_episode("Breaking Bad S03")
        assert base == "Breaking Bad"
        assert season == 3
        assert ep is None

    def test_no_pattern(self):
        from media_preview_generator.web.routes.api_bif import _parse_season_episode

        base, season, ep = _parse_season_episode("Inception")
        assert base == "Inception"
        assert season is None
        assert ep is None

    def test_case_insensitive(self):
        from media_preview_generator.web.routes.api_bif import _parse_season_episode

        base, season, ep = _parse_season_episode("The Wire s02e10")
        assert base == "The Wire"
        assert season == 2
        assert ep == 10

    def test_single_digit(self):
        from media_preview_generator.web.routes.api_bif import _parse_season_episode

        base, season, ep = _parse_season_episode("Show S1E3")
        assert base == "Show"
        assert season == 1
        assert ep == 3

    @pytest.mark.parametrize(("query", "season", "episode"), [("Show S2024E13", 2024, 13), ("Show S2024", 2024, None)])
    def test_year_numbered_season(self, query, season, episode):
        from media_preview_generator.web.routes.api_bif import _parse_season_episode

        assert _parse_season_episode(query) == ("Show", season, episode)

    def test_pattern_only_returns_original_query(self):
        from media_preview_generator.web.routes.api_bif import _parse_season_episode

        base, season, ep = _parse_season_episode("S01E05")
        assert base == "S01E05"
        assert season == 1
        assert ep == 5


class TestBuildDisplayTitle:
    """Test _build_display_title() formatting."""

    def test_episode(self):
        from media_preview_generator.web.routes.api_bif import _build_display_title

        item = {
            "type": "episode",
            "title": "The Caged Bird",
            "grandparentTitle": "Rooster Fighter",
            "parentIndex": 1,
            "index": 2,
        }
        assert _build_display_title(item) == "Rooster Fighter S01E02 - The Caged Bird"

    def test_movie_with_year(self):
        from media_preview_generator.web.routes.api_bif import _build_display_title

        item = {"type": "movie", "title": "Inception", "year": 2010}
        assert _build_display_title(item) == "Inception (2010)"

    def test_movie_without_year(self):
        from media_preview_generator.web.routes.api_bif import _build_display_title

        item = {"type": "movie", "title": "Memento", "year": ""}
        assert _build_display_title(item) == "Memento"


class TestBifSearchEndpoint:
    def test_requires_auth(self, client):
        resp = client.get("/api/bif/search?q=test")
        assert resp.status_code == 401

    def test_short_query_rejected(self, client):
        resp = client.get("/api/bif/search?q=a", headers=_api_headers())
        assert resp.status_code == 400
        assert "2 characters" in resp.get_json()["error"]

    def test_no_plex_configured(self, client):
        """Search fails gracefully when Plex is not configured."""
        resp = client.get("/api/bif/search?q=test+movie", headers=_api_headers())
        assert resp.status_code == 400
        assert "Plex isn't set up yet" in resp.get_json().get("error", "")
        assert resp.get_json()["results"] == []


class TestMultiServerBifSearch:
    """``/api/bif/servers/<server_id>/search`` — server-aware enumeration."""

    def test_unknown_server_returns_404(self, client):
        resp = client.get("/api/bif/servers/does-not-exist/search?q=test", headers=_api_headers())
        assert resp.status_code == 404

    def test_short_query_rejected(self, client):
        resp = client.get("/api/bif/servers/anything/search?q=a", headers=_api_headers())
        assert resp.status_code == 400

    def test_plex_search_resolves_bundle_path_eagerly(self, client, app, tmp_path):
        """A Plex result carries the BIF's path from /tree, which /api/bif/info accepts (a media path it refuses)."""
        from media_preview_generator.servers.base import MediaItem
        from media_preview_generator.servers.plex import PlexServer

        bundle_hash = "abcdef1234567890abcdef1234567890abcdef12"
        # Pre-create the BIF so preview_exists==True.
        bif_dir = (
            tmp_path
            / "plex"
            / "Media"
            / "localhost"
            / "a"
            / "bcdef1234567890abcdef1234567890abcdef12.bundle"
            / "Contents"
            / "Indexes"
        )
        bif_dir.mkdir(parents=True)
        bif_path = _write_test_bif(str(bif_dir / "index-sd.bif"))

        _configure_plex_server(str(tmp_path / "plex"))

        item = MediaItem(
            id="42",
            library_id="1",
            title="Breaking Bad S01E01",
            remote_path="/data/TV/BB/S01E01.mkv",
        )

        with (
            patch.object(PlexServer, "search_items", return_value=[item]),
            patch(
                "requests.get",
                side_effect=_tree_get(f'<MediaPart hash="{bundle_hash}" file="/data/TV/BB/S01E01.mkv"/>'),
            ),
        ):
            resp = client.get("/api/bif/servers/plex-1/search?q=Breaking", headers=_api_headers())

        assert resp.status_code == 200, resp.get_data(as_text=True)
        body = resp.get_json()
        results = body["results"]
        assert len(results) == 1
        assert results[0]["preview_kind"] == "bif"
        assert results[0]["preview_path"].endswith("index-sd.bif"), (
            f"preview_path must be the resolved BIF, not the .mkv. Got {results[0]['preview_path']!r}"
        )
        assert results[0]["preview_path"] == bif_path
        assert results[0]["preview_exists"] is True

    def test_plex_search_shows_no_preview_for_a_part_whose_hash_is_not_a_bundle_hash(self, client, app, tmp_path):
        from media_preview_generator.servers.base import MediaItem
        from media_preview_generator.servers.plex import PlexServer

        _configure_plex_server(str(tmp_path / "plex"))
        item = MediaItem(id="42", library_id="1", title="Show S01E01", remote_path="/data/TV/x.mkv")

        with (
            patch.object(PlexServer, "search_items", return_value=[item]),
            patch("requests.get", side_effect=_tree_get('<MediaPart hash="ab/../../../x" file="/data/TV/x.mkv"/>')),
        ):
            resp = client.get("/api/bif/servers/plex-1/search?q=Show", headers=_api_headers())

        [row] = resp.get_json()["results"]
        assert row["preview_path"] == ""
        assert row["preview_exists"] is False

    def test_plex_search_one_bad_tree_response_does_not_poison_other_results(self, client, app, tmp_path):
        """A malformed /tree answer leaves that row without a preview and the other rows intact."""
        from media_preview_generator.servers.base import MediaItem
        from media_preview_generator.servers.plex import PlexServer

        bundle_hash = "abcdef1234567890abcdef1234567890abcdef12"
        bif_dir = (
            tmp_path
            / "plex"
            / "Media"
            / "localhost"
            / "a"
            / "bcdef1234567890abcdef1234567890abcdef12.bundle"
            / "Contents"
            / "Indexes"
        )
        bif_dir.mkdir(parents=True)
        good_bif = _write_test_bif(str(bif_dir / "index-sd.bif"))

        _configure_plex_server(str(tmp_path / "plex"))
        items = [
            MediaItem(id="42", library_id="1", title="Healthy", remote_path="/data/x.mkv"),
            MediaItem(id="43", library_id="1", title="Broken XML", remote_path="/data/y.mkv"),
        ]

        good_xml = (
            f'<?xml version="1.0"?><MediaContainer>'
            f'<MediaPart hash="{bundle_hash}" file="/data/x.mkv"/>'
            f"</MediaContainer>"
        ).encode()

        def fake_get(url, **_kwargs):
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            if "/library/metadata/42/tree" in url:
                resp.content = good_xml
            elif "/library/metadata/43/tree" in url:
                resp.content = b"<MediaContainer><MediaPart hash=trunc"
            else:
                raise AssertionError(f"unexpected url: {url}")
            return resp

        with (
            patch.object(PlexServer, "search_items", return_value=items),
            patch("requests.get", side_effect=fake_get),
        ):
            resp = client.get("/api/bif/servers/plex-1/search?q=anything", headers=_api_headers())

        assert resp.status_code == 200, resp.get_data(as_text=True)
        results = resp.get_json()["results"]
        assert len(results) == 2, "Both rows must be returned even when one /tree response is malformed"
        # Healthy row resolved normally.
        healthy = next(r for r in results if r["title"] == "Healthy")
        assert healthy["preview_path"] == good_bif
        assert healthy["preview_exists"] is True
        # Broken row degraded gracefully to "no preview yet" semantics.
        broken = next(r for r in results if r["title"] == "Broken XML")
        assert broken["preview_path"] == ""
        assert broken["preview_exists"] is False

    def test_disabled_library_with_remote_paths_filters_by_path_prefix(self, client, app, tmp_path):
        """Matched by path: Emby and Jellyfin episodes carry no library id."""
        from media_preview_generator.servers.base import MediaItem
        from media_preview_generator.servers.plex import PlexServer

        _configure_plex_server(
            str(tmp_path / "plex"),
            libraries=[
                {"id": "lib-tv", "name": "TV", "remote_paths": ["/data/TV"], "enabled": True},
                {"id": "lib-blocked", "name": "Blocked", "remote_paths": ["/data/Blocked"], "enabled": False},
            ],
        )

        items = [
            MediaItem(id="1", library_id="", title="Allowed", remote_path="/data/TV/x.mkv"),
            MediaItem(id="2", library_id="", title="Blocked", remote_path="/data/Blocked/y.mkv"),
        ]

        with (
            patch.object(PlexServer, "search_items", return_value=items),
            patch("requests.get", side_effect=_tree_get()),
        ):
            resp = client.get("/api/bif/servers/plex-1/search?q=any", headers=_api_headers())

        assert resp.status_code == 200
        titles = [r["title"] for r in resp.get_json()["results"]]
        assert titles == ["Allowed"], f"Expected only Allowed (Blocked filtered by path-prefix), got {titles}"

    def test_disabled_library_with_empty_remote_paths_falls_back_to_library_id(self, client, app, tmp_path):
        """With no ``remote_paths`` to match, a disabled library is filtered by its id."""
        from media_preview_generator.servers.base import MediaItem
        from media_preview_generator.servers.plex import PlexServer

        _configure_plex_server(
            str(tmp_path / "plex"),
            libraries=[
                {"id": "lib-blocked-no-paths", "name": "Blocked No Paths", "remote_paths": [], "enabled": False}
            ],
        )

        items = [
            MediaItem(id="1", library_id="lib-other", title="Allowed", remote_path="/x.mkv"),
            MediaItem(id="2", library_id="lib-blocked-no-paths", title="Blocked", remote_path="/y.mkv"),
        ]

        with (
            patch.object(PlexServer, "search_items", return_value=items),
            patch("requests.get", side_effect=_tree_get()),
        ):
            resp = client.get("/api/bif/servers/plex-1/search?q=any", headers=_api_headers())

        assert resp.status_code == 200
        titles = [r["title"] for r in resp.get_json()["results"]]
        assert "Blocked" not in titles, (
            f"Item from disabled library without remote_paths leaked through. Titles: {titles}"
        )
        assert "Allowed" in titles

    def test_plex_search_unanalyzed_item_marks_no_preview(self, client, app, tmp_path):
        """Without a MediaPart hash there is no preview path, and a note says Plex hasn't analyzed the item."""
        from media_preview_generator.servers.base import MediaItem
        from media_preview_generator.servers.plex import PlexServer

        _configure_plex_server(str(tmp_path / "plex"))
        item = MediaItem(id="999", library_id="1", title="Unanalyzed", remote_path="/data/x.mkv")

        with (
            patch.object(PlexServer, "search_items", return_value=[item]),
            patch("requests.get", side_effect=_tree_get()),
        ):
            resp = client.get("/api/bif/servers/plex-1/search?q=Unanalyzed", headers=_api_headers())

        assert resp.status_code == 200
        results = resp.get_json()["results"]
        assert len(results) == 1
        assert results[0]["preview_path"] == ""
        assert results[0]["preview_exists"] is False
        assert "note" in results[0] and "analyzed" in results[0]["note"].lower()

    def test_plex_multi_version_yields_one_row_per_mediapart(self, client, app, tmp_path):
        """Each version of an item is its own row, with its own preview path and media file."""
        from media_preview_generator.servers.base import MediaItem
        from media_preview_generator.servers.plex import PlexServer

        hash_4k = "aaaaaaaaa1234567aaaaaaaaaaaaaaaaaaaaaaaa"
        hash_1080 = "bbbbbbbbb1234567bbbbbbbbbbbbbbbbbbbbbbbb"
        bif_4k_dir = (
            tmp_path
            / "plex"
            / "Media"
            / "localhost"
            / "a"
            / "aaaaaaaa1234567aaaaaaaaaaaaaaaaaaaaaaaa.bundle"
            / "Contents"
            / "Indexes"
        )
        bif_1080_dir = (
            tmp_path
            / "plex"
            / "Media"
            / "localhost"
            / "b"
            / "bbbbbbbb1234567bbbbbbbbbbbbbbbbbbbbbbbb.bundle"
            / "Contents"
            / "Indexes"
        )
        bif_4k_dir.mkdir(parents=True)
        bif_1080_dir.mkdir(parents=True)
        bif_4k = _write_test_bif(str(bif_4k_dir / "index-sd.bif"))
        bif_1080 = _write_test_bif(str(bif_1080_dir / "index-sd.bif"))

        _configure_plex_server(str(tmp_path / "plex"))

        item = MediaItem(
            id="42",
            library_id="1",
            title="Avengers Infinity War",
            remote_path="/data/movies4k/Avengers (2018)/Avengers.2160p.mkv",
        )

        with (
            patch.object(PlexServer, "search_items", return_value=[item]),
            patch(
                "requests.get",
                side_effect=_tree_get(
                    f'<MediaPart hash="{hash_4k}" file="/data/movies4k/Avengers (2018)/Avengers.2160p.mkv"/>',
                    f'<MediaPart hash="{hash_1080}" file="/data/movies1080p/Avengers (2018)/Avengers.1080p.mkv"/>',
                ),
            ),
        ):
            resp = client.get("/api/bif/servers/plex-1/search?q=Avengers", headers=_api_headers())

        assert resp.status_code == 200, resp.get_data(as_text=True)
        results = resp.get_json()["results"]
        assert len(results) == 2, f"Expected one row per MediaPart, got: {results}"

        # Both rows share the same title and item_id — they're versions of
        # the same Plex item.
        assert {r["title"] for r in results} == {"Avengers Infinity War"}
        assert {r["item_id"] for r in results} == {"42"}

        # But preview_path and media_file are per-part.
        previews = {r["preview_path"] for r in results}
        media_files = {r["media_file"] for r in results}
        assert previews == {bif_4k, bif_1080}, f"Each version must have its own BIF path. Got: {previews}"
        assert media_files == {
            "/data/movies4k/Avengers (2018)/Avengers.2160p.mkv",
            "/data/movies1080p/Avengers (2018)/Avengers.1080p.mkv",
        }, f"Each version's media_file must reflect its own MediaPart.file. Got: {media_files}"
        for row in results:
            assert row["preview_kind"] == "bif"
            assert row["preview_exists"] is True

    def test_plex_multi_version_applies_per_part_path_mapping(self, client, app, tmp_path):
        """Each version's media file is mapped by the mapping that covers that part."""
        from media_preview_generator.servers.base import MediaItem
        from media_preview_generator.servers.plex import PlexServer

        hash_a = "aaaaaaaaa1234567aaaaaaaaaaaaaaaaaaaaaaaa"
        hash_b = "bbbbbbbbb1234567bbbbbbbbbbbbbbbbbbbbbbbb"
        bif_a_dir = (
            tmp_path
            / "plex"
            / "Media"
            / "localhost"
            / "a"
            / "aaaaaaaa1234567aaaaaaaaaaaaaaaaaaaaaaaa.bundle"
            / "Contents"
            / "Indexes"
        )
        bif_b_dir = (
            tmp_path
            / "plex"
            / "Media"
            / "localhost"
            / "b"
            / "bbbbbbbb1234567bbbbbbbbbbbbbbbbbbbbbbbb.bundle"
            / "Contents"
            / "Indexes"
        )
        bif_a_dir.mkdir(parents=True)
        bif_b_dir.mkdir(parents=True)
        _write_test_bif(str(bif_a_dir / "index-sd.bif"))
        _write_test_bif(str(bif_b_dir / "index-sd.bif"))

        _configure_plex_server(
            str(tmp_path / "plex"),
            path_mappings=[
                {"remote_prefix": "/remote/4k", "local_prefix": "/local/4k"},
                {"remote_prefix": "/remote/1080p", "local_prefix": "/local/1080p"},
            ],
        )

        item = MediaItem(
            id="42",
            library_id="1",
            title="Dune",
            remote_path="/remote/4k/Dune/Dune.2160p.mkv",
        )

        with (
            patch.object(PlexServer, "search_items", return_value=[item]),
            patch(
                "requests.get",
                side_effect=_tree_get(
                    f'<MediaPart hash="{hash_a}" file="/remote/4k/Dune/Dune.2160p.mkv"/>',
                    f'<MediaPart hash="{hash_b}" file="/remote/1080p/Dune/Dune.1080p.mkv"/>',
                ),
            ),
        ):
            resp = client.get("/api/bif/servers/plex-1/search?q=Dune", headers=_api_headers())

        assert resp.status_code == 200, resp.get_data(as_text=True)
        results = resp.get_json()["results"]
        assert len(results) == 2

        media_files = {r["media_file"] for r in results}
        assert media_files == {
            "/local/4k/Dune/Dune.2160p.mkv",
            "/local/1080p/Dune/Dune.1080p.mkv",
        }, f"Per-part mapping not applied. Got: {media_files}"

    def test_plex_multi_version_part_without_file_attr_yields_empty_media_file(self, client, app, tmp_path):
        """A part with no ``file`` attribute gets an empty media file, never another version's."""
        from media_preview_generator.servers.base import MediaItem
        from media_preview_generator.servers.plex import PlexServer

        hash_a = "aaaaaaaaa1234567aaaaaaaaaaaaaaaaaaaaaaaa"
        hash_b = "bbbbbbbbb1234567bbbbbbbbbbbbbbbbbbbbbbbb"
        bif_a_dir = (
            tmp_path
            / "plex"
            / "Media"
            / "localhost"
            / "a"
            / "aaaaaaaa1234567aaaaaaaaaaaaaaaaaaaaaaaa.bundle"
            / "Contents"
            / "Indexes"
        )
        bif_b_dir = (
            tmp_path
            / "plex"
            / "Media"
            / "localhost"
            / "b"
            / "bbbbbbbb1234567bbbbbbbbbbbbbbbbbbbbbbbb.bundle"
            / "Contents"
            / "Indexes"
        )
        bif_a_dir.mkdir(parents=True)
        bif_b_dir.mkdir(parents=True)
        bif_a = _write_test_bif(str(bif_a_dir / "index-sd.bif"))
        bif_b = _write_test_bif(str(bif_b_dir / "index-sd.bif"))

        _configure_plex_server(str(tmp_path / "plex"))

        item = MediaItem(
            id="42",
            library_id="1",
            title="Mixed",
            remote_path="/data/movies/Mixed.mkv",
        )

        # Second MediaPart has hash but no file= attribute.
        with (
            patch.object(PlexServer, "search_items", return_value=[item]),
            patch(
                "requests.get",
                side_effect=_tree_get(
                    f'<MediaPart hash="{hash_a}" file="/data/movies/Mixed.2160p.mkv"/>', f'<MediaPart hash="{hash_b}"/>'
                ),
            ),
        ):
            resp = client.get("/api/bif/servers/plex-1/search?q=Mixed", headers=_api_headers())

        assert resp.status_code == 200, resp.get_data(as_text=True)
        results = resp.get_json()["results"]
        assert len(results) == 2

        # Pair rows by their preview_path so we can assert per-part contracts.
        by_bif = {r["preview_path"]: r for r in results}
        assert set(by_bif) == {bif_a, bif_b}
        assert by_bif[bif_a]["media_file"] == "/data/movies/Mixed.2160p.mkv"
        assert by_bif[bif_b]["media_file"] == "", (
            "MediaPart without file= must yield empty media_file, "
            f"not the item-level path. Got: {by_bif[bif_b]['media_file']!r}"
        )


class TestBifSearchShowHubUsesRatingKey:
    """A show's ``key`` ends in ``/children``, so its episodes are listed from its ``ratingKey``."""

    def test_show_hub_constructs_show_key_from_rating_key(self, client, app):
        """The /allLeaves URL is built from ``ratingKey``."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        with app.app_context():
            sm = get_settings_manager()
            sm.set("plex_url", "http://plex.test:32400")
            sm.set("plex_token", "test-plex-token")
            sm.set("plex_verify_ssl", False)

        hub_payload = {
            "MediaContainer": {
                "Hub": [
                    {
                        "type": "show",
                        "Metadata": [
                            {
                                "ratingKey": "9999",
                                "key": "/library/metadata/9999/children",
                                "title": "Breaking Bad",
                                "type": "show",
                            }
                        ],
                    }
                ]
            }
        }

        # /allLeaves response — one episode with all the metadata the
        # _item_to_result/_resolve_bif_for_item path needs.
        leaves_payload = {
            "MediaContainer": {
                "Metadata": [
                    {
                        "ratingKey": "10001",
                        "key": "/library/metadata/10001",
                        "type": "episode",
                        "title": "Pilot",
                        "grandparentTitle": "Breaking Bad",
                        "parentIndex": 1,
                        "index": 1,
                        "Media": [{"Part": [{"file": "/tv/BB/S01E01.mkv"}]}],
                    }
                ]
            }
        }

        # Tree response — empty MediaPart list so _resolve_bif_for_item
        # returns ('', False, {}) without touching the filesystem.
        tree_xml = b"<?xml version='1.0'?><MediaContainer></MediaContainer>"
        captured_urls: list[str] = []

        def fake_get(url, **kwargs):
            captured_urls.append(url)
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            if "/hubs/search" in url:
                resp.json.return_value = hub_payload
            elif "/allLeaves" in url:
                resp.json.return_value = leaves_payload
            elif "/tree" in url:
                resp.content = tree_xml
            else:  # pragma: no cover - guard
                raise AssertionError(f"Unexpected URL: {url}")
            return resp

        with patch("requests.get", side_effect=fake_get):
            resp = client.get("/api/bif/search?q=Breaking", headers=_api_headers())

        assert resp.status_code == 200, resp.get_data(as_text=True)
        results = resp.get_json()["results"]
        assert len(results) == 1, "Expected the one mocked episode in results"
        assert results[0]["title"] == "Breaking Bad S01E01 - Pilot"

        all_leaves_calls = [u for u in captured_urls if "/allLeaves" in u]
        assert all_leaves_calls == ["http://plex.test:32400/library/metadata/9999/allLeaves"], (
            f"show_key must be derived from ratingKey, producing a clean "
            f"/library/metadata/<id>/allLeaves URL. Got: {all_leaves_calls!r}"
        )

    def test_show_hub_skips_items_with_no_rating_key(self, client, app):
        """A show without a ``ratingKey`` is skipped; its ``key`` is no substitute."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        with app.app_context():
            sm = get_settings_manager()
            sm.set("plex_url", "http://plex.test:32400")
            sm.set("plex_token", "test-plex-token")
            sm.set("plex_verify_ssl", False)

        hub_payload = {
            "MediaContainer": {
                "Hub": [
                    {
                        "type": "show",
                        "Metadata": [
                            # Has key but NO ratingKey — must be skipped.
                            {
                                "key": "/library/metadata/9999/children",
                                "title": "No Rating Key Show",
                                "type": "show",
                            }
                        ],
                    }
                ]
            }
        }

        captured_urls: list[str] = []

        def fake_get(url, **kwargs):
            captured_urls.append(url)
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            if "/hubs/search" in url:
                resp.json.return_value = hub_payload
            else:  # pragma: no cover - guard against fallback
                raise AssertionError(f"No /allLeaves call should fire when ratingKey missing; got {url}")
            return resp

        with patch("requests.get", side_effect=fake_get):
            resp = client.get("/api/bif/search?q=NoKey", headers=_api_headers())

        assert resp.status_code == 200
        assert resp.get_json()["results"] == []
        assert all("/allLeaves" not in u for u in captured_urls), (
            "Items with no ratingKey must be skipped; no /allLeaves call expected"
        )


class TestMultiServerTrickplayInfo:
    """``/api/bif/trickplay/info`` — Jellyfin manifest parser."""

    def test_unknown_server_returns_404(self, client):
        resp = client.get(
            "/api/bif/trickplay/info?server_id=missing&path=/foo.json",
            headers=_api_headers(),
        )
        assert resp.status_code == 404

    @staticmethod
    def _sheets(folder: str) -> None:
        from PIL import Image

        os.makedirs(os.path.normpath(folder))
        Image.new("RGB", (100, 100)).save(os.path.join(os.path.normpath(folder), "0.jpg"), "JPEG")

    def test_sheets_inside_a_server_folder_are_described(self, client, tmp_path):
        folder = str(tmp_path / "media" / "Movie.trickplay" / "320 - 10x10")
        self._sheets(folder)
        server_id = _configure_jellyfin_server(tmp_path / "media")

        resp = client.get(
            "/api/bif/trickplay/info", query_string={"server_id": server_id, "path": folder}, headers=_api_headers()
        )

        assert resp.status_code == 200, resp.get_data(as_text=True)

    @pytest.mark.parametrize("spelling", _OUTSIDE)
    def test_sheets_outside_the_server_folders_are_refused(self, client, tmp_path, spelling):
        folder = _outside_paths(tmp_path, tmp_path / "media", "320 - 10x10")[spelling]
        self._sheets(folder)
        server_id = _configure_jellyfin_server(tmp_path / "media")

        resp = client.get(
            "/api/bif/trickplay/info", query_string={"server_id": server_id, "path": folder}, headers=_api_headers()
        )

        assert resp.status_code == 400
        assert resp.get_json()["error"] == "Invalid path"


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

    def test_resolve_previews_off_media_uses_config_dir_guid_path(self, tmp_path):
        from media_preview_generator.servers.base import MediaItem
        from media_preview_generator.web.routes.api_bif import _resolve_previews_for_item

        cfg_dir = tmp_path / "jellyfin-config"
        guid = "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
        sheet_dir = cfg_dir / "data" / "trickplay" / "a1" / guid / "320 - 10x10"
        sheet_dir.mkdir(parents=True)
        (sheet_dir / "0.jpg").write_bytes(b"\xff\xd8\xff")

        cfg = self._cfg({"save_with_media": False, "jellyfin_config_folder": str(cfg_dir), "width": 320})
        item = MediaItem(id=guid, library_id="lib", title="Foo (2024)", remote_path="/media/Foo (2024).mkv")

        rows = _resolve_previews_for_item(item, cfg)
        assert len(rows) == 1
        assert rows[0]["preview_kind"] == "trickplay"
        assert rows[0]["preview_path"] == str(sheet_dir)
        assert rows[0]["preview_exists"] is True

    def test_resolve_previews_off_media_uses_the_trickplay_folder_the_server_reports(self, tmp_path):
        from media_preview_generator.servers.base import MediaItem
        from media_preview_generator.web.routes.api_bif import _resolve_previews_for_item

        guid = "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
        cfg = self._cfg({"save_with_media": False, "jellyfin_config_folder": str(tmp_path), "width": 320})
        item = MediaItem(id=guid, library_id="lib", title="Foo (2024)", remote_path="/media/Foo (2024).mkv")

        rows = _resolve_previews_for_item(item, cfg, MagicMock(offmedia_trickplay_root="moved/trickplay"))

        assert rows[0]["preview_path"] == str(tmp_path / "moved" / "trickplay" / "a1" / guid / "320 - 10x10")

    def test_search_looks_in_the_trickplay_folder_jellyfin_reports(self, client, tmp_path):
        from media_preview_generator.servers.base import MediaItem
        from media_preview_generator.servers.jellyfin import JellyfinServer

        cfg_dir = tmp_path / "jellyfin-config"
        guid = "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
        sheet_dir = cfg_dir / "cache" / "trickplay" / "a1" / guid / "320 - 10x10"
        sheet_dir.mkdir(parents=True)
        (sheet_dir / "0.jpg").write_bytes(b"\xff\xd8\xff")
        server_id = _configure_jellyfin_server(
            tmp_path / "media", output={"save_with_media": False, "jellyfin_config_folder": str(cfg_dir)}
        )
        item = MediaItem(id=guid, library_id="lib", title="Foo (2024)", remote_path="/media/Foo (2024).mkv")

        with (
            patch.object(JellyfinServer, "search_items", return_value=[item]),
            patch.object(
                JellyfinServer, "offmedia_trickplay_root", new_callable=PropertyMock, return_value="cache/trickplay"
            ),
        ):
            resp = client.get(f"/api/bif/servers/{server_id}/search?q=Foo", headers=_api_headers())

        [row] = resp.get_json()["results"]
        assert row["preview_path"] == str(sheet_dir)
        assert row["preview_exists"] is True

    def test_a_year_numbered_episode_is_labelled_an_episode(self):
        from media_preview_generator.servers.base import MediaItem
        from media_preview_generator.web.routes.api_bif import _resolve_previews_for_item

        item = MediaItem(id="x", library_id="lib", title="Show S2024E13", remote_path="/media/Show.mkv")
        rows = _resolve_previews_for_item(item, self._cfg({"width": 320}))
        assert rows[0]["type"] == "episode"

    def test_resolve_previews_media_adjacent_unchanged(self, tmp_path):
        from media_preview_generator.servers.base import MediaItem
        from media_preview_generator.web.routes.api_bif import _resolve_previews_for_item

        cfg = self._cfg({"width": 320})  # media-adjacent default
        item = MediaItem(id="x", library_id="lib", title="Foo", remote_path="/media/Foo.mkv")
        rows = _resolve_previews_for_item(item, cfg)
        assert rows[0]["preview_kind"] == "trickplay"
        assert rows[0]["preview_path"] == "/media/Foo.trickplay/320 - 10x10"
