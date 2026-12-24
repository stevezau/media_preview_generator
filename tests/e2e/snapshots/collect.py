#!/usr/bin/env python3
"""Snapshot collector — drops PNGs of every key surface for PR review.

Usage:
    python tests/e2e/snapshots/collect.py --out /tmp/preview-shots/

Boots the app in a temp config dir, captures dashboard / servers /
settings / etc. in both light + dark themes at desktop + mobile
viewports, and writes them to ``--out`` for the reviewer to attach
to a PR description.

This is the helper for the manual visual-regression review on each
PR. It deliberately does NOT do pixel diffing — reviewer eyeballs
the captured snapshots; image-diffing was rejected as too noisy.

Requires: ``playwright install chromium`` (one-time setup).
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

# Run as a script, only this folder is on the import path; the app harness lives under the repo root.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from tests.e2e.app_harness import complete_setup, login_cookie, running_app

# Surfaces to capture. Path is relative to app_url; name becomes the file.
SURFACES: list[tuple[str, str]] = [
    ("/", "dashboard"),
    ("/servers", "servers"),
    ("/settings", "settings"),
    ("/automation", "automation"),
    ("/logs", "logs"),
    ("/login", "login"),
    ("/bif-viewer", "bif_viewer"),
]

VIEWPORTS: list[tuple[str, dict[str, int]]] = [
    ("desktop", {"width": 1280, "height": 720}),
    ("mobile", {"width": 390, "height": 844}),  # iPhone 14 Pro size
]

THEMES = ["light", "dark"]
TOKEN = "snapshot-collector-token"


def collect(out_dir: Path) -> int:
    """Capture every surface, theme and viewport into ``out_dir``. Returns 1 when any page was skipped, else 0."""
    out_dir.mkdir(parents=True, exist_ok=True)
    written = 0
    skipped = 0
    with tempfile.TemporaryDirectory(prefix="snapshot_collector_") as work_dir:
        config_dir = Path(work_dir) / "config"
        config_dir.mkdir()
        print(f"[collect] booting the app (config={config_dir})", file=sys.stderr)
        with running_app(config_dir, TOKEN) as app_url, sync_playwright() as p:
            complete_setup(app_url, TOKEN)
            cookie = login_cookie(app_url, TOKEN)
            browser = p.chromium.launch()
            try:
                for vp_name, vp in VIEWPORTS:
                    for theme in THEMES:
                        ctx = browser.new_context(viewport=vp, color_scheme=theme)
                        ctx.add_cookies([cookie])
                        # base.html reads the theme from localStorage before it paints.
                        ctx.add_init_script(f"try {{ localStorage.setItem('theme', '{theme}'); }} catch (e) {{}}")
                        page = ctx.new_page()
                        for path, name in SURFACES:
                            try:
                                page.goto(f"{app_url}{path}", wait_until="networkidle", timeout=10_000)
                            except PlaywrightError as exc:
                                print(f"[collect] skip {path} ({theme}/{vp_name}): {exc}", file=sys.stderr)
                                skipped += 1
                                continue
                            out_path = out_dir / f"{name}_{theme}_{vp_name}.png"
                            page.screenshot(path=str(out_path), full_page=True)
                            written += 1
                            print(f"[collect] wrote {out_path.name}", file=sys.stderr)
                        ctx.close()
            finally:
                browser.close()

    print(f"[collect] {written} screenshots written to {out_dir}, {skipped} pages skipped", file=sys.stderr)
    return 1 if skipped else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--out",
        type=Path,
        default=Path("/tmp/preview-shots"),
        help="Directory to write PNGs into (default: /tmp/preview-shots)",
    )
    args = ap.parse_args()
    return collect(args.out)


if __name__ == "__main__":
    raise SystemExit(main())
