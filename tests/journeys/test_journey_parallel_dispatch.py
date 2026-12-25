"""Two different files are extracted at the same time.

The frame cache takes one lock per file, so that two webhooks for the same file share an extraction. A lock shared by
all files, there or anywhere in the dispatch, would make every job wait for the one before it.
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image

from media_preview_generator.processing.multi_server import process_canonical_path
from media_preview_generator.processing.publish_results import MultiServerStatus
from media_preview_generator.servers.registry import ServerRegistry
from tests.helpers.generate_images import generate_images_result

pytestmark = pytest.mark.journey


def test_two_files_are_in_ffmpeg_at_the_same_time(tmp_path, mock_config):
    movies = tmp_path / "Movies"
    movies.mkdir()
    films = [movies / "First (2024).mkv", movies / "Second (2024).mkv"]
    for film in films:
        film.write_bytes(film.name.encode())
    registry = ServerRegistry.from_settings(
        [
            {
                "id": "emby-1",
                "type": "emby",
                "name": "Emby",
                "enabled": True,
                "url": "http://emby.invalid:8096",
                "auth": {"method": "api_key", "api_key": "k"},
                "libraries": [{"id": "1", "name": "Movies", "remote_paths": [str(movies)], "enabled": True}],
                "output": {"adapter": "emby_sidecar", "frame_interval": 10},
            }
        ]
    )
    # Passed only by two threads waiting together: one extraction held up behind the other breaks it after 10s.
    both_extracting = threading.Barrier(2, timeout=10)

    def extract_together(video_file, output_folder, *args, **kwargs):
        both_extracting.wait()
        Path(output_folder).mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (320, 180)).save(Path(output_folder) / "00000.jpg", "JPEG")
        return generate_images_result(1)

    def dispatch(film: Path):
        return process_canonical_path(canonical_path=str(film), registry=registry, config=mock_config)

    with (
        patch("media_preview_generator.processing.preview_publish.generate_images", side_effect=extract_together),
        patch("media_preview_generator.servers.emby.EmbyServer.trigger_refresh", return_value=None),
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        results = list(pool.map(dispatch, films))

    assert [r.status for r in results] == [MultiServerStatus.PUBLISHED] * 2, [r.message for r in results]
