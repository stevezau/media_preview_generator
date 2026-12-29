"""Where each server keeps a file's preview (Plex bundle, Emby sidecar, Jellyfin trickplay) and what it holds."""

from __future__ import annotations

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest
from loguru import logger
from PIL import Image

from media_preview_generator.inspector import lookups
from media_preview_generator.inspector.previews import (
    NO_CONFIG_FOLDER_NOTE,
    NO_JELLYFIN_FOLDER_NOTE,
    NOT_ANALYSED_NOTE,
    chosen_preview,
    file_previews,
    server_preview,
    trickplay_sheet_info,
)
from media_preview_generator.servers import JellyfinServer, PlexServer
from media_preview_generator.servers.base import ItemLookupError, Library, ServerConfig, ServerType
from media_preview_generator.servers.ownership import OwnershipMatch
from tests.conftest import write_bif
from tests.helpers.inspector_lookup_fakes import fake_lookups

MTIME = 1_780_000_000.0


def _write_bif(path, *, frames: int, multiplier_ms: int = 10_000) -> str:
    write_bif(path, frames=frames, multiplier_ms=multiplier_ms)
    os.utime(path, (MTIME, MTIME))
    return str(path)


def _config(sid: str, stype: ServerType, *, name: str | None = None, output=None, path_mappings=None) -> ServerConfig:
    return ServerConfig(
        id=sid,
        type=stype,
        name=name if name is not None else sid.title(),
        enabled=True,
        url="http://127.0.0.1:9",
        auth={},
        libraries=[Library("1", "Movies", ("/data/movies",))],
        output=output if output is not None else {},
        path_mappings=path_mappings or [],
    )


def _matches(sid: str, *library_ids: str) -> list[OwnershipMatch]:
    return [OwnershipMatch(sid, lid, f"Library {lid}", "/data/movies") for lid in library_ids]


@pytest.fixture
def video(tmp_path):
    folder = tmp_path / "media" / "movies" / "Film (2020)"
    folder.mkdir(parents=True)
    path = folder / "Film (2020).mkv"
    path.write_bytes(b"x")
    return str(path)


class TestEmby:
    def test_sidecar_next_to_the_video_with_facts_from_the_bif(self, video):
        cfg = _config("emby-1", ServerType.EMBY, output={})
        sidecar = os.path.join(os.path.dirname(video), "Film (2020)-320-10.bif")
        _write_bif(sidecar, frames=12, multiplier_ms=10_000)

        row = server_preview(cfg, None, video, _matches("emby-1", "1"))

        assert row["path"] == sidecar
        assert row["kind"] == "bif"
        assert row["exists"] is True
        assert row["frame_count"] == 12
        assert row["interval_ms"] == 10_000
        assert row["file_size"] == os.path.getsize(sidecar)
        assert row["created_at"] == datetime.fromtimestamp(MTIME, tz=UTC).isoformat()
        assert (row["server_id"], row["server_name"], row["server_type"]) == ("emby-1", "Emby-1", "emby")
        assert row["error"] == "" and row["note"] == ""

    def test_sidecar_name_follows_the_global_interval(self, video, set_frame_interval):
        set_frame_interval(5)
        cfg = _config("emby-1", ServerType.EMBY, output={})

        row = server_preview(cfg, None, video, _matches("emby-1", "1"))

        assert row["path"] == os.path.join(os.path.dirname(video), "Film (2020)-320-5.bif")
        assert row["exists"] is False
        assert "frame_count" not in row

    def test_without_facts_only_the_header_frame_count_is_read(self, video):
        cfg = _config("emby-1", ServerType.EMBY)
        _write_bif(os.path.join(os.path.dirname(video), "Film (2020)-320-10.bif"), frames=7)

        row = server_preview(cfg, None, video, _matches("emby-1", "1"), with_facts=False)

        assert row["exists"] is True
        assert row["frame_count"] == 7
        assert "interval_ms" not in row and "file_size" not in row

    def test_unreadable_sidecar_is_an_error_row(self, video):
        cfg = _config("emby-1", ServerType.EMBY)
        with open(os.path.join(os.path.dirname(video), "Film (2020)-320-10.bif"), "wb") as f:
            f.write(b"not a bif at all")

        row = server_preview(cfg, None, video, _matches("emby-1", "1"))

        assert row["exists"] is True
        assert row["error"] == "This preview file couldn't be read"
        assert "frame_count" not in row


def _write_sheet(path, *, tiles_filled: int, tile_px: int = 16, grid: int = 10) -> None:
    img = Image.new("RGB", (tile_px * grid, tile_px * grid), (0, 0, 0))
    for i in range(tiles_filled):
        row, col = divmod(i, grid)
        img.paste((255, 255, 255), (col * tile_px, row * tile_px, (col + 1) * tile_px, (row + 1) * tile_px))
    img.save(path, "JPEG", quality=95)


class TestJellyfin:
    def test_save_with_media_is_the_trickplay_folder_next_to_the_video(self, video):
        cfg = _config("jf-1", ServerType.JELLYFIN, output={})
        server = MagicMock()

        row = server_preview(cfg, server, video, _matches("jf-1", "1"))

        assert row["kind"] == "trickplay"
        assert row["path"] == os.path.join(os.path.dirname(video), "Film (2020).trickplay", "320 - 10x10")
        assert row["exists"] is False
        server.find_item_id.assert_not_called()

    def test_trickplay_sheets_give_the_frame_count_and_the_servers_interval(self, video):
        cfg = _config("jf-1", ServerType.JELLYFIN, output={})
        sheets = os.path.join(os.path.dirname(video), "Film (2020).trickplay", "320 - 10x10")
        os.makedirs(sheets)
        _write_sheet(os.path.join(sheets, "0.jpg"), tiles_filled=100)
        _write_sheet(os.path.join(sheets, "1.jpg"), tiles_filled=3)

        row = server_preview(cfg, MagicMock(), video, _matches("jf-1", "1"))

        assert row["exists"] is True
        assert row["frame_count"] == 103
        assert row["interval_ms"] == 10_000
        assert (row["tile_width"], row["tile_height"]) == (10, 10)
        assert row["sheets_dir"] == sheets
        assert row["file_size"] == sum(os.path.getsize(os.path.join(sheets, n)) for n in ("0.jpg", "1.jpg"))

    @pytest.fixture
    def sheet_dir(self, tmp_path):
        folder = tmp_path / "320 - 10x10"
        folder.mkdir()
        return folder

    def test_a_missing_sheet_never_hides_or_moves_the_ones_after_it(self, sheet_dir):
        for number, filled in ((0, 100), (1, 100), (3, 5)):
            _write_sheet(sheet_dir / f"{number}.jpg", tiles_filled=filled)
        (sheet_dir / "3.jpg.meta").write_text("{}")

        info = trickplay_sheet_info(str(sheet_dir))

        assert [(s["index"], os.path.basename(s["path"]), s["exists"]) for s in info["sheets"]] == [
            (0, "0.jpg", True),
            (1, "1.jpg", True),
            (3, "3.jpg", True),
        ]
        assert info["sheet_count"] == 3
        # Frame i is on sheet i // 100, so sheet 3's five frames are 300 to 304.
        assert info["thumbnail_count"] == 305

    @pytest.mark.parametrize(
        ("size", "filled", "leaks_into"),
        [((320, 180), 1, 10), ((320, 180), 3, 12), ((320, 180), 10, 19), ((320, 180), 14, 23), ((312, 176), 3, 3)],
        ids=["below-1", "below-3", "below-a-full-row", "below-14", "beside-3"],
    )
    def test_the_edge_of_a_picture_that_leaks_into_an_empty_tile_is_no_picture(
        self, sheet_dir, size, filled, leaks_into
    ):
        """JPEG blocks are 16 pixels: 180 isn't a whole number of them, and nor is 312."""
        width, height = size

        def box(i: int) -> tuple[int, int, int, int]:
            row, col = divmod(i, 10)
            return col * width, row * height, (col + 1) * width, (row + 1) * height

        sheet = Image.new("RGB", (width * 10, height * 10))
        shade = Image.linear_gradient("L").resize(size)
        picture = Image.merge("RGB", (shade, Image.new("L", size, 200), shade))
        for i in range(filled):
            sheet.paste(picture, box(i))
        sheet.save(sheet_dir / "0.jpg", "JPEG", quality=85)
        with Image.open(sheet_dir / "0.jpg") as saved:
            assert saved.crop(box(leaks_into)).getbbox() is not None, "nothing leaked, so this test proves nothing"

        assert trickplay_sheet_info(str(sheet_dir))["thumbnail_count"] == filled

    def test_a_last_sheet_that_cannot_be_scanned_counts_as_full_and_is_logged(self, sheet_dir):
        whole = sheet_dir / "0.jpg"
        _write_sheet(whole, tiles_filled=3)
        whole.write_bytes(whole.read_bytes()[:-400])
        lines: list[str] = []
        sink = logger.add(lambda message: lines.append(message.record["message"]), level="DEBUG")
        try:
            info = trickplay_sheet_info(str(sheet_dir))
        finally:
            logger.remove(sink)

        assert info["thumbnail_count"] == 100
        assert [line for line in lines if "counts as full" in line and "truncated" in line]

    @pytest.mark.parametrize(
        ("problem", "message"),
        [("gone", "list the sheet folder"), ("empty", "No tile sheets"), ("not a picture", "measure last sheet")],
    )
    def test_a_folder_that_cannot_be_read_is_a_value_error(self, sheet_dir, problem, message):
        if problem == "gone":
            sheet_dir.rmdir()
        elif problem == "not a picture":
            (sheet_dir / "0.jpg").write_bytes(b"nope")

        with pytest.raises(ValueError, match=message):
            trickplay_sheet_info(str(sheet_dir))

    def test_a_sheet_folder_that_cannot_be_listed_says_so_and_not_that_jellyfin_is_down(self, video, monkeypatch):
        from media_preview_generator.inspector import previews

        cfg = _config("jf-1", ServerType.JELLYFIN, name="Jelly", output={})

        def denied(path):
            raise PermissionError(13, "Permission denied", path)

        monkeypatch.setattr(previews.os, "listdir", denied)

        [row] = file_previews(video, [(cfg, None, _matches("jf-1", "1"))])

        assert row["error"] == "This preview's tile sheets couldn't be read"
        assert row["exists"] is False

    def test_off_media_without_a_config_folder_is_a_note(self, video):
        cfg = _config("jf-1", ServerType.JELLYFIN, output={"save_with_media": False})
        server = MagicMock()

        row = server_preview(cfg, server, video, _matches("jf-1", "1"))

        assert row["note"] == NO_JELLYFIN_FOLDER_NOTE
        assert (row["path"], row["exists"]) == ("", False)
        server.find_item_id.assert_not_called()

    def test_off_media_is_under_jellyfins_config_folder_by_item_id(self, video, tmp_path):
        guid = "0123456789abcdef0123456789abcdef"
        cfg = _config(
            "jf-1",
            ServerType.JELLYFIN,
            output={"save_with_media": False, "jellyfin_config_folder": str(tmp_path / "jfcfg")},
        )
        server = MagicMock()
        server.find_item_id.return_value = guid

        row = server_preview(cfg, server, video, _matches("jf-1", "1", "4"))

        server.find_item_id.assert_called_once_with(video, library_ids=["1", "4"])
        # Jellyfin keeps the folder under the dashed GUID.
        assert row["path"] == str(
            tmp_path / "jfcfg" / "data" / "trickplay" / "01" / "01234567-89ab-cdef-0123-456789abcdef" / "320 - 10x10"
        )
        assert row["exists"] is False

    @pytest.mark.parametrize(
        ("reported", "path_under_config", "note"),
        [("cache\\trickplay", "cache/trickplay", ""), ("../x", None, "isn't a folder inside its config folder")],
        ids=["moved", "outside"],
    )
    def test_off_media_follows_the_trickplay_folder_jellyfin_reports(
        self, video, tmp_path, reported, path_under_config, note
    ):
        cfg = _config(
            "jf-1",
            ServerType.JELLYFIN,
            output={"save_with_media": False, "jellyfin_config_folder": str(tmp_path / "jfcfg")},
        )
        server = MagicMock(offmedia_trickplay_root=reported)
        server.find_item_id.return_value = "01234567-89ab-cdef-0123-456789abcdef"

        row = server_preview(cfg, server, video, _matches("jf-1", "1"))

        expected = ""
        if path_under_config:
            leaf = "01/01234567-89ab-cdef-0123-456789abcdef/320 - 10x10"
            expected = str(tmp_path / "jfcfg" / path_under_config / leaf)
        assert row["path"] == expected
        assert note in row["note"]

    def test_off_media_item_not_found_is_a_note(self, video, tmp_path):
        cfg = _config(
            "jf-1",
            ServerType.JELLYFIN,
            name="Jelly",
            output={"save_with_media": False, "jellyfin_config_folder": str(tmp_path / "jfcfg")},
        )
        server = MagicMock()
        server.find_item_id.return_value = None

        row = server_preview(cfg, server, video, _matches("jf-1", "1"))

        assert row["note"] == "Jelly doesn't list this file yet"
        assert row["path"] == ""


def test_off_media_is_under_the_trickplay_folder_the_server_reports(video, tmp_path):
    guid = "0123456789abcdef0123456789abcdef"
    cfg = _config(
        "jf-1",
        ServerType.JELLYFIN,
        output={"save_with_media": False, "jellyfin_config_folder": str(tmp_path / "jfcfg")},
    )
    server = MagicMock(offmedia_trickplay_root="moved/trickplay")
    server.find_item_id.return_value = guid

    row = server_preview(cfg, server, video, _matches("jf-1", "1"))

    assert row["path"] == str(
        tmp_path / "jfcfg" / "moved" / "trickplay" / "01" / "01234567-89ab-cdef-0123-456789abcdef" / "320 - 10x10"
    )


class TestPlex:
    @pytest.fixture
    def plex(self, tmp_path, video):
        media_movies = os.path.dirname(os.path.dirname(video))
        cfg = _config(
            "plex-1",
            ServerType.PLEX,
            name="Plex",
            output={"plex_config_folder": str(tmp_path / "plexcfg")},
            path_mappings=[{"remote_prefix": "/data/movies", "local_prefix": media_movies}],
        )
        server = MagicMock()
        server.find_item_id.return_value = "123"
        server.get_bundle_metadata.return_value = [("abcdef0123", "/data/movies/Film (2020)/Film (2020).mkv")]
        return cfg, server

    def test_bif_is_under_the_config_folder_by_bundle_hash(self, plex, video, tmp_path):
        cfg, server = plex
        expected = os.path.join(
            str(tmp_path / "plexcfg"), "Media", "localhost", "a", "bcdef0123.bundle", "Contents", "Indexes"
        )
        _write_bif(os.path.join(expected, "index-sd.bif"), frames=9)

        row = server_preview(cfg, server, video, _matches("plex-1", "1", "2"))

        server.find_item_id.assert_called_once_with(video, library_ids=["1", "2"])
        server.get_bundle_metadata.assert_called_once_with("123", raise_errors=True)
        assert row["path"] == os.path.join(expected, "index-sd.bif")
        assert row["item_id"] == "123"
        assert row["exists"] is True
        assert row["frame_count"] == 9
        assert row["versions"] == [video]

    def test_fallback_config_folder_when_the_server_has_none(self, plex, video, tmp_path):
        _cfg, server = plex
        cfg = _config("plex-1", ServerType.PLEX, name="Plex", output={})

        row = server_preview(cfg, server, video, _matches("plex-1", "1"), plex_config_folder=str(tmp_path / "fb"))

        assert row["path"].startswith(str(tmp_path / "fb" / "Media" / "localhost") + os.sep)

    def test_no_config_folder_anywhere_is_a_note(self, plex, video):
        _cfg, server = plex
        cfg = _config("plex-1", ServerType.PLEX, name="Plex", output={})

        row = server_preview(cfg, server, video, _matches("plex-1", "1"), plex_config_folder="")

        assert row["note"] == NO_CONFIG_FOLDER_NOTE
        server.find_item_id.assert_not_called()

    @pytest.mark.parametrize(("name", "expected"), [("Plex", "Plex"), ("", "Plex"), ("Den", "Den")])
    def test_item_not_found_is_a_note(self, plex, video, name, expected):
        cfg, server = plex
        cfg.name = name
        server.find_item_id.return_value = None

        row = server_preview(cfg, server, video, _matches("plex-1", "1"))

        assert row["note"] == f"{expected} doesn't list this file yet"
        assert (row["path"], row["exists"]) == ("", False)
        server.get_bundle_metadata.assert_not_called()

    @pytest.mark.parametrize("parts", [[], [("", "/data/movies/Film (2020)/Film (2020).mkv")]])
    def test_no_analysed_part_is_a_note(self, plex, video, parts):
        cfg, server = plex
        server.get_bundle_metadata.return_value = parts

        row = server_preview(cfg, server, video, _matches("plex-1", "1"))

        assert row["note"] == NOT_ANALYSED_NOTE
        assert row["path"] == ""

    def test_versions_list_only_local_files_that_exist(self, plex, video):
        cfg, server = plex
        folder = os.path.dirname(video)
        uhd = os.path.join(folder, "Film (2020) - 2160p.mkv")
        with open(uhd, "wb") as f:
            f.write(b"x")
        server.get_bundle_metadata.return_value = [
            ("abcdef0123", "/data/movies/Film (2020)/Film (2020).mkv"),
            ("bbcdef0123", "/data/movies/Film (2020)/Film (2020) - 2160p.mkv"),
            ("cbcdef0123", "/data/movies/Film (2020)/Film (2020) - 720p.mkv"),
            ("dbcdef0123", ""),
        ]

        row = server_preview(cfg, server, video, _matches("plex-1", "1"))

        assert row["versions"] == [video, uhd]
        assert os.path.basename(os.path.dirname(os.path.dirname(os.path.dirname(row["path"])))) == "bcdef0123.bundle"

    def test_replaced_source_still_inspects_the_preview_plex_currently_indexes(self, plex, video):
        from pathlib import Path

        from media_preview_generator.output.plex_bundle import PlexBundleAdapter
        from media_preview_generator.output.plex_hash import calculate_plex_hash

        cfg, server = plex
        folder = cfg.output["plex_config_folder"]
        indexed_bif = PlexBundleAdapter.bundle_bif_path(folder, "abcdef0123")
        _write_bif(indexed_bif, frames=9)
        Path(video).write_bytes(b"replacement not yet indexed by Plex")
        current_bif = PlexBundleAdapter.bundle_bif_path(folder, calculate_plex_hash(video))
        assert current_bif != indexed_bif
        _write_bif(current_bif, frames=3)

        row = server_preview(cfg, server, video, _matches("plex-1", "1"))

        assert row["path"] == str(indexed_bif)
        assert row["frame_count"] == 9
        server.get_bundle_metadata.assert_called_once_with("123", raise_errors=True)

    def test_exact_mapped_part_wins_when_versions_have_the_same_filename(self, plex, video):
        cfg, server = plex
        cfg.path_mappings = [{"remote_prefix": "/server/uhd", "local_prefix": os.path.dirname(video)}]
        filename = os.path.basename(video)
        server.get_bundle_metadata.return_value = [
            ("aaaa1111", f"/server/hd/{filename}"),
            ("bbbb2222", f"/server/uhd/{filename}"),
        ]

        row = server_preview(cfg, server, video, _matches("plex-1", "1"))

        assert "/b/bbb2222.bundle/" in row["path"]
        assert row["versions"] == [video]

    @pytest.mark.parametrize(
        ("parts", "expected"),
        [
            ([("aa", "/remote/hd/Film.mkv"), ("bb", "/remote/uhd/Film.mkv")], "bb"),
            ([("aa", "/one/Film.mkv"), ("bb", "/two/Film.mkv")], "aa"),
            ([("aa", "/remote/Other.mkv")], "aa"),
            ([("aa", "/remote/Other.mkv"), ("", "/remote/uhd/Film.mkv")], None),
            ([("", "/remote/Other.mkv")], None),
        ],
    )
    def test_indexed_reader_preserves_suffix_and_fallback_selection(self, plex, parts, expected):
        cfg, server = plex
        cfg.path_mappings = []
        server.get_bundle_metadata.return_value = parts

        row = server_preview(cfg, server, "/local/uhd/Film.mkv", _matches("plex-1", "1"))

        if expected is None:
            assert row["note"] == NOT_ANALYSED_NOTE
            assert row["path"] == ""
        else:
            assert f"/{expected[0]}/{expected[1:]}.bundle/" in row["path"]


@pytest.mark.real_plex_server
class TestAStoppedServer:
    """A real client whose requests are refused: the row says the server couldn't be reached, not that the file isn't
    listed or analysed."""

    @staticmethod
    def _stopped(server_type, output):
        cfg = _config("s-1", server_type, name="Attic", output=output)
        cfg.url = "http://127.0.0.1:1"
        cfg.auth = {"token": "t", "method": "api_key", "api_key": "k"}
        cls = PlexServer if server_type is ServerType.PLEX else JellyfinServer
        return cfg, cls(cfg), _matches("s-1", "1")

    @pytest.mark.parametrize(
        ("server_type", "output"),
        [
            (ServerType.PLEX, {"plex_config_folder": "/plexcfg"}),
            (ServerType.JELLYFIN, {"save_with_media": False, "jellyfin_config_folder": "/jfcfg"}),
        ],
        ids=["plex", "jellyfin"],
    )
    def test_the_row_says_it_could_not_be_reached(self, video, server_type, output):
        [row] = file_previews(video, [self._stopped(server_type, output)])

        assert row["error"] == "Couldn't reach Attic"
        assert row["note"] == ""

    def test_parts_that_cannot_be_read_are_not_an_unanalyzed_file(self):
        _cfg, server, _matched = self._stopped(ServerType.PLEX, {})

        with pytest.raises(ItemLookupError):
            server.get_bundle_metadata("5", raise_errors=True)
        assert server.get_bundle_metadata("5") == []


class TestFilePreviews:
    def test_a_server_that_raises_marks_only_its_own_row(self, video):
        emby = _config("emby-1", ServerType.EMBY)
        _write_bif(os.path.join(os.path.dirname(video), "Film (2020)-320-10.bif"), frames=4)
        plex = _config("plex-1", ServerType.PLEX, name="Plex", output={"plex_config_folder": "/plexcfg"})
        broken = MagicMock()
        broken.find_item_id.side_effect = RuntimeError("boom")

        rows = file_previews(video, [(plex, broken, _matches("plex-1", "1")), (emby, None, _matches("emby-1", "1"))])

        assert [r["server_id"] for r in rows] == ["plex-1", "emby-1"]
        assert rows[0]["error"] == "Couldn't reach Plex"
        assert (rows[0]["kind"], rows[0]["exists"]) == ("bif", False)
        assert rows[1]["error"] == ""
        assert (rows[1]["exists"], rows[1]["frame_count"]) == (True, 4)

    def test_a_server_that_hangs_past_the_timeout_is_an_error_row(self, video):
        emby = _config("emby-1", ServerType.EMBY)
        jf = _config(
            "jf-1",
            ServerType.JELLYFIN,
            name="Jelly",
            output={"save_with_media": False, "jellyfin_config_folder": "/jfcfg"},
        )
        release = threading.Event()
        hanging = MagicMock()
        hanging.find_item_id.side_effect = lambda *a, **k: release.wait(5) and None
        try:
            rows = file_previews(
                video,
                [(jf, hanging, _matches("jf-1", "1")), (emby, None, _matches("emby-1", "1"))],
                timeout_s=0.2,
            )
        finally:
            release.set()

        assert rows[0]["error"] == "Couldn't reach Jelly"
        assert rows[0]["kind"] == "trickplay"
        assert rows[1]["error"] == "" and rows[1]["server_id"] == "emby-1"

    def test_several_slow_servers_share_one_deadline(self, video, monkeypatch):
        owners = []
        for n in range(3):
            cfg = _config(
                f"jf-{n}",
                ServerType.JELLYFIN,
                output={"save_with_media": False, "jellyfin_config_folder": "/jfcfg"},
            )
            server = MagicMock()
            server.find_item_id.return_value = ""
            owners.append((cfg, server, _matches(cfg.id, "1")))
        waited = fake_lookups(monkeypatch, [0.2, None, None])

        rows = file_previews(video, owners, timeout_s=0.5)

        # Each wait gets what the ones before it left of the one deadline.
        assert waited == pytest.approx([0.5, 0.3, 0.0])
        assert [r["error"] != "" for r in rows] == [False, True, True]

    def test_previews_next_to_the_video_never_wait_behind_a_hung_server(self, video, monkeypatch):
        plex = _config("plex-1", ServerType.PLEX, name="Plex", output={"plex_config_folder": "/plexcfg"})
        emby = _config("emby-1", ServerType.EMBY)
        jf = _config("jf-1", ServerType.JELLYFIN)
        _write_bif(os.path.join(os.path.dirname(video), "Film (2020)-320-10.bif"), frames=4)
        release = threading.Event()
        hanging = MagicMock()
        hanging.find_item_id.side_effect = lambda *a, **k: release.wait(5) and None
        with ThreadPoolExecutor(max_workers=1) as one_thread:
            monkeypatch.setattr(lookups, "_POOL", one_thread)
            try:
                rows = file_previews(
                    video,
                    [
                        (plex, hanging, _matches("plex-1", "1")),
                        (emby, None, _matches("emby-1", "1")),
                        (jf, None, _matches("jf-1", "1")),
                    ],
                    timeout_s=0.1,
                )
            finally:
                release.set()

        assert [r["error"] for r in rows] == ["Couldn't reach Plex", "", ""]
        assert (rows[1]["exists"], rows[2]["exists"]) == (True, False)

    def test_a_resting_server_is_not_asked(self, video):
        plex = _config("plex-1", ServerType.PLEX, name="Plex", output={"plex_config_folder": "/plexcfg"})
        lookups._silent["plex-1"] = lookups._Silence(until=time.monotonic() + 60)
        server = MagicMock()

        [row] = file_previews(video, [(plex, server, _matches("plex-1", "1"))])

        assert row["error"] == "Couldn't reach Plex"
        server.find_item_id.assert_not_called()

    def test_with_facts_is_passed_to_every_lookup(self, video):
        emby = _config("emby-1", ServerType.EMBY)
        _write_bif(os.path.join(os.path.dirname(video), "Film (2020)-320-10.bif"), frames=4)

        [row] = file_previews(video, [(emby, None, _matches("emby-1", "1"))], with_facts=False)

        assert row["frame_count"] == 4
        assert "interval_ms" not in row


def _preview_row(kind: str, *, exists=True, error="", frame_count=10, sid="s") -> dict:
    return {"server_id": sid, "kind": kind, "exists": exists, "error": error, "frame_count": frame_count}


class TestChosenPreview:
    def test_an_existing_bif_wins_over_an_earlier_trickplay(self):
        rows = [_preview_row("trickplay", sid="jf"), _preview_row("bif", sid="emby")]

        assert chosen_preview(rows)["server_id"] == "emby"

    def test_trickplay_when_no_bif_is_usable(self):
        rows = [_preview_row("bif", exists=False, sid="plex"), _preview_row("trickplay", sid="jf")]

        assert chosen_preview(rows)["server_id"] == "jf"

    @pytest.mark.parametrize(
        "bad",
        [
            {"error": "Couldn't reach Plex"},
            {"frame_count": 0},
            {"frame_count": None},
            {"exists": False},
        ],
    )
    def test_rows_with_an_error_no_frames_or_no_file_are_skipped(self, bad):
        rows = [_preview_row("bif", sid="first", **bad), _preview_row("bif", sid="second")]

        assert chosen_preview(rows)["server_id"] == "second"

    def test_none_when_nothing_is_usable(self):
        assert chosen_preview([_preview_row("bif", exists=False), _preview_row("trickplay", error="x")]) is None
        assert chosen_preview([]) is None
