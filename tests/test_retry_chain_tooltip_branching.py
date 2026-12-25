"""The retry chip's ⓘ opens the template written for the job's server type."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
TPL_FILE = REPO_ROOT / "media_preview_generator" / "web" / "templates" / "_shared_info_templates.html"
APP_JS = REPO_ROOT / "media_preview_generator" / "web" / "static" / "js" / "app.js"


@pytest.fixture(scope="module")
def app_js() -> str:
    return APP_JS.read_text()


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
@pytest.mark.parametrize(
    ("job", "expected"),
    [
        ({"server_type": "plex"}, "infoRetryChainPlexTpl"),
        ({"server_type": "Plex"}, "infoRetryChainPlexTpl"),
        ({"server_type": "jellyfin"}, "infoRetryChainJellyfinTpl"),
        ({"server_type": "emby"}, "infoRetryChainJellyfinTpl"),
        ({}, "infoRetryChainJellyfinTpl"),
        (None, "infoRetryChainJellyfinTpl"),
    ],
)
def test_picker_chooses_the_template_for_the_job_server_type(app_js: str, job, expected: str):
    """Run the real ``_pickRetryInfoTpl`` under node: Plex gets its own copy, every other server the Jellyfin one."""
    start = app_js.index("function _pickRetryInfoTpl(")
    function_source = app_js[start : app_js.index("\n}\n", start) + 3]
    snippet = f"{function_source}\nconsole.log(_pickRetryInfoTpl({json.dumps(job)}));"

    result = subprocess.run(
        [shutil.which("node"), "-e", snippet], capture_output=True, text=True, timeout=10, check=True
    )

    assert result.stdout.strip() == expected
    assert f'<template id="{expected}">' in TPL_FILE.read_text(), "the ⓘ would open nothing"
