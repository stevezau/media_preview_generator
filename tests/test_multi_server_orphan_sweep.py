"""Which sidecars an orphan sweep keeps, and how a deleted path from Sonarr or Radarr is mapped to the local folder."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from media_preview_generator.processing.multi_server import cleanup_orphaned_outputs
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
    def test_flv_sidecars_survive_while_true_orphan_is_removed(self, tmp_path, mock_config):
        _touch(tmp_path / "a.mkv")
        _touch(tmp_path / "b.flv")
        flv_bif = _touch(tmp_path / "b-320-10.bif")
        flv_trickplay = tmp_path / "b.trickplay"
        flv_trickplay.mkdir()
        orphan = _touch(tmp_path / "gone-320-10.bif")

        removed = cleanup_orphaned_outputs(
            str(tmp_path / "a.mkv"),
            deleted_paths=None,
            registry=_registry([ServerType.EMBY, ServerType.JELLYFIN]),
            config=mock_config,
        )

        assert flv_bif.exists()
        assert flv_trickplay.exists()
        assert not orphan.exists()
        assert orphan in removed

    @pytest.mark.parametrize("ext", [".iso", ".vob", ".3gp", ".strm", ".unknownvideo"])
    def test_any_non_sidecar_extension_counts_as_live_media(self, tmp_path, mock_config, ext):
        _touch(tmp_path / "a.mkv")
        _touch(tmp_path / f"b{ext}")
        bif = _touch(tmp_path / "b-320-10.bif")

        cleanup_orphaned_outputs(
            str(tmp_path / "a.mkv"), deleted_paths=None, registry=_registry([ServerType.EMBY]), config=mock_config
        )

        assert bif.exists()


class TestTargetedCleanupMapsArrPaths:
    def test_arr_path_is_mapped_to_local_folder(self, tmp_path, mock_config):
        local = tmp_path / "local"
        # Another folder than the new file's, so only the targeted pass can reach it.
        old_trickplay = local / "old" / "Movie-OLD.trickplay"
        old_trickplay.mkdir(parents=True)
        new_file = _touch(local / "new" / "Movie-NEW.mkv")
        mappings = [{"remote_prefix": "/arr/media", "local_prefix": str(local)}]

        removed = cleanup_orphaned_outputs(
            str(new_file),
            deleted_paths=["/arr/media/old/Movie-OLD.mkv"],
            registry=_registry([ServerType.JELLYFIN], mappings, library="/arr/media"),
            config=mock_config,
        )

        assert old_trickplay in removed
        assert not old_trickplay.exists()
