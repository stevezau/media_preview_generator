"""Publishing one Jellyfin trickplay width leaves the other widths alone and no staging folder behind."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image

from media_preview_generator.output.base import BifBundle
from media_preview_generator.output.jellyfin_trickplay import JellyfinTrickplayAdapter


def _touch(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    return path


def _bundle(media: Path, frame_dir: Path, count: int) -> BifBundle:
    frame_dir.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        Image.new("RGB", (320, 180), (i, 0, 0)).save(frame_dir / f"{i:05d}.jpg")
    return BifBundle(
        canonical_path=str(media),
        frame_dir=frame_dir,
        bif_path=None,
        frame_interval=10,
        width=320,
        height=180,
        frame_count=count,
    )


class TestJellyfinPublishKeepsOtherResolutions:
    def test_sibling_resolution_dir_survives_republish(self, tmp_path):
        media = _touch(tmp_path / "Foo.mkv")
        sibling = tmp_path / "Foo.trickplay" / "640 - 10x10"
        sibling.mkdir(parents=True)
        (sibling / "0.jpg").write_bytes(b"keep")
        stale = tmp_path / "Foo.trickplay" / "320 - 10x10"
        stale.mkdir()
        (stale / "7.jpg").write_bytes(b"stale")

        adapter = JellyfinTrickplayAdapter(width=320)
        bundle = _bundle(media, tmp_path / "frames", 3)
        sheet0 = adapter.compute_output_paths(bundle, MagicMock(), item_id="x")[0]
        adapter.publish(bundle, [sheet0], item_id="x")

        assert (sibling / "0.jpg").read_bytes() == b"keep"
        assert sorted(p.name for p in stale.iterdir()) == ["0.jpg"]
        assert not any(p.name.startswith(".") for p in tmp_path.iterdir())

    def test_failed_pack_removes_staging_dir(self, tmp_path):
        media = _touch(tmp_path / "Foo.mkv")
        adapter = JellyfinTrickplayAdapter(width=320)
        bundle = _bundle(media, tmp_path / "frames", 3)
        sheet0 = adapter.compute_output_paths(bundle, MagicMock(), item_id="x")[0]

        with (
            patch(
                "media_preview_generator.output.jellyfin_trickplay._pack_sheets_into_dir", side_effect=OSError("full")
            ),
            pytest.raises(OSError),
        ):
            adapter.publish(bundle, [sheet0], item_id="x")

        assert not any(p.name.startswith(".") for p in tmp_path.iterdir())
