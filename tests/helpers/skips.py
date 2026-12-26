"""Skip marks several test files share."""

import os
import shutil

import pytest

# For a test that fails as root and still means something on Windows.
not_root = pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root bypasses file permissions")

# For tests that rely on chmod denying access: root ignores it, and Windows has no such permissions.
posix_not_root = pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs a POSIX user who isn't root"
)

needs_ffmpeg = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg and ffprobe aren't on PATH"
)
