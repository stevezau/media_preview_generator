"""The retry chip's ⓘ shows the shared retry text plus a paragraph for each server type that is waiting."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
TPL_FILE = REPO_ROOT / "media_preview_generator" / "web" / "templates" / "_shared_info_templates.html"
APP_JS = REPO_ROOT / "media_preview_generator" / "web" / "static" / "js" / "app.js"
SERVER_NAMES = ("Plex", "Emby", "Jellyfin")


def _pick(job: dict | None) -> list[str]:
    """Run the real ``_pickRetryInfoTpl`` under node and return the template ids it names."""
    source = APP_JS.read_text()
    start = source.index("function _pickRetryInfoTpl(")
    function_source = source[start : source.index("\n}\n", start) + 3]
    snippet = f"{function_source}\nconsole.log(_pickRetryInfoTpl({json.dumps(job)}));"
    result = subprocess.run(
        [shutil.which("node"), "-e", snippet], capture_output=True, text=True, timeout=10, check=True
    )
    return result.stdout.split()


def _template_text(template_id: str) -> str:
    match = re.search(rf'<template id="{template_id}">(.*?)</template>', TPL_FILE.read_text(), re.DOTALL)
    assert match, f"the ⓘ would open nothing: no template {template_id}"
    return match.group(1)


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
@pytest.mark.parametrize(
    ("job", "named"),
    [
        ({"waiting_server_types": ["plex"]}, ["Plex"]),
        ({"waiting_server_types": ["emby"], "server_type": "jellyfin"}, ["Emby"]),
        ({"waiting_server_types": ["jellyfin"]}, ["Jellyfin"]),
        ({"waiting_server_types": ["jellyfin", "plex"]}, ["Plex", "Jellyfin"]),
        ({"waiting_server_types": [], "server_type": "emby"}, []),
        ({"waiting_server_types": ["kodi"]}, []),
        ({}, []),
        (None, []),
    ],
)
def test_retry_info_names_only_the_waiting_server_types(job: dict | None, named: list[str]) -> None:
    ids = _pick(job)
    text = "".join(_template_text(template_id) for template_id in ids)

    assert ids[0] == "infoRetryChainTpl"
    assert {name for name in SERVER_NAMES if name in text} == set(named)


def test_shared_retry_text_names_no_server_and_claims_no_preview_on_disk() -> None:
    text = _template_text("infoRetryChainTpl")

    assert not [name for name in SERVER_NAMES if name in text]
    assert "on disk yet" in text
    assert "previews are on disk" not in text
