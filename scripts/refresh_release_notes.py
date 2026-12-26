#!/usr/bin/env python3
"""Refresh ``media_preview_generator/release_notes.json`` from GitHub Releases.

Invoked by CI in the ``build`` job before ``docker build``; the generated
JSON is COPIED into the image by the existing Dockerfile and read at
runtime by the "What's new" popup — no live GitHub API call on user
dashboards. The file is gitignored: source of truth is the GitHub
Releases page, CI is the publisher.

Local invocation for offline dev:

    python3 scripts/refresh_release_notes.py

Authentication:
    Reads ``GITHUB_TOKEN`` from env when set (CI's built-in actions token
    is allowed 1,000 requests an hour per repository; anonymous callers
    share 60 an hour per IP, which shared runners use up). Falls back to
    anon when unset — fine for one-off local runs.

Failure mode:
    Returns non-zero on HTTPError/URLError so CI can decide whether to
    fail the build or fall through. The runtime already falls back to a
    live GitHub fetch when the bundle is missing, so a CI-side failure
    just degrades to the pre-bundle UX, never a crash.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_PATH = ROOT / "media_preview_generator" / "release_notes.json"

# Run from a checkout with nothing installed: the package is beside this folder and release_notes needs no third party.
sys.path.insert(0, str(ROOT))

from media_preview_generator.web import release_notes  # noqa: E402


def fetch_releases() -> list[dict]:
    url = f"{release_notes.RELEASES_URL}?per_page={release_notes.PAGE_SIZE}"
    headers = {
        "User-Agent": "media-preview-generator-release-notes-refresh",
        "Accept": "application/vnd.github+json",
    }
    token = (os.environ.get("GITHUB_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    # URL is built from two constants in release_notes: no
    # user input, no file:/ or arbitrary scheme exposure. nosec is
    # appropriate; stdlib is used deliberately so this script runs
    # without the project venv during release prep.
    with urllib.request.urlopen(req, timeout=30) as resp:  # nosec B310
        return json.load(resp)


def main() -> int:
    try:
        raw = fetch_releases()
    except urllib.error.HTTPError as e:
        print(f"GitHub API returned {e.code}: {e.reason}", file=sys.stderr)
        return 1
    except urllib.error.URLError as e:
        print(f"Network error fetching releases: {e.reason}", file=sys.stderr)
        return 1
    entries = release_notes.app_releases(raw)
    OUT_PATH.write_text(json.dumps(entries, indent=2) + "\n")
    print(f"Wrote {len(entries)} release(s) to {OUT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
