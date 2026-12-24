"""The gunicorn entry point: a start the app refuses ends in one plain line, not a traceback."""

import json
import os
import subprocess
import sys


def test_settings_from_a_newer_version_log_one_line_and_exit_with_the_boot_error_code(tmp_path):
    settings = tmp_path / "settings.json"
    written_by_the_newer_version = json.dumps({"_schema_version": 9999, "_env_migrated": True})
    settings.write_text(written_by_the_newer_version)
    copy = tmp_path / "settings.json.pre-v25.bak"
    copy.write_text("{}")

    result = subprocess.run(
        [sys.executable, "-c", "import media_preview_generator.web.wsgi"],
        env={**os.environ, "CONFIG_DIR": str(tmp_path), "AUTH_METHOD": "internal"},
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 3, result.stderr
    assert "Couldn't start: Your settings file is newer than this app (schema v9999" in result.stderr
    assert str(copy) in result.stderr
    assert "Traceback" not in result.stderr
    assert settings.read_text() == written_by_the_newer_version
