"""Every public URL points at mediapreviewgenerator.dev, apart from the few that must name the old host.

The github.io project URLs 301 to the custom domain, so a stale one still works, but through a
redirect that costs a round trip, splits search signals, and would break outright if the custom
domain were ever removed. Each allowed exception says why it needs the old host. The site URL and the Jellyfin
manifest URLs are checked in test_build_jellyfin_manifest.py.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

pytestmark = [pytest.mark.tooling, pytest.mark.docs]

REPO_ROOT = Path(__file__).resolve().parent.parent
OLD_HOST = "stevezau.github.io/media_preview_generator"
# The app's docs links open the site; a docs file on GitHub is a second copy without its search and navigation.
DOCS_ON_GITHUB = re.compile(r"github\.com/stevezau/media_preview_generator/blob/[^/\s]+/docs/")
ALLOWED = {
    "media_preview_generator/servers/jellyfin_plugin.py": "LEGACY_PLUGIN_REPO_URLS recognises installs made before the move",
    "tests/servers/test_jellyfin_plugin.py": "tests that recognition",
    "tests/test_site_urls.py": "this file",
}


def _tracked_texts(*paths: str) -> Iterator[tuple[str, str]]:
    """Every tracked text file under ``paths`` (the whole repo without any), with its content."""
    if shutil.which("git") is None or not (REPO_ROOT / ".git").exists():
        pytest.skip("needs a git checkout to list tracked files")
    tracked = subprocess.run(
        ["git", "ls-files", *paths], cwd=REPO_ROOT, capture_output=True, text=True, check=True
    ).stdout.split("\n")
    for relative in filter(None, tracked):
        try:
            yield relative, (REPO_ROOT / relative).read_text(encoding="utf-8")
        except (UnicodeDecodeError, IsADirectoryError, FileNotFoundError):
            continue


def test_no_old_host_outside_the_allowlist() -> None:
    offenders = [name for name, text in _tracked_texts() if name not in ALLOWED and OLD_HOST in text]
    assert offenders == []


def test_the_app_links_to_the_docs_site_not_to_docs_files_on_github() -> None:
    offenders = [name for name, text in _tracked_texts("media_preview_generator") if DOCS_ON_GITHUB.search(text)]
    assert offenders == []
