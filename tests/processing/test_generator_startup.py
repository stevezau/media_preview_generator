"""The app and a worker node stop at startup, saying what to install, when the MediaInfo library is missing."""

from __future__ import annotations

import subprocess
import sys

import pytest
from loguru import logger

from media_preview_generator.processing import media_details
from media_preview_generator.processing.media_details import MediaInfo

# pymediainfo's own way of saying the library is missing: ``can_parse`` returns False, it never raises.
_IMPORT_WITHOUT_THE_LIBRARY = """
import pymediainfo
pymediainfo.MediaInfo.can_parse = classmethod(lambda cls, library_file=None: False)
import media_preview_generator.processing.generator
print("started")
"""


def test_importing_the_generator_ends_the_process():
    ran = subprocess.run(
        [sys.executable, "-c", _IMPORT_WITHOUT_THE_LIBRARY], capture_output=True, text=True, timeout=60, check=False
    )

    assert ran.returncode == 1, ran.stderr
    assert "started" not in ran.stdout
    assert "The MediaInfo library is missing" in ran.stderr


@pytest.mark.parametrize(
    ("platform", "step"),
    [
        ("darwin", "brew install media-info"),
        ("linux", "apt-get install mediainfo libmediainfo-dev"),
        ("win32", "https://mediaarea.net/en/MediaInfo/Download"),
    ],
)
def test_the_error_names_the_install_step_for_the_platform(monkeypatch, platform, step):
    monkeypatch.setattr(MediaInfo, "can_parse", lambda: False)
    monkeypatch.setattr(sys, "platform", platform)
    lines: list[str] = []
    sink = logger.add(lines.append, level="ERROR", format="{message}")
    try:
        with pytest.raises(SystemExit) as stopped:
            media_details._exit_without_mediainfo()
    finally:
        logger.remove(sink)

    assert stopped.value.code == 1
    (line,) = lines
    assert step in line


def test_a_library_that_loads_changes_nothing(monkeypatch):
    monkeypatch.setattr(MediaInfo, "can_parse", lambda: True)

    assert media_details._exit_without_mediainfo() is None
