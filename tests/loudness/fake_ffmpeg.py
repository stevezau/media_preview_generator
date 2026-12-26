"""Stand-ins for the ffmpeg that ``loudness.analyze`` runs: a finished process, or a real shell script."""

from __future__ import annotations

import io
from pathlib import Path
from unittest.mock import MagicMock


def fake_proc(returncode: int, stderr: bytes) -> MagicMock:
    """A ``Popen`` result that has already exited."""
    proc = MagicMock(returncode=returncode)
    proc.stdout = io.BytesIO(b"")
    proc.stderr = io.BytesIO(stderr)
    return proc


def fake_ffmpeg(folder: Path, body: str) -> str:
    """An executable ``folder/ffmpeg`` running ``body`` under ``/bin/sh``; returns its path."""
    script = folder / "ffmpeg"
    script.write_text("#!/bin/sh\n" + body + "\n")
    script.chmod(0o755)
    return str(script)
