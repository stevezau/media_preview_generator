"""One list of video files: the folder picker, the node access check, the Inspector and its queue links use it."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from media_preview_generator.nodes.mappings import _sample_folders
from media_preview_generator.utils import VIDEO_EXTENSIONS

_APP_JS = Path(__file__).parent.parent / "media_preview_generator/web/static/js/app.js"


@pytest.mark.parametrize("extension", sorted(VIDEO_EXTENSIONS))
def test_the_node_access_check_samples_every_video_type(tmp_path, extension):
    video = tmp_path / f"film{extension.upper()}"
    video.write_bytes(b"video")
    (tmp_path / "film.nfo").write_bytes(b"text")

    (sampling,) = _sample_folders([str(tmp_path)], 30, limit=5)

    assert [found["path"] for found in sampling.found] == [str(video)]


def test_the_queue_links_to_the_inspector_for_the_same_video_types():
    """The page can't import the Python list, so the copy in app.js is compared with it here."""
    pattern = re.search(r"const _INSPECTABLE_FILE = /\\\.\(([a-z0-9|]+)\)\$/i;", _APP_JS.read_text(encoding="utf-8"))

    assert pattern, "app.js no longer declares _INSPECTABLE_FILE"
    assert {f".{extension}" for extension in pattern.group(1).split("|")} == VIDEO_EXTENSIONS
