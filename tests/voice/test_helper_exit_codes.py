"""The helper's exit code tells an ffmpeg that failed on the file from one that was killed or couldn't run."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from media_preview_generator.voice import detector, helper


@pytest.mark.parametrize(
    ("ending", "expected"),
    [
        ("exit 1", helper.EXIT_FFMPEG),
        ("exit 126", helper.EXIT_FFMPEG_NOT_RUN),
        ("exit 127", helper.EXIT_FFMPEG_NOT_RUN),
        ("kill -9 $$", helper.EXIT_FFMPEG_NOT_RUN),
    ],
    ids=["failed-on-the-file", "not-executable", "not-found", "killed"],
)
def test_the_exit_code_says_whether_ffmpeg_failed_on_the_file(tmp_path, monkeypatch, ending, expected):
    ffmpeg = tmp_path / "ffmpeg"
    ffmpeg.write_text(f"#!/bin/sh\n{ending}\n")
    ffmpeg.chmod(0o755)
    monkeypatch.setattr(detector, "load_session", lambda path=None: MagicMock())

    code = helper.main(["--ffmpeg", str(ffmpeg), "--path", "/m/x.mkv", "--index", "1", "--seconds", "5"])

    assert code == expected
