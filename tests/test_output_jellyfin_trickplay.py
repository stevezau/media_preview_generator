"""Tests for the Jellyfin native trickplay output adapter.

Verifies that:

- the on-disk layout matches Jellyfin 10.10+'s saved-with-media format
  (``<media_dir>/<basename>.trickplay/<width> - <tileW>x<tileH>/``),
- frames are packed into 10x10 JPG tile sheets (the Jellyfin native
  format — *not* BIF, which is Jellyscrub-plugin territory),
- no manifest.json is written (Jellyfin synthesises ``TrickplayInfo``
  from the directory listing + sub-dir name),
- publish is atomic — no partial tile set is ever observable in the
  final directory (closes the race where Jellyfin's 3 AM
  ``TrickplayImagesTask`` could adopt a half-written directory and
  persist a bad ``ThumbnailCount`` to its DB forever).
"""

from __future__ import annotations

import errno
import os
import shutil
import time
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from loguru import logger
from PIL import Image

from media_preview_generator.output import BifBundle, JellyfinTrickplayAdapter
from media_preview_generator.output.jellyfin_trickplay import (
    jellyfin_config_data_marker,
    looks_like_jellyfin_config_dir,
)


def _write_synthetic_frame(
    path: Path, *, size: tuple[int, int] = (320, 180), color: tuple[int, int, int] = (10, 20, 30)
) -> None:
    img = Image.new("RGB", size, color)
    img.save(path, "JPEG", quality=80)


def _assert_tile(sheet: Image.Image, index: int, color: tuple[int, int, int]) -> None:
    """The middle of 320x180 tile ``index`` of a 10-wide sheet is ``color``, give or take JPEG."""
    row, col = divmod(index, 10)
    pixel = sheet.getpixel((col * 320 + 160, row * 180 + 90))
    assert all(abs(got - want) <= 12 for got, want in zip(pixel, color, strict=True)), (index, pixel, color)


def _populate_frames(frame_dir: Path, *, count: int, size: tuple[int, int] = (320, 180)) -> None:
    frame_dir.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        _write_synthetic_frame(frame_dir / f"{i:05d}.jpg", size=size)


def _make_bundle(canonical_path: str, frame_dir: Path, frame_count: int) -> BifBundle:
    return BifBundle(
        canonical_path=canonical_path,
        frame_dir=frame_dir,
        bif_path=None,
        frame_interval=10,
        width=320,
        height=180,
        frame_count=frame_count,
    )


class TestNeedsServerMetadata:
    def test_returns_false(self):
        """Jellyfin tile layout is derived purely from canonical_path.
        item_id is an optional plugin fast-path, not a publish
        requirement — the adapter must report this honestly so the
        dispatcher doesn't pay a 30s Pass-2 cost for nothing."""
        assert JellyfinTrickplayAdapter().needs_server_metadata() is False


class TestComputeOutputPaths:
    def test_sheet0_path_matches_jellyfin_pathmanager_formula(self, tmp_path):
        """Path must match Jellyfin's ``GetTrickplayDirectory(item, saveWithMedia=true)``
        plus the ``<width> - <tileW>x<tileH>`` sub-directory — verified
        against ``release-10.11.z`` source at
        Emby.Server.Implementations/Library/PathManager.cs.
        """
        adapter = JellyfinTrickplayAdapter(width=320)
        bundle = _make_bundle(
            "/m/Foo (2024)/Foo (2024).mkv",
            tmp_path,
            frame_count=0,
        )
        paths = adapter.compute_output_paths(bundle, MagicMock(), item_id="42")

        assert len(paths) == 1
        assert paths[0] == Path("/m/Foo (2024)/Foo (2024).trickplay/320 - 10x10/0.jpg")

    def test_respects_custom_width(self, tmp_path):
        adapter = JellyfinTrickplayAdapter(width=480)
        bundle = _make_bundle("/m/Foo.mkv", tmp_path, frame_count=0)
        paths = adapter.compute_output_paths(bundle, MagicMock(), item_id="42")
        assert paths[0] == Path("/m/Foo.trickplay/480 - 10x10/0.jpg")

    def test_missing_item_id_does_not_raise(self, tmp_path):
        """Item-id is no longer required — the layout is derivable from
        canonical_path alone. This pins the contract change that lets
        the dispatcher skip item-id lookups on webhook paths where no
        hint is available (Sonarr/Radarr never send Jellyfin ids)."""
        adapter = JellyfinTrickplayAdapter()
        bundle = _make_bundle("/m/Foo.mkv", tmp_path, frame_count=0)
        paths = adapter.compute_output_paths(bundle, MagicMock(), item_id=None)
        assert paths[0] == Path("/m/Foo.trickplay/320 - 10x10/0.jpg")


class TestPublish:
    def test_writes_one_sheet_for_under_100_frames(self, tmp_path):
        frame_dir = tmp_path / "frames"
        _populate_frames(frame_dir, count=15)

        media_dir = tmp_path / "Movies" / "Test (2024)"
        media_dir.mkdir(parents=True)
        media_file = media_dir / "Test (2024).mkv"
        media_file.write_bytes(b"")

        adapter = JellyfinTrickplayAdapter(width=320, frame_interval=10)
        bundle = _make_bundle(str(media_file), frame_dir, frame_count=15)
        sheet0 = adapter.compute_output_paths(bundle, MagicMock(), item_id="abc-id")[0]

        adapter.publish(bundle, [sheet0], item_id="abc-id")

        # Exactly one sheet for 15 frames (10x10 grid holds up to 100).
        sheets_dir = media_dir / "Test (2024).trickplay" / "320 - 10x10"
        assert sheets_dir.is_dir()
        sheet_files = sorted(sheets_dir.iterdir())
        assert len(sheet_files) == 1
        assert sheet_files[0].name == "0.jpg"

        # Sheet image is 10x10 grid even when only 15 thumbnails were
        # available — empty cells are black, matching Jellyfin's behaviour.
        with Image.open(sheet_files[0]) as sheet:
            assert sheet.size == (3200, 1800)  # 10*320 x 10*180

        # No manifest is written — Jellyfin synthesises TrickplayInfo
        # from the directory listing + sub-dir name on import.
        assert not list(media_dir.glob("*.json"))
        assert not list((media_dir / "Test (2024).trickplay").glob("*.json"))

    def test_writes_multiple_sheets_for_over_100_frames(self, tmp_path):
        frame_dir = tmp_path / "frames"
        _populate_frames(frame_dir, count=250)

        media_dir = tmp_path / "Movies" / "Long (2024)"
        media_dir.mkdir(parents=True)
        media_file = media_dir / "Long (2024).mkv"
        media_file.write_bytes(b"")

        adapter = JellyfinTrickplayAdapter(width=320, frame_interval=10)
        bundle = _make_bundle(str(media_file), frame_dir, frame_count=250)
        sheet0 = adapter.compute_output_paths(bundle, MagicMock(), item_id="long-id")[0]

        adapter.publish(bundle, [sheet0], item_id="long-id")

        sheets_dir = media_dir / "Long (2024).trickplay" / "320 - 10x10"
        sheet_files = sorted(sheets_dir.iterdir())
        # 250 frames / 100 per sheet = 3 sheets (last one partially filled).
        assert [s.name for s in sheet_files] == ["0.jpg", "1.jpg", "2.jpg"]

    def test_publish_succeeds_without_item_id(self, tmp_path):
        """Mirror of the item_id=None path — verifies publish writes
        tiles successfully when Sonarr/Radarr gave us no Jellyfin id
        (the 100% common case in practice)."""
        frame_dir = tmp_path / "frames"
        _populate_frames(frame_dir, count=5)

        media_file = tmp_path / "No (2024).mkv"
        media_file.write_bytes(b"")

        adapter = JellyfinTrickplayAdapter(width=320)
        bundle = _make_bundle(str(media_file), frame_dir, frame_count=5)
        sheet0 = adapter.compute_output_paths(bundle, MagicMock(), item_id=None)[0]

        adapter.publish(bundle, [sheet0], item_id=None)

        sheets_dir = tmp_path / "No (2024).trickplay" / "320 - 10x10"
        assert sheets_dir.is_dir()
        assert (sheets_dir / "0.jpg").is_file()

    def test_creates_missing_trickplay_dir(self, tmp_path):
        frame_dir = tmp_path / "frames"
        _populate_frames(frame_dir, count=5)

        media_dir = tmp_path / "Movies" / "X"
        media_dir.mkdir(parents=True)
        media_file = media_dir / "X.mkv"
        media_file.write_bytes(b"")

        # No trickplay directory yet.
        assert not (media_dir / "X.trickplay").exists()

        adapter = JellyfinTrickplayAdapter()
        bundle = _make_bundle(str(media_file), frame_dir, frame_count=5)
        sheet0 = adapter.compute_output_paths(bundle, MagicMock(), item_id="x")[0]
        adapter.publish(bundle, [sheet0], item_id="x")

        assert (media_dir / "X.trickplay" / "320 - 10x10").is_dir()

    def test_atomic_replace_of_existing_trickplay_dir(self, tmp_path):
        """A prior complete .trickplay/ from an earlier run gets atomically
        replaced by the new one — stale sheets never survive into the
        new set, and the directory is never partially visible during the
        swap (verified in test_no_partial_visibility_during_swap).

        Prior behaviour wrote in-place: Jellyfin's 3 AM task could adopt
        a mid-write dir and persist ThumbnailCount wrong forever."""
        frame_dir = tmp_path / "frames"
        _populate_frames(frame_dir, count=15)

        media_dir = tmp_path / "M"
        media_dir.mkdir()
        media_file = media_dir / "Foo.mkv"
        media_file.write_bytes(b"")

        # Pre-create a stale .trickplay/ as if a prior run with more
        # frames had left it there.
        stale_dir = media_dir / "Foo.trickplay" / "320 - 10x10"
        stale_dir.mkdir(parents=True)
        for i in range(8):
            (stale_dir / f"{i}.jpg").write_bytes(b"\xff\xd8\xff stale")

        adapter = JellyfinTrickplayAdapter(width=320)
        bundle = _make_bundle(str(media_file), frame_dir, frame_count=15)
        sheet0 = adapter.compute_output_paths(bundle, MagicMock(), item_id="x")[0]
        adapter.publish(bundle, [sheet0], item_id="x")

        # Only the new single sheet should exist. Stale sheets 1..7 are
        # gone because the atomic rename replaced the entire directory.
        sheet_files = sorted(stale_dir.iterdir())
        assert [f.name for f in sheet_files] == ["0.jpg"]

        # Staging + .old directories were cleaned up.
        parent = media_dir / "Foo.trickplay"
        siblings = {p.name for p in parent.parent.iterdir()}
        # No leftover .Foo.trickplay.staging or .Foo.trickplay.old.
        assert not any(s.startswith(".") for s in siblings)

    @pytest.mark.parametrize("has_old_set", [True, False], ids=["replacing", "first-publish"])
    def test_no_partial_visibility_during_swap(self, tmp_path, has_old_set):
        """At every rename Jellyfin may look: it finds no sheet folder, the whole old set or the whole new one."""
        frame_dir = tmp_path / "frames"
        _populate_frames(frame_dir, count=101)  # two sheets, so half a set is possible
        media_file = tmp_path / "A.mkv"
        media_file.write_bytes(b"")
        sheets_dir = tmp_path / "A.trickplay" / "320 - 10x10"
        staging_dir = tmp_path / ".A.trickplay.staging"
        old_set = {"0.jpg": b"old 0", "1.jpg": b"old 1", "2.jpg": b"old 2"} if has_old_set else None
        if old_set:
            sheets_dir.mkdir(parents=True)
            for name, data in old_set.items():
                (sheets_dir / name).write_bytes(data)
        adapter = JellyfinTrickplayAdapter(width=320)
        bundle = _make_bundle(str(media_file), frame_dir, frame_count=101)
        sheet0 = adapter.compute_output_paths(bundle, MagicMock(), item_id=None)[0]

        def visible() -> str:
            if not sheets_dir.exists():
                return "absent"
            contents = {p.name: p.read_bytes() for p in sheets_dir.iterdir()}
            if contents == old_set:
                return "old"
            assert sorted(contents) == ["0.jpg", "1.jpg"], sorted(contents)
            for name in contents:
                with Image.open(sheets_dir / name) as sheet:
                    assert sheet.size == (3200, 1800)
            return "new"

        seen: list[str] = []
        original_rename = os.rename

        def _spying_rename(src, dst):
            seen.append(visible())
            if Path(src) in (staging_dir, staging_dir / sheets_dir.name):
                assert sorted(p.name for p in (staging_dir / sheets_dir.name).iterdir()) == ["0.jpg", "1.jpg"]
            original_rename(src, dst)
            seen.append(visible())

        with patch("media_preview_generator.output.jellyfin_trickplay.os.rename", side_effect=_spying_rename):
            adapter.publish(bundle, [sheet0], item_id=None)

        assert seen == (["old", "absent", "absent", "new"] if has_old_set else ["absent", "new"])
        assert visible() == "new"
        assert not staging_dir.exists()

    def test_empty_frame_dir_raises(self, tmp_path):
        frame_dir = tmp_path / "empty_frames"
        frame_dir.mkdir()

        media_file = tmp_path / "Foo.mkv"
        media_file.write_bytes(b"")

        adapter = JellyfinTrickplayAdapter()
        bundle = _make_bundle(str(media_file), frame_dir, frame_count=0)
        sheet0 = adapter.compute_output_paths(bundle, MagicMock(), item_id="x")[0]

        with pytest.raises(RuntimeError, match="No JPG frames"):
            adapter.publish(bundle, [sheet0], item_id="x")

    def test_empty_output_paths_raises(self, tmp_path):
        adapter = JellyfinTrickplayAdapter()
        bundle = _make_bundle("/m/Foo.mkv", tmp_path, frame_count=0)
        with pytest.raises(ValueError):
            adapter.publish(bundle, [])

    def test_each_frame_lands_in_its_own_tile_in_order(self, tmp_path):
        """Jellyfin finds a moment by counting tiles left to right, top to bottom, then on to the next sheet."""
        frame_dir = tmp_path / "frames"
        _populate_frames(frame_dir, count=101)
        colors = {
            0: (200, 30, 30),
            1: (30, 200, 30),
            9: (30, 30, 200),
            10: (200, 200, 30),
            99: (30, 200, 200),
            100: (200, 30, 200),
        }
        for index, color in colors.items():
            _write_synthetic_frame(frame_dir / f"{index:05d}.jpg", color=color)
        media_file = tmp_path / "Foo.mkv"
        media_file.write_bytes(b"")
        adapter = JellyfinTrickplayAdapter()
        bundle = _make_bundle(str(media_file), frame_dir, frame_count=101)

        adapter.publish(bundle, adapter.compute_output_paths(bundle, None, item_id=None))

        sheets = tmp_path / "Foo.trickplay" / "320 - 10x10"
        with Image.open(sheets / "0.jpg") as first:
            for index in (0, 1, 9, 10, 99):
                _assert_tile(first, index, colors[index])
        with Image.open(sheets / "1.jpg") as second:
            _assert_tile(second, 0, colors[100])
            _assert_tile(second, 1, (0, 0, 0))

    def test_resizes_frames_when_dimensions_differ(self, tmp_path):
        # Mixed-size frames (shouldn't normally happen but guard against
        # FFmpeg quirks). Sheet should still come out a uniform grid.
        frame_dir = tmp_path / "frames"
        frame_dir.mkdir()
        _write_synthetic_frame(frame_dir / "00000.jpg", size=(320, 180))
        _write_synthetic_frame(frame_dir / "00001.jpg", size=(640, 360), color=(200, 30, 30))  # mismatched

        media_file = tmp_path / "Foo.mkv"
        media_file.write_bytes(b"")

        adapter = JellyfinTrickplayAdapter()
        bundle = _make_bundle(str(media_file), frame_dir, frame_count=2)
        sheet0 = adapter.compute_output_paths(bundle, MagicMock(), item_id="x")[0]
        adapter.publish(bundle, [sheet0], item_id="x")

        with Image.open(sheet0) as sheet:
            # Tile size = first frame's size = 320x180.
            assert sheet.size == (3200, 1800)
            _assert_tile(sheet, 0, (10, 20, 30))
            _assert_tile(sheet, 1, (200, 30, 30))
            for neighbour in (2, 11):
                _assert_tile(sheet, neighbour, (0, 0, 0))


class TestFolderRenameRefused:
    """Some filesystems (pooled disks, network shares) refuse to rename a folder. The finished sheets are then copied
    in.

    Whatever goes wrong on that path, the previous set stays complete or reads as missing, and nothing hidden is left
    beside the video.
    """

    PRIOR = {"0.jpg": b"prior 0", "1.jpg": b"prior 1", "2.jpg": b"prior 2"}

    @pytest.fixture
    def media_file(self, tmp_path) -> Path:
        media_file = tmp_path / "media" / "Foo.mkv"
        media_file.parent.mkdir()
        media_file.write_bytes(b"film")
        return media_file

    @pytest.fixture
    def sheets_dir(self, media_file) -> Path:
        return media_file.parent / "Foo.trickplay" / "320 - 10x10"

    @pytest.fixture
    def prior(self, sheets_dir) -> Path:
        sheets_dir.mkdir(parents=True)
        for name, data in self.PRIOR.items():
            (sheets_dir / name).write_bytes(data)
        return sheets_dir

    @staticmethod
    def _publish(tmp_path, media_file) -> None:
        """Publish two sheets (101 frames)."""
        _populate_frames(tmp_path / "frames", count=101)
        bundle = _make_bundle(str(media_file), tmp_path / "frames", frame_count=101)
        adapter = JellyfinTrickplayAdapter(width=320)
        adapter.publish(bundle, adapter.compute_output_paths(bundle, None, item_id=None))

    @staticmethod
    def _refuse_renames(monkeypatch, *, calls: tuple[int, ...] | None = None, code: int = errno.EXDEV) -> None:
        """Make ``os.rename`` fail: always, or only on the given calls (1: old set aside, 2: new in, 3: old back)."""
        real, seen = os.rename, []

        def rename(src, dst):
            seen.append(src)
            if calls is None or len(seen) in calls:
                raise OSError(code, os.strerror(code), str(src))
            return real(src, dst)

        monkeypatch.setattr(os, "rename", rename)

    @staticmethod
    def _fail_second(monkeypatch, module, name: str, code: int = errno.ENOSPC) -> None:
        """Make the second call of ``module.name`` fail."""
        real, seen = getattr(module, name), []

        def call(src, dst, **kwargs):
            seen.append(src)
            if len(seen) == 2:
                raise OSError(code, os.strerror(code), str(dst))
            return real(src, dst, **kwargs)

        monkeypatch.setattr(module, name, call)

    @staticmethod
    def _contents(folder: Path) -> dict[str, bytes]:
        return {p.name: p.read_bytes() for p in folder.iterdir()}

    @pytest.mark.parametrize("refused", [None, (2,)], ids=["every-rename", "only-the-new-set"])
    def test_new_sheets_replace_the_whole_prior_set(self, tmp_path, monkeypatch, media_file, prior, refused):
        (prior / ".7.jpg.new").write_bytes(b"left by a copy that was killed")
        self._refuse_renames(monkeypatch, calls=refused)

        self._publish(tmp_path, media_file)

        assert sorted(self._contents(prior)) == ["0.jpg", "1.jpg"]
        for sheet_path in prior.iterdir():
            with Image.open(sheet_path) as sheet:
                assert sheet.size == (3200, 1800)
        assert sorted(p.name for p in media_file.parent.iterdir()) == ["Foo.mkv", "Foo.trickplay"]

    def test_first_publish_lands_too(self, tmp_path, monkeypatch, media_file, sheets_dir):
        self._refuse_renames(monkeypatch)

        self._publish(tmp_path, media_file)

        assert sorted(self._contents(sheets_dir)) == ["0.jpg", "1.jpg"]
        assert sorted(p.name for p in media_file.parent.iterdir()) == ["Foo.mkv", "Foo.trickplay"]

    @pytest.mark.parametrize("refused", [None, (2,)], ids=["every-rename", "only-the-new-set"])
    def test_a_full_disk_while_copying_keeps_the_prior_set(self, tmp_path, monkeypatch, media_file, prior, refused):
        self._refuse_renames(monkeypatch, calls=refused)
        self._fail_second(monkeypatch, shutil, "copyfile")

        with pytest.raises(OSError, match="No space left"):
            self._publish(tmp_path, media_file)

        assert self._contents(prior) == self.PRIOR
        assert sorted(p.name for p in media_file.parent.iterdir()) == ["Foo.mkv", "Foo.trickplay"]

    def test_a_first_publish_that_fails_leaves_the_media_folder_as_it_was(self, tmp_path, monkeypatch, media_file):
        self._refuse_renames(monkeypatch)
        self._fail_second(monkeypatch, shutil, "copyfile")

        with pytest.raises(OSError, match="No space left"):
            self._publish(tmp_path, media_file)

        assert [p.name for p in media_file.parent.iterdir()] == ["Foo.mkv"]

    @pytest.mark.parametrize("noted", [True, False], ids=["old-note", "no-note"])
    def test_a_swap_cut_short_between_sheets_is_not_taken_for_a_preview(
        self, tmp_path, monkeypatch, media_file, prior, noted
    ):
        from media_preview_generator.output.journal import outputs_fresh_for_source, write_meta

        sheet0 = prior / "0.jpg"
        if noted:
            write_meta([sheet0], str(media_file))
        assert outputs_fresh_for_source([sheet0], str(media_file))
        self._refuse_renames(monkeypatch)
        self._fail_second(monkeypatch, os, "replace")

        with pytest.raises(OSError, match="No space left"):
            self._publish(tmp_path, media_file)

        assert not sheet0.exists()
        assert not outputs_fresh_for_source([sheet0], str(media_file))
        assert not [p.name for p in prior.iterdir() if p.name.startswith(".")]
        assert sorted(p.name for p in media_file.parent.iterdir()) == ["Foo.mkv", "Foo.trickplay"]

    def test_the_only_copy_of_the_prior_set_is_kept_when_it_cannot_be_put_back(
        self, tmp_path, monkeypatch, media_file, prior
    ):
        self._refuse_renames(monkeypatch, calls=(2, 3))
        self._fail_second(monkeypatch, shutil, "copyfile")

        with pytest.raises(OSError, match="No space left"):
            self._publish(tmp_path, media_file)

        set_aside = media_file.parent / ".Foo.trickplay.old"
        assert self._contents(set_aside) == self.PRIOR
        assert not (media_file.parent / ".Foo.trickplay.staging").exists()

        # The next publish that gets as far as a finished set clears it.
        monkeypatch.undo()
        self._publish(tmp_path, media_file)
        assert sorted(self._contents(prior)) == ["0.jpg", "1.jpg"]
        assert sorted(p.name for p in media_file.parent.iterdir()) == ["Foo.mkv", "Foo.trickplay"]

    def test_a_folder_this_app_may_not_change_gets_the_permission_advice(
        self, tmp_path, monkeypatch, media_file, prior
    ):
        self._refuse_renames(monkeypatch, code=errno.EACCES)

        def refuse_copy(src, dst, **kwargs):
            raise OSError(errno.EACCES, os.strerror(errno.EACCES), str(dst))

        monkeypatch.setattr(shutil, "copyfile", refuse_copy)
        messages: list[str] = []
        sink_id = logger.add(lambda msg: messages.append(str(msg)), level="ERROR", format="{message}")
        try:
            with pytest.raises(PermissionError):
                self._publish(tmp_path, media_file)
        finally:
            logger.remove(sink_id)

        assert self._contents(prior) == self.PRIOR
        assert sorted(p.name for p in media_file.parent.iterdir()) == ["Foo.mkv", "Foo.trickplay"]
        assert len(messages) == 1, messages
        assert str(prior) in messages[0]
        assert "permission denied" in messages[0] and "PUID and PGID" in messages[0]


class TestInterruptedWritesSwept:
    """A kill during a publish leaves the staging or set-aside folder behind; the clean-up removes it an hour later."""

    @pytest.fixture
    def folder(self, tmp_path) -> Path:
        folder = tmp_path / "Movies"
        folder.mkdir()
        (folder / "Foo.mkv").write_bytes(b"film")
        return folder

    @pytest.fixture
    def an_hour_later(self, monkeypatch) -> None:
        """Move the sweep's clock on: a folder's change time can't be set back from a test."""
        later = types.SimpleNamespace(time=lambda: time.time() + 3700)
        monkeypatch.setattr("media_preview_generator.output.base.time", later)

    @staticmethod
    def _write_folder(path: Path) -> Path:
        (path / "320 - 10x10").mkdir(parents=True)
        (path / "320 - 10x10" / "0.jpg").write_bytes(b"jpg")
        return path

    @pytest.mark.parametrize("name", [".Gone.trickplay.staging", ".Gone.trickplay.old", ".Foo.trickplay.staging"])
    def test_leftovers_go_after_an_hour(self, folder, an_hour_later, name):
        leftover = self._write_folder(folder / name)

        assert JellyfinTrickplayAdapter().sweep_stale_write_temps(folder) == [leftover]

        assert [p.name for p in folder.iterdir()] == ["Foo.mkv"]

    @pytest.mark.parametrize("name", [".Other.trickplay.staging", ".Other.trickplay.old"])
    def test_a_folder_another_worker_may_be_using_stays(self, folder, name):
        in_use = self._write_folder(folder / name)

        assert JellyfinTrickplayAdapter().sweep_stale_write_temps(folder) == []

        assert (in_use / "320 - 10x10" / "0.jpg").exists()

    def test_old_sheets_set_aside_a_moment_ago_stay(self, folder):
        # Renaming the live folder keeps its own, possibly years old, modified times.
        live = self._write_folder(folder / "live")
        year_ago = time.time() - 365 * 24 * 3600
        for path in (live / "320 - 10x10" / "0.jpg", live / "320 - 10x10", live):
            os.utime(path, (year_ago, year_ago))
        set_aside = folder / ".Other.trickplay.old"
        os.rename(live, set_aside)

        assert JellyfinTrickplayAdapter().sweep_stale_write_temps(folder) == []

        assert set_aside.is_dir()

    def test_a_write_still_going_after_an_hour_stays(self, folder, an_hour_later):
        in_use = self._write_folder(folder / ".Other.trickplay.staging")
        just_now = time.time() + 3600
        os.utime(in_use / "320 - 10x10" / "0.jpg", (just_now, just_now))

        assert JellyfinTrickplayAdapter().sweep_stale_write_temps(folder) == []

        assert in_use.is_dir()

    def test_look_alikes_and_links_stay(self, folder, tmp_path, an_hour_later):
        for name in (
            "Foo.trickplay.staging",
            ".Foo.staging",
            ".Foo.trickplay.old2",
            ".trickplay.old",
            ".Foo.trickplay",
        ):
            self._write_folder(folder / name)
        (folder / ".File.trickplay.staging").write_bytes(b"user")
        elsewhere = self._write_folder(tmp_path / "elsewhere")
        (folder / ".Link.trickplay.old").symlink_to(elsewhere, target_is_directory=True)
        before = sorted(p.name for p in folder.iterdir())

        assert JellyfinTrickplayAdapter().sweep_stale_write_temps(folder) == []

        assert sorted(p.name for p in folder.iterdir()) == before
        assert (elsewhere / "320 - 10x10" / "0.jpg").exists()

    def test_the_folder_clean_up_reaches_them(self, folder, an_hour_later, mock_config):
        from media_preview_generator.processing.multi_server import cleanup_orphaned_outputs
        from media_preview_generator.servers.base import ServerConfig, ServerType

        leftover = self._write_folder(folder / ".Gone.trickplay.staging")
        registry = MagicMock()
        registry.configs.return_value = [
            ServerConfig(id="jf", type=ServerType.JELLYFIN, name="jf", enabled=True, url="http://x", auth={}, output={})
        ]

        removed = cleanup_orphaned_outputs(
            str(folder / "Foo.mkv"), deleted_paths=None, registry=registry, config=mock_config
        )

        assert removed == [leftover]
        assert not leftover.exists()

    def test_an_off_media_publish_clears_its_neighbours_in_jellyfins_folder(self, folder, tmp_path, an_hour_later):
        """No media folder clean-up reaches Jellyfin's data folder, so the publish sweeps the one it writes into."""
        _populate_frames(tmp_path / "frames", count=2)
        adapter = JellyfinTrickplayAdapter(save_with_media=False, jellyfin_config_folder=str(tmp_path / "jc"))
        bundle = _make_bundle(str(folder / "Foo.mkv"), tmp_path / "frames", frame_count=2)
        sheet0 = adapter.compute_output_paths(bundle, None, item_id=_GUID)[0]
        shard = sheet0.parent.parent.parent
        neighbour = "a1ffffff" + _GUID[8:]
        for name in (f".{neighbour}.staging", f".{neighbour}.old", ".notes.old", f"{neighbour}.old"):
            self._write_folder(shard / name)

        adapter.publish(bundle, [sheet0])

        assert sorted(p.name for p in shard.iterdir()) == sorted([_GUID, ".notes.old", f"{neighbour}.old"])


class TestTileWidthMatchesTheRegisteredWidth:
    """Jellyfin steps through a sheet by the width in the folder name, so every tile must be exactly that wide."""

    @pytest.mark.parametrize(
        ("width", "frame_size", "tile_size"),
        [
            (320, (320, 180), (320, 180)),  # 16:9: already the right width
            (320, (300, 240), (320, 256)),  # PAL DVD (720x576), scaled to fit a 320x240 box
            (320, (135, 240), (320, 569)),  # portrait
            (480, (320, 180), (480, 270)),  # a configured width the frames were not made at
        ],
        ids=["16x9", "pal-dvd", "portrait", "wider-setting"],
    )
    def test_tiles_take_the_configured_width_whatever_the_frame_shape(self, tmp_path, width, frame_size, tile_size):
        frame_dir = tmp_path / "frames"
        frame_dir.mkdir()
        for name, colour in (("00000.jpg", (200, 0, 0)), ("00001.jpg", (0, 0, 200))):
            Image.new("RGB", frame_size, colour).save(frame_dir / name, "JPEG", quality=95)
        media_file = tmp_path / "Foo.mkv"
        media_file.write_bytes(b"")
        adapter = JellyfinTrickplayAdapter(width=width)
        bundle = _make_bundle(str(media_file), frame_dir, frame_count=2)
        sheet0 = adapter.compute_output_paths(bundle, None, item_id=None)[0]

        adapter.publish(bundle, [sheet0])

        assert sheet0.parent.name == f"{width} - 10x10"
        tile_w, tile_h = tile_size
        with Image.open(sheet0) as sheet:
            assert sheet.size == (tile_w * 10, tile_h * 10)
            # The player cuts column n at n * width: the last pixels of each column belong to its own thumbnail.
            red, _, blue = sheet.getpixel((tile_w - 8, tile_h // 2))
            assert red > 150 and blue < 50
            red, _, blue = sheet.getpixel((tile_w * 2 - 8, tile_h // 2))
            assert blue > 150 and red < 50


# A real Jellyfin item GUID (dashed, lowercase "D" form == item.Id.ToString("D")).
_GUID = "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
_GUID_DASHLESS = "a1b2c3d4e5f64a7b8c9d0e1f2a3b4c5d"


class TestOffMediaNeedsServerMetadata:
    """Off-media tiles are keyed by the Jellyfin item GUID, so the adapter
    must resolve the GUID before it can compute its path — the same
    contract Plex uses (slow-backoff retry until indexed). Media-adjacent
    mode stays item-id-optional."""

    def test_off_media_needs_server_metadata_true(self):
        adapter = JellyfinTrickplayAdapter(save_with_media=False, jellyfin_config_folder="/jc")
        assert adapter.needs_server_metadata() is True

    def test_media_adjacent_needs_server_metadata_false(self):
        # Regression: the default (media-adjacent) contract is unchanged.
        assert JellyfinTrickplayAdapter().needs_server_metadata() is False
        assert JellyfinTrickplayAdapter(save_with_media=True).needs_server_metadata() is False


class TestOffMediaComputeOutputPaths:
    def test_off_media_path_uses_config_dir_guid_layout(self, tmp_path):
        """Off-media sheet-0 must match Jellyfin's
        ``GetTrickplayDirectory(item, saveWithMedia=false)`` —
        ``<TrickplayPath>/<id[:2]>/<id>/<width> - <tileW>x<tileH>`` —
        verified against release-10.11.z PathManager.cs#L79."""
        adapter = JellyfinTrickplayAdapter(width=320, save_with_media=False, jellyfin_config_folder="/jellyfin-config")
        bundle = _make_bundle("/m/Foo (2024)/Foo (2024).mkv", tmp_path, frame_count=0)

        paths = adapter.compute_output_paths(bundle, server=None, item_id=_GUID)

        assert paths == [
            Path("/jellyfin-config/data/trickplay/a1/a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d/320 - 10x10/0.jpg")
        ]

    def test_off_media_normalizes_dashless_guid(self, tmp_path):
        """Jellyfin's REST API returns dashless 32-hex ids, but the on-disk
        shard uses the dashed ``"D"`` form (``item.Id.ToString("D")``). The
        adapter must normalise so the path matches what Jellyfin reads."""
        adapter = JellyfinTrickplayAdapter(width=320, save_with_media=False, jellyfin_config_folder="/jc")
        bundle = _make_bundle("/m/Foo.mkv", tmp_path, frame_count=0)

        paths = adapter.compute_output_paths(bundle, server=None, item_id=_GUID_DASHLESS)

        assert paths == [Path(f"/jc/data/trickplay/a1/{_GUID}/320 - 10x10/0.jpg")]

    def test_off_media_prefers_server_reported_trickplay_root(self, tmp_path):
        """If the plugin's Ping reported a different config-relative trickplay
        root (future Jellyfin path move), the adapter follows it instead of
        the built-in ``data/trickplay`` default."""
        adapter = JellyfinTrickplayAdapter(width=320, save_with_media=False, jellyfin_config_folder="/jc")
        server = types.SimpleNamespace(offmedia_trickplay_root="cache/trickplay")
        bundle = _make_bundle("/m/Foo.mkv", tmp_path, frame_count=0)

        paths = adapter.compute_output_paths(bundle, server=server, item_id=_GUID)

        assert paths == [Path(f"/jc/cache/trickplay/a1/{_GUID}/320 - 10x10/0.jpg")]

    @pytest.mark.parametrize("reported", ["data\\trickplay", "data/trickplay/", "data//trickplay", " data/trickplay "])
    def test_off_media_reads_the_reported_root_as_a_relative_path(self, tmp_path, reported):
        """A Jellyfin on Windows reports ``data\\trickplay``. Taken as written, that is one oddly named folder here."""
        adapter = JellyfinTrickplayAdapter(width=320, save_with_media=False, jellyfin_config_folder="/jc")
        server = types.SimpleNamespace(offmedia_trickplay_root=reported)
        bundle = _make_bundle("/m/Foo.mkv", tmp_path, frame_count=0)

        paths = adapter.compute_output_paths(bundle, server=server, item_id=_GUID)

        assert paths == [Path(f"/jc/data/trickplay/a1/{_GUID}/320 - 10x10/0.jpg")]

    @pytest.mark.parametrize(
        "reported",
        ["../x", "a/../../x", "..\\x", "/abs/trickplay", "D:\\trickplay", "D:trickplay", "\\\\nas\\share", "."],
    )
    def test_off_media_refuses_a_reported_root_outside_the_config_folder(self, tmp_path, reported):
        adapter = JellyfinTrickplayAdapter(width=320, save_with_media=False, jellyfin_config_folder="/jc")
        server = types.SimpleNamespace(offmedia_trickplay_root=reported)
        bundle = _make_bundle("/m/Foo.mkv", tmp_path, frame_count=0)

        with pytest.raises(ValueError, match="trickplay folder") as excinfo:
            adapter.compute_output_paths(bundle, server=server, item_id=_GUID)

        assert repr(reported) in str(excinfo.value)

    def test_off_media_missing_item_id_raises(self, tmp_path):
        """No GUID → no off-media path. Raising lets the dispatcher route the
        item into the not-in-library retry queue (Mode 1), exactly like Plex."""
        adapter = JellyfinTrickplayAdapter(save_with_media=False, jellyfin_config_folder="/jc")
        bundle = _make_bundle("/m/Foo.mkv", tmp_path, frame_count=0)
        with pytest.raises(ValueError):
            adapter.compute_output_paths(bundle, server=None, item_id=None)

    def test_off_media_missing_config_folder_raises(self, tmp_path):
        """Off-media with no config folder configured is a misconfiguration —
        fail loudly rather than write tiles to a bogus relative path."""
        adapter = JellyfinTrickplayAdapter(save_with_media=False, jellyfin_config_folder=None)
        bundle = _make_bundle("/m/Foo.mkv", tmp_path, frame_count=0)
        with pytest.raises(ValueError):
            adapter.compute_output_paths(bundle, server=None, item_id=_GUID)

    def test_media_adjacent_path_unchanged(self, tmp_path):
        """Regression: with save_with_media (default) the path is still the
        media-adjacent layout and item_id is ignored."""
        adapter = JellyfinTrickplayAdapter(width=320, jellyfin_config_folder="/jc")
        bundle = _make_bundle("/m/Foo.mkv", tmp_path, frame_count=0)
        paths = adapter.compute_output_paths(bundle, server=None, item_id=None)
        assert paths == [Path("/m/Foo.trickplay/320 - 10x10/0.jpg")]


class TestOffMediaPublish:
    def test_off_media_publish_writes_to_config_dir_not_media(self, tmp_path):
        """End-to-end: tiles land in the Jellyfin config dir, the media
        directory is never written to (the whole point — clean media drive,
        works with a read-only media mount)."""
        frame_dir = tmp_path / "frames"
        _populate_frames(frame_dir, count=12)

        media_dir = tmp_path / "Movies" / "Test (2024)"
        media_dir.mkdir(parents=True)
        media_file = media_dir / "Test (2024).mkv"
        media_file.write_bytes(b"")

        config_dir = tmp_path / "jellyfin-config"
        config_dir.mkdir()

        adapter = JellyfinTrickplayAdapter(width=320, save_with_media=False, jellyfin_config_folder=str(config_dir))
        bundle = _make_bundle(str(media_file), frame_dir, frame_count=12)
        sheet0 = adapter.compute_output_paths(bundle, server=None, item_id=_GUID)[0]

        adapter.publish(bundle, [sheet0], item_id=_GUID)

        expected_dir = config_dir / "data" / "trickplay" / "a1" / _GUID / "320 - 10x10"
        sheets = sorted(expected_dir.glob("*.jpg"))
        assert [p.name for p in sheets] == ["0.jpg"]
        # Media dir holds only the media file — no .trickplay was written there.
        assert {p.name for p in media_dir.iterdir()} == {"Test (2024).mkv"}


class TestConfigFolderCheck:
    """Setup Health and the settings field judge the root the same way the publisher does."""

    @pytest.fixture
    def config_dir(self, tmp_path) -> str:
        (tmp_path / "jc" / "data").mkdir(parents=True)
        return str(tmp_path / "jc")

    @pytest.mark.parametrize("root", ["data/trickplay", "data\\trickplay", ""])
    def test_accepts_the_folder_holding_the_root(self, config_dir, root):
        assert looks_like_jellyfin_config_dir(config_dir, root)
        assert jellyfin_config_data_marker(root) == "data"

    @pytest.mark.parametrize("root", ["../x", "a/../../x", "D:\\x", "/abs"])
    def test_refuses_a_root_the_publisher_refuses(self, config_dir, root):
        assert not looks_like_jellyfin_config_dir(config_dir, root)
        assert jellyfin_config_data_marker(root) == "data"  # only names the folder in the message


class TestMultiServerFanout:
    """Multi-server: one extraction (one shared frame_dir) fans out to every
    owning server's adapter, each writing its own format/location with no
    interference. Proves a media-adjacent Jellyfin and an off-media Jellyfin
    can coexist for the same file. Adapters are built via the real
    ``_adapter_for_server`` config->adapter wiring."""

    def test_one_frame_dir_to_media_adjacent_offmedia_and_emby(self, tmp_path):
        from media_preview_generator.processing.multi_server import _adapter_for_server
        from media_preview_generator.servers.base import ServerConfig, ServerType

        frame_dir = tmp_path / "frames"
        _populate_frames(frame_dir, count=12)

        media_dir = tmp_path / "media" / "Foo (2024)"
        media_dir.mkdir(parents=True)
        media_file = media_dir / "Foo (2024).mkv"
        media_file.write_bytes(b"")
        config_dir = tmp_path / "jellyfin-config"

        def cfg(sid, output):
            return ServerConfig(
                id=sid,
                type=ServerType.JELLYFIN if "jf" in sid else ServerType.EMBY,
                name=sid,
                enabled=True,
                url="x",
                auth={},
                output=output,
            )

        jf_adjacent = _adapter_for_server(cfg("jf-adj", {"width": 320}))
        jf_offmedia = _adapter_for_server(
            cfg("jf-off", {"width": 320, "save_with_media": False, "jellyfin_config_folder": str(config_dir)})
        )
        emby = _adapter_for_server(cfg("emby", {"width": 320}))

        # One shared frame_dir feeds every adapter (the extract-once contract).
        bundle = _make_bundle(str(media_file), frame_dir, frame_count=12)
        outs = {}
        for tag, ad, item in [("jf_adj", jf_adjacent, None), ("jf_off", jf_offmedia, _GUID), ("emby", emby, None)]:
            paths = ad.compute_output_paths(bundle, server=None, item_id=item)
            ad.publish(bundle, paths, item_id=item)
            outs[tag] = paths[0]

        # Three distinct outputs, all written, off-media isolated to the config dir.
        assert outs["jf_adj"].exists() and str(outs["jf_adj"]).startswith(str(media_dir))
        assert outs["jf_off"].exists() and str(config_dir) in str(outs["jf_off"])
        assert outs["emby"].exists() and str(outs["emby"]).startswith(str(media_dir))
        assert len({str(p) for p in outs.values()}) == 3
        # Off-media did NOT pollute the media dir: it holds EXACTLY the media file
        # + the two media-adjacent artifacts, nothing GUID-keyed. Asserting the
        # exact set (not just "contains") catches a stray off-media write here.
        media_names = {p.name for p in media_dir.iterdir()}
        assert media_names == {"Foo (2024).mkv", "Foo (2024).trickplay", "Foo (2024)-320-10.bif"}, media_names


class TestPublishWriteDenied:
    """A folder Jellyfin trickplay can't be written to must log an actionable hint.

    The first write is the staging-folder ``mkdir``. The advice depends on the
    layout: the default layout writes beside the video (media mount must be
    read-write, or switch to off-media), off-media writes into Jellyfin's
    config folder. Matrix: layout (media-adjacent, off-media) × errno
    (EACCES, EROFS), plus an unrelated errno that gets neither hint.
    """

    def _publish_with_mkdir_error(
        self, tmp_path, monkeypatch, *, err_no: int, off_media: bool
    ) -> tuple[OSError, list[str]]:
        frame_dir = tmp_path / "frames"
        _populate_frames(frame_dir, count=3)
        media_dir = tmp_path / "Movies" / "Test (2024)"
        media_dir.mkdir(parents=True)
        media_file = media_dir / "Test (2024).mkv"
        media_file.write_bytes(b"")

        if off_media:
            config_dir = tmp_path / "jellyfin-config"
            config_dir.mkdir()
            adapter = JellyfinTrickplayAdapter(save_with_media=False, jellyfin_config_folder=str(config_dir))
        else:
            adapter = JellyfinTrickplayAdapter()
        bundle = _make_bundle(str(media_file), frame_dir, frame_count=3)
        sheet0 = adapter.compute_output_paths(bundle, server=None, item_id=_GUID)[0]

        real_mkdir = os.mkdir

        def fake_mkdir(path, *args, **kwargs):
            if ".staging" in str(path):
                raise OSError(err_no, os.strerror(err_no), str(path))
            return real_mkdir(path, *args, **kwargs)

        monkeypatch.setattr(os, "mkdir", fake_mkdir)
        messages: list[str] = []
        sink_id = logger.add(lambda msg: messages.append(str(msg)), level="ERROR", format="{message}")
        try:
            with pytest.raises(OSError) as excinfo:
                adapter.publish(bundle, [sheet0], item_id=_GUID)
        finally:
            logger.remove(sink_id)
        return excinfo.value, messages

    def test_suggests_read_write_or_off_media_when_media_mount_is_read_only(self, tmp_path, monkeypatch):
        exc, messages = self._publish_with_mkdir_error(tmp_path, monkeypatch, err_no=errno.EROFS, off_media=False)

        assert exc.errno == errno.EROFS
        assert len(messages) == 1, messages
        assert "media folder is mounted read-only" in messages[0]
        assert "read-write" in messages[0]
        assert "Store trickplay off the media drive" in messages[0]

    def test_logs_permission_hint_when_media_folder_is_not_writable(self, tmp_path, monkeypatch):
        exc, messages = self._publish_with_mkdir_error(tmp_path, monkeypatch, err_no=errno.EACCES, off_media=False)

        assert exc.errno == errno.EACCES
        assert len(messages) == 1, messages
        assert "permission denied" in messages[0]
        assert "media" in messages[0]
        assert "read-write" in messages[0]

    def test_names_config_folder_when_off_media_mount_is_read_only(self, tmp_path, monkeypatch):
        exc, messages = self._publish_with_mkdir_error(tmp_path, monkeypatch, err_no=errno.EROFS, off_media=True)

        assert exc.errno == errno.EROFS
        assert len(messages) == 1, messages
        assert "Jellyfin config folder is mounted read-only" in messages[0]
        assert "read-write" in messages[0]
        assert "media folder" not in messages[0]

    def test_names_config_folder_when_off_media_folder_is_not_writable(self, tmp_path, monkeypatch):
        exc, messages = self._publish_with_mkdir_error(tmp_path, monkeypatch, err_no=errno.EACCES, off_media=True)

        assert exc.errno == errno.EACCES
        assert len(messages) == 1, messages
        assert "permission denied" in messages[0]
        assert "Jellyfin config folder" in messages[0]
        assert "media file" not in messages[0]

    @pytest.mark.parametrize("off_media", [False, True])
    def test_logs_no_mount_hint_when_error_is_unrelated(self, tmp_path, monkeypatch, off_media: bool):
        exc, messages = self._publish_with_mkdir_error(tmp_path, monkeypatch, err_no=errno.ENOSPC, off_media=off_media)

        assert exc.errno == errno.ENOSPC
        assert messages == []
