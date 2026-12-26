"""Stand-ins and server setups for tests that run ``process_canonical_path`` on one file."""

from __future__ import annotations

import os
from pathlib import Path

from media_preview_generator.servers import (
    Library,
    ServerRegistry,
    ServerType,
)
from tests.helpers.generate_images import generate_images_result
from tests.helpers.multi_server import populate_frames as _populate_frames
from tests.helpers.multi_server import server_config as _server_config


def _fake_extract(frames: int = 3):
    """A ``generate_images`` stand-in that leaves ``frames`` JPGs in the output folder."""

    def generate(video_file, output_folder, *args, **kwargs):
        _populate_frames(output_folder, count=frames)
        return generate_images_result(frames)

    return generate


def _video(path: Path, *, mtime: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"video")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _emby_registry(
    library_root: Path,
    *,
    kind: str | None = None,
    path_mappings: list[dict] | None = None,
    remote_root: str | None = None,
):
    cfg = _server_config(
        server_id="emby-1",
        server_type=ServerType.EMBY,
        libraries=[Library(id="1", name="Library", remote_paths=(remote_root or str(library_root),), enabled=True)],
    )
    cfg["libraries"][0]["kind"] = kind
    if path_mappings:
        cfg["path_mappings"] = path_mappings
    return ServerRegistry.from_settings([cfg])
