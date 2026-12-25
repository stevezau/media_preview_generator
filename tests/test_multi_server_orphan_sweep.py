"""Which sidecars an orphan sweep keeps, and how a deleted path from Sonarr or Radarr is mapped to the local folder."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest
from loguru import logger

from media_preview_generator.processing.generator import clear_failures, failure_scope
from media_preview_generator.processing.preview_cleanup import cleanup_orphaned_outputs
from media_preview_generator.servers.base import Library, ServerConfig, ServerType


def _touch(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    return path


def _registry(
    types: list[ServerType], path_mappings: list[dict] | None = None, *, library: str | None = None
) -> MagicMock:
    configs = [
        ServerConfig(
            id=f"srv-{i}",
            type=t,
            name=f"{t.value}-{i}",
            enabled=True,
            url="http://localhost",
            auth={},
            output={},
            path_mappings=path_mappings or [],
            libraries=[Library(id="1", name="Library", remote_paths=(library,), enabled=True)] if library else [],
        )
        for i, t in enumerate(types)
    ]
    registry = MagicMock()
    registry.configs.return_value = configs
    return registry


class TestSweepKeepsUnlistedVideoFormats:
    def test_flv_sidecars_survive_while_true_orphan_is_removed(self, tmp_path):
        _touch(tmp_path / "a.mkv")
        _touch(tmp_path / "b.flv")
        flv_bif = _touch(tmp_path / "b-320-10.bif")
        flv_trickplay = tmp_path / "b.trickplay"
        flv_trickplay.mkdir()
        orphan = _touch(tmp_path / "gone-320-10.bif")
        _touch(tmp_path / "gone-320-10.bif.meta")

        removed = cleanup_orphaned_outputs(
            str(tmp_path / "a.mkv"),
            deleted_paths=None,
            registry=_registry([ServerType.EMBY, ServerType.JELLYFIN]),
        )

        assert flv_bif.exists()
        assert flv_trickplay.exists()
        assert not orphan.exists()
        assert orphan in removed

    @pytest.mark.parametrize("ext", [".iso", ".vob", ".3gp", ".strm", ".unknownvideo"])
    def test_any_non_sidecar_extension_counts_as_live_media(self, tmp_path, ext):
        _touch(tmp_path / "a.mkv")
        _touch(tmp_path / f"b{ext}")
        bif = _touch(tmp_path / "b-320-10.bif")

        cleanup_orphaned_outputs(str(tmp_path / "a.mkv"), deleted_paths=None, registry=_registry([ServerType.EMBY]))

        assert bif.exists()


class TestTargetedCleanupMapsArrPaths:
    def test_arr_path_is_mapped_to_local_folder(self, tmp_path):
        local = tmp_path / "local"
        # Another folder than the new file's, so only the targeted pass can reach it.
        old_trickplay = local / "old" / "Movie-OLD.trickplay"
        _touch(old_trickplay / "320 - 10x10" / "0.jpg.meta")
        new_file = _touch(local / "new" / "Movie-NEW.mkv")
        mappings = [{"remote_prefix": "/arr/media", "local_prefix": str(local)}]

        removed = cleanup_orphaned_outputs(
            str(new_file),
            deleted_paths=["/arr/media/old/Movie-OLD.mkv"],
            registry=_registry([ServerType.JELLYFIN], mappings, library="/arr/media"),
        )

        assert old_trickplay in removed
        assert not old_trickplay.exists()


@pytest.mark.parametrize("deleted", [False, True], ids=["sweep", "replaced-by-arr"])
class TestOnlyPreviewsWithThisAppsNoteAreDeleted:
    """A preview of a gone video without this app's note may be Emby's or Jellyfin's own: it stays."""

    @staticmethod
    def _clean(tmp_path: Path, deleted: bool) -> list[Path]:
        new_file = _touch(tmp_path / "new.mkv")
        return cleanup_orphaned_outputs(
            str(new_file),
            deleted_paths=[str(tmp_path / "gone.mkv")] if deleted else None,
            registry=_registry([ServerType.EMBY, ServerType.JELLYFIN], library=str(tmp_path)),
        )

    def test_this_apps_previews_go(self, tmp_path, deleted):
        bif = _touch(tmp_path / "gone-320-10.bif")
        note = _touch(tmp_path / "gone-320-10.bif.meta")
        trickplay = tmp_path / "gone.trickplay"
        _touch(trickplay / "320 - 10x10" / "0.jpg")
        _touch(trickplay / "320 - 10x10" / "0.jpg.meta")

        removed = self._clean(tmp_path, deleted)

        assert not bif.exists() and not note.exists() and not trickplay.exists()
        assert {bif, note, trickplay} <= set(removed)

    def test_others_stay_and_the_job_log_says_so_once(self, tmp_path, deleted, loguru_lines):
        bif = _touch(tmp_path / "gone-320-10.bif")
        their_sheet = _touch(tmp_path / "gone.trickplay" / "480 - 10x10" / "0.jpg")
        _touch(tmp_path / "gone.trickplay" / "320 - 10x10" / "0.jpg")
        _touch(tmp_path / "gone.trickplay" / "320 - 10x10" / "0.jpg.meta")

        with failure_scope("job-kept"):
            try:
                removed = self._clean(tmp_path, deleted)
                self._clean(tmp_path, deleted)
            finally:
                clear_failures()

        assert bif.exists() and their_sheet.exists()
        assert not (tmp_path / "gone.trickplay" / "320 - 10x10").exists()
        assert bif not in removed
        said = [line for line in loguru_lines if "no note from this app" in line]
        assert len(said) == 1


@pytest.fixture
def loguru_lines():
    lines: list[str] = []
    sink = logger.add(lines.append, level="INFO", format="{message}")
    yield lines
    logger.remove(sink)
