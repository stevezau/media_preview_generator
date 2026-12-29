#!/usr/bin/env python3
"""Record ``scrub.webp``: the pointer moving along Jellyfin's seek bar with this app's thumbnails following it.

Usage:
    OPENFILMS_DIR=<folder> python tests/e2e/snapshots/make_scrub_clip.py --out docs/images/scrub.webp

``OPENFILMS_DIR`` holds the open films as a media library (``Movies/<Title (year)>/``). Needs Docker, FFmpeg and
``playwright install chromium``. Takes a few minutes.

Everything runs on copies in a temp folder: a throwaway Jellyfin bound to 127.0.0.1, a VP9 copy of Tears of Steel
(Playwright's Chromium has no H.264 decoder), and this app, which makes the trickplay images with an ordinary job
before Jellyfin scans the folder. Jellyfin adopts those files, and the script stops if it rewrote them. The
container and the folder are removed at the end.

Headless screenshots carry no mouse pointer, so the page draws one where the mouse is.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
from pathlib import Path

from PIL import Image
from playwright.sync_api import Page, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from tests.e2e.app_harness import get_free_port, running_app

IMAGE = "lscr.io/linuxserver/jellyfin:10.11.11"
FILM = "Tears of Steel (2012)"
INTERVAL_S = 5
USER, PASSWORD = "demo", "demo-password"
APP_TOKEN = "scrub-clip-token"
VIEWPORT = {"width": 900, "height": 506}
PAUSED_AT_S = 147
SWEEP = (0.14, 0.86)  # share of the seek bar the pointer travels
STEPS = 24  # each way, so the loop has no jump
FRAME_MS = 145
MAX_BYTES = 500 * 1024

POINTER_SCRIPT = """
document.addEventListener('mousemove', (event) => {
    let pointer = document.getElementById('clipPointer');
    if (!pointer) {
        pointer = document.createElement('div');
        pointer.id = 'clipPointer';
        pointer.style.cssText = 'position:fixed;z-index:2147483647;pointer-events:none;width:18px;height:26px';
        pointer.innerHTML = '<svg width="18" height="26" viewBox="0 0 18 26"><path d="M1 1v20l5-4.6 3.2 8 3.6-1.5'
            + '-3.2-7.7H17z" fill="#fff" stroke="#000" stroke-width="1.5"/></svg>';
        document.body.appendChild(pointer);
    }
    pointer.style.left = (event.clientX - 1) + 'px';
    pointer.style.top = (event.clientY - 1) + 'px';
}, true);
"""


def _api(base: str, path: str, body: dict | None = None, *, token: str = "", method: str = "") -> dict | list:
    auth = 'MediaBrowser Client="clip", Device="clip", DeviceId="clip", Version="1"'
    request = urllib.request.Request(
        base + path,
        data=None if body is None else json.dumps(body).encode(),
        method=method or ("GET" if body is None else "POST"),
        headers={"Content-Type": "application/json", "Authorization": auth + (f', Token="{token}"' if token else "")},
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        raw = response.read()
    return json.loads(raw) if raw else {}


def _wait_for(what: str, check, timeout: float = 240) -> object:
    deadline = time.monotonic() + timeout
    error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            result = check()
            if result:
                return result
        except (OSError, KeyError, ValueError) as exc:
            error = exc
        time.sleep(2)
    raise TimeoutError(f"{what} didn't happen in {timeout:.0f}s ({error})")


def _set_up_jellyfin(base: str) -> str:
    """Run the first-start wizard, match Jellyfin's trickplay interval to the app's and return an access token."""
    _wait_for("Jellyfin starting", lambda: _api(base, "/System/Info/Public").get("StartupWizardCompleted") is False)
    _wait_for("the wizard's first user", lambda: _api(base, "/Startup/User"))
    _api(base, "/Startup/User", {"Name": USER, "Password": PASSWORD})
    _api(base, "/Startup/Complete", {}, method="POST")
    token = _api(base, "/Users/AuthenticateByName", {"Username": USER, "Pw": PASSWORD})["AccessToken"]
    config = _api(base, "/System/Configuration", token=token)
    config["TrickplayOptions"]["Interval"] = INTERVAL_S * 1000
    _api(base, "/System/Configuration", config, token=token)
    return token


def _make_previews(work: Path, film: Path, base: str, token: str) -> Path:
    """Make the film's trickplay images with a job in this app. Returns the sheets folder."""
    config_dir = work / "app" / "config"
    config_dir.mkdir(parents=True)
    media = film.parents[2]
    server = {
        "id": "jellyfin",
        "type": "jellyfin",
        "name": "Jellyfin",
        "enabled": True,
        "url": base,
        "auth": {"method": "api_key", "api_key": token},
        "server_identity": _api(base, "/System/Info", token=token)["Id"],
        "libraries": [
            {"id": "movies", "name": "Movies", "remote_paths": ["/media/Movies"], "enabled": True},
        ],
        "path_mappings": [{"remote_prefix": "/media", "local_prefix": str(media)}],
        "output": {"adapter": "jellyfin_trickplay"},
    }
    group = {
        "id": "cpu",
        "name": "CPU workers",
        "enabled": True,
        "availability": {"mode": "always", "windows": []},
        "members": [{"id": "cpu", "resource": "cpu", "device": None, "count": 1, "job_types": ["previews"]}],
    }
    settings = {
        "setup_complete": True,
        "media_servers": [server],
        "thumbnail_interval": INTERVAL_S,
        "cpu_threads": 1,
        "worker_groups": [group],
        "gpu_config": [],
    }
    (config_dir / "settings.json").write_text(json.dumps(settings))
    sheets = film.parent / f"{film.stem}.trickplay" / "320 - 10x10"
    with running_app(config_dir, APP_TOKEN, extra_env={"MEDIA_ROOT": str(media)}) as app_url:
        request = urllib.request.Request(
            f"{app_url}/api/jobs/manual",
            data=json.dumps({"file_paths": [str(film)]}).encode(),
            headers={"X-Auth-Token": APP_TOKEN, "Content-Type": "application/json"},
        )
        urllib.request.urlopen(request, timeout=30).close()
        # The note is written after the last sheet.
        _wait_for("the app's preview job", (sheets / "0.jpg.meta").exists, timeout=600)
    return sheets


def _add_library(base: str, token: str) -> str:
    """Add the Movies library and wait until Jellyfin has adopted the trickplay images. Returns the film's id."""
    options = {"EnableTrickplayImageExtraction": True, "SaveTrickplayWithMedia": True}
    options["ExtractTrickplayImagesDuringLibraryScan"] = True
    _api(
        base,
        "/Library/VirtualFolders?name=Movies&collectionType=movies&paths=%2Fmedia%2FMovies&refreshLibrary=true",
        {"LibraryOptions": options},
        token=token,
    )

    def film_with_trickplay() -> str:
        items = _api(base, "/Items?Recursive=true&IncludeItemTypes=Movie&Fields=Trickplay", token=token)["Items"]
        return items[0]["Id"] if items and items[0].get("Trickplay") else ""

    return _wait_for("Jellyfin adopting the trickplay images", film_with_trickplay)


def _capture(page: Page, base: str, item_id: str) -> list[Image.Image]:
    page.goto(f"{base}/web/index.html#/login")
    page.locator("#txtManualName, .btnManual").first.wait_for(state="attached", timeout=60_000)
    # The web app redraws the sign-in form once after it first shows, clearing what was typed.
    page.wait_for_timeout(4000)
    if page.locator(".btnManual").is_visible():
        page.click(".btnManual")
    page.fill("#txtManualName", USER)
    page.fill("#txtManualPassword", PASSWORD)
    page.locator(".manualLoginForm button[type=submit]").click()
    page.wait_for_function("() => location.hash.startsWith('#/home')", timeout=30_000)
    page.goto(f"{base}/web/index.html#/details?id={item_id}")
    page.locator(".btnPlay:visible").first.click(timeout=60_000)
    page.wait_for_function("() => document.querySelector('video')?.currentTime > 1", timeout=90_000)
    page.evaluate("(at) => { const v = document.querySelector('video'); v.pause(); v.currentTime = at; }", PAUSED_AT_S)
    page.wait_for_function("() => !document.querySelector('video').seeking", timeout=60_000)
    page.wait_for_timeout(2000)

    page.mouse.move(VIEWPORT["width"] / 2, VIEWPORT["height"] / 2)
    slider = page.locator(".osdPositionSlider")
    slider.wait_for(state="visible", timeout=30_000)
    box = slider.bounding_box()
    y = box["y"] + box["height"] / 2
    first, last = SWEEP
    out = [first + (last - first) * i / (STEPS - 1) for i in range(STEPS)]
    xs = [box["x"] + box["width"] * share for share in [*out, *reversed(out)]]
    # A first pass so every tile sheet is loaded before the frames are taken.
    for x in xs[:STEPS]:
        page.mouse.move(x, y)
        page.wait_for_timeout(200)
    frames = []
    for x in xs:
        page.mouse.move(x, y)
        page.wait_for_selector(".sliderBubble", state="visible", timeout=10_000)
        page.wait_for_timeout(250)
        frames.append(Image.open(io.BytesIO(page.screenshot())).convert("RGB"))
    return frames


def _save(frames: list[Image.Image], out: Path) -> None:
    for quality in (80, 70, 60, 50, 40):
        frames[0].save(
            out, "WEBP", save_all=True, append_images=frames[1:], duration=FRAME_MS, loop=0, quality=quality, method=6
        )
        if out.stat().st_size <= MAX_BYTES:
            print(f"wrote {out} ({out.stat().st_size:,} bytes, quality {quality}, {len(frames)} frames)")
            return
    raise RuntimeError(f"{out} is still {out.stat().st_size:,} bytes, over the {MAX_BYTES:,} cap")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    library = os.environ.get("OPENFILMS_DIR")
    films = sorted(Path(library).glob(f"Movies/{FILM}/*.m[ok][vp4]")) if library else []
    if not films:
        parser.error(f"no {FILM} under OPENFILMS_DIR")

    shm = "/dev/shm" if os.path.isdir("/dev/shm") else None
    name = f"mpg-scrubclip-{uuid.uuid4().hex[:8]}"
    with tempfile.TemporaryDirectory(prefix="scrubclip_", dir=shm) as tmp:
        work = Path(tmp)
        film = work / "media" / "Movies" / FILM / f"{FILM}.webm"
        film.parent.mkdir(parents=True)
        (work / "jellyfin").mkdir()
        print("making a VP9 copy of the film", file=sys.stderr)
        subprocess.run(
            ["ffmpeg", "-v", "error", "-threads", "4", "-i", str(films[0]), "-vf", "scale=1280:-2",
             "-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "7", "-row-mt", "1", "-threads", "4",
             "-b:v", "1500k", "-g", "120", "-c:a", "libopus", str(film)],
            check=True,
        )  # fmt: skip
        port = get_free_port()
        base = f"http://127.0.0.1:{port}"
        try:
            subprocess.run(
                ["docker", "run", "-d", "--name", name, "--cpus", "4", "-p", f"127.0.0.1:{port}:8096",
                 "-e", f"PUID={os.getuid()}", "-e", f"PGID={os.getgid()}",
                 "-v", f"{work / 'jellyfin'}:/config", "-v", f"{work / 'media'}:/media", IMAGE],
                check=True,
                stdout=subprocess.DEVNULL,
            )  # fmt: skip
            token = _set_up_jellyfin(base)
            sheets = _make_previews(work, film, base, token)
            made = {sheet.name: sheet.stat().st_mtime_ns for sheet in sheets.glob("*.jpg")}
            item_id = _add_library(base, token)
            if {sheet.name: sheet.stat().st_mtime_ns for sheet in sheets.glob("*.jpg")} != made:
                raise RuntimeError("Jellyfin replaced the app's trickplay images with its own")
            with sync_playwright() as p:
                browser = p.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
                try:
                    context = browser.new_context(viewport=VIEWPORT)
                    context.add_init_script(POINTER_SCRIPT)
                    frames = _capture(context.new_page(), base, item_id)
                finally:
                    browser.close()
            _save(frames, args.out)
        finally:
            subprocess.run(["docker", "rm", "-f", "-v", name], check=False, stdout=subprocess.DEVNULL)
    return 0


if __name__ == "__main__":
    sys.exit(main())
