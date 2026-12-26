"""The e2e suite's reset routes, which wipe the app's state without a sign-in, exist only for ``MPG_TEST_RESET=1``."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from media_preview_generator.web.routes import reset_routes_enabled

REPO_ROOT = Path(__file__).resolve().parents[2]
LIST_RESET_ROUTES = """
from flask import Flask
from media_preview_generator.web.routes import api
app = Flask("gate")
app.register_blueprint(api)
print(sorted(rule.rule for rule in app.url_map.iter_rules() if "__test" in rule.rule))
"""


@pytest.mark.parametrize(
    ("value", "enabled"), [("1", True), ("0", False), ("false", False), ("true", False), ("", False), (None, False)]
)
def test_only_the_value_1_enables_the_reset_routes(monkeypatch, value, enabled):
    if value is None:
        monkeypatch.delenv("MPG_TEST_RESET", raising=False)
    else:
        monkeypatch.setenv("MPG_TEST_RESET", value)

    assert reset_routes_enabled() is enabled


@pytest.mark.parametrize(("value", "routes"), [("1", ["/api/__test/reset", "/api/__test/version-cache"]), ("0", [])])
def test_the_routes_are_registered_only_when_enabled(tmp_path, value, routes):
    # A new process: this one has imported the package already, and the routes register on import.
    result = subprocess.run(
        [sys.executable, "-c", LIST_RESET_ROUTES],
        env={**os.environ, "MPG_TEST_RESET": value, "CONFIG_DIR": str(tmp_path)},
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[-1] == str(routes)
