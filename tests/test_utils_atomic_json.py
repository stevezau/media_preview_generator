"""``atomic_json_save`` puts the new file's bytes on disk before it takes the old file's place."""

from __future__ import annotations

import json
import os
from unittest.mock import patch

from media_preview_generator.utils import atomic_json_save


class TestAtomicJsonSaveFsyncs:
    def test_file_is_fsynced_before_replace(self, tmp_path):
        target = tmp_path / "settings.json"
        calls: list[str] = []
        real_fsync, real_replace = os.fsync, os.replace

        def spy_fsync(fd):
            calls.append("fsync")
            return real_fsync(fd)

        def spy_replace(src, dst):
            calls.append("replace")
            return real_replace(src, dst)

        with patch("os.fsync", side_effect=spy_fsync), patch("os.replace", side_effect=spy_replace):
            atomic_json_save(str(target), {"a": 1})

        assert calls.index("fsync") < calls.index("replace")
        assert json.loads(target.read_text()) == {"a": 1}
