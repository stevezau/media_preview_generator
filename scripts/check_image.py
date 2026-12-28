#!/usr/bin/env python3
"""Check what a built app image ships. CI runs it on an image before the image gets a public tag.

Usage: ``python3 scripts/check_image.py --platform linux/amd64 [--loudness-only] IMAGE``

docker-pr.yml runs a copy from its own commit, not the pull request's checkout, so ``--loudness-only`` must not read
or run anything from the folder it is started in.
"""

from __future__ import annotations

import argparse
import runpy
import subprocess
import sys
import time
from pathlib import Path

MACHINES = {"linux/amd64": "x86_64", "linux/arm64": "aarch64"}
# Older FFmpeg has CVE-2026-8461 (heap write in the MagicYUV decoder), see the Dockerfile.
MIN_FFMPEG = "8.1.2"
# The image's HEALTHCHECK first answers within a minute; the rest is room for a slow runner.
HEALTH_DEADLINE_S = 180

LOUDNESS = """
import subprocess
from pathlib import Path
from media_preview_generator.loudness.analyze import resolve_ffmpeg

root = Path("/opt/ffmpeg-loudness")
binary = root / "bin/ffmpeg"
archives = sorted((root / "share/source").glob("ffmpeg-*.tar.xz"))
assert len(archives) == 1, f"expected one FFmpeg source archive, found {archives}"
for path in (archives[0], *(root / "share/source" / name for name in ("ebur128.patch", "README.md", "configure-args.txt"))):
    assert path.is_file() and path.stat().st_size > 0, f"{path} is missing or empty"
version = archives[0].name.removeprefix("ffmpeg-").removesuffix(".tar.xz")
banner = subprocess.run([str(binary), "-version"], check=True, capture_output=True, text=True).stdout
assert banner.startswith(f"ffmpeg version {version} "), f"the source is {version}, the binary says: {banner[:60]}"
assert resolve_ffmpeg("/usr/lib/jellyfin-ffmpeg/ffmpeg") == str(binary)
filters = subprocess.run([str(binary), "-filters"], check=True, capture_output=True, text=True).stdout
assert " loudnorm " in filters
"""

VOICE_FFMPEG = """
import subprocess
from media_preview_generator.config import resolve_ffmpeg_path
from media_preview_generator.voice import analyze
from media_preview_generator.voice.job import VOICE_KIND

ffmpeg = VOICE_KIND.pick_ffmpeg(resolve_ffmpeg_path() or "ffmpeg")
clip = "/tmp/voice-check.mkv"
subprocess.run(
    [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=12", "-c:a", "flac", clip], check=True
)
bits = analyze.run(ffmpeg, clip, 0, 12)
assert len(bits) == 12, bits
"""

# amd64 only: the other platforms ship no jellyfin-ffmpeg.
JELLYFIN_FFMPEG = """
import re, subprocess, sys

def run(flag):
    return subprocess.run(["/usr/lib/jellyfin-ffmpeg/ffmpeg", flag], check=True, capture_output=True, text=True).stdout

banner = run("-version")
found = re.match(r"ffmpeg version (\\d+(?:\\.\\d+)+)", banner)
assert found, banner[:60]
numbers = lambda text: tuple(int(part) for part in text.split("."))
assert numbers(found.group(1)) >= numbers(sys.argv[1]), f"jellyfin-ffmpeg {found.group(1)} is older than {sys.argv[1]}"
filters = run("-filters")
for name in ("tonemap_cuda", "tonemap_opencl"):
    assert f" {name} " in filters, f"jellyfin-ffmpeg has no {name} filter"

# FFmpeg 8.1.4 itself drops these keyframes; jellyfin-ffmpeg carries the fix as a patch, which a later version could lose.
clip = "/tmp/open-gop-check.mkv"
ffmpeg = ["/usr/lib/jellyfin-ffmpeg/ffmpeg", "-v", "error"]
x265 = "open-gop=1:keyint=256:min-keyint=256:scenecut=0:log-level=error"
source = ["-f", "lavfi", "-i", "testsrc=s=128x72:r=24", "-frames:v", "1025"]
subprocess.run([*ffmpeg, *source, "-c:v", "libx265", "-preset", "ultrafast", "-x265-params", x265, clip], check=True)
read = [*ffmpeg, "-skip_frame", "nokey", "-i", clip, "-fps_mode", "passthrough", "-f", "framemd5", "-"]
lines = subprocess.run(read, check=True, capture_output=True, text=True).stdout.splitlines()
frames = [line for line in lines if not line.startswith("#")]
assert len(frames) == 5, f"jellyfin-ffmpeg decoded {len(frames)} of 5 keyframes of an open-GOP HEVC video"
"""


class CheckFailed(Exception):
    """The image does not ship what it should."""


def docker(*args: str, stdin: str | None = None) -> str:
    """Run a docker command and return what it printed."""
    result = subprocess.run(["docker", *args], input=stdin, capture_output=True, text=True)
    if result.returncode != 0:
        raise CheckFailed(f"docker {' '.join(args)} failed:\n{result.stdout}{result.stderr}")
    return result.stdout


def run_python(image: str, snippet: str, *args: str) -> None:
    docker("run", "--rm", "-i", "--entrypoint", "python3", image, "-", *args, stdin=snippet)


def check_platform(image: str, platform: str) -> None:
    machine = docker("run", "--rm", "--entrypoint", "uname", image, "-m").strip()
    if machine != MACHINES[platform]:
        raise CheckFailed(f"the image is {machine}, expected {platform}")


def check_helpers(image: str) -> None:
    """The credit text and speech helpers load their models and run."""
    for module in ("media_preview_generator.markers.credits.textdet_helper", "media_preview_generator.voice.helper"):
        docker("run", "--rm", "--entrypoint", "python3", image, "-m", module, "--check")


def model_pins() -> dict[str, str]:
    """File name -> sha256 of every model the two fetch scripts beside this file download."""
    scripts = Path(__file__).resolve().parent
    text = runpy.run_path(str(scripts / "fetch_textdet_model.py"))
    voice = runpy.run_path(str(scripts / "fetch_voice_model.py"))
    pins = {text["MODEL_FILE"]: text["MODEL_SHA256"], text["REC_FILE"]: text["REC_SHA256"]}
    pins.update({name: sha256 for name, sha256, _size in text["SCRIPT_MODELS"]})
    pins[voice["MODEL_FILE"]] = voice["MODEL_SHA256"]
    return pins


def check_models(image: str) -> None:
    pins = model_pins()
    paths = [f"/app/models/{name}" for name in pins]
    printed = docker("run", "--rm", "--entrypoint", "sha256sum", image, *paths)
    actual = {path: sha256 for sha256, path in (line.split(maxsplit=1) for line in printed.splitlines())}
    wrong = [path for path, expected in zip(paths, pins.values(), strict=True) if actual.get(path) != expected]
    if wrong:
        raise CheckFailed(f"not the files the fetch scripts pin: {', '.join(wrong)}")


def check_starts(image: str) -> None:
    """The container starts as users run it and its own health check passes."""
    container = docker("run", "-d", image).strip()
    try:
        deadline = time.monotonic() + HEALTH_DEADLINE_S
        while True:
            state = docker("inspect", "-f", "{{.State.Status}} {{.State.Health.Status}}", container).split()
            if state == ["running", "healthy"]:
                return
            if state[0] != "running" or state[1] == "unhealthy" or time.monotonic() > deadline:
                logs = subprocess.run(["docker", "logs", "--tail", "60", container], capture_output=True, text=True)
                raise CheckFailed(f"the container is {' '.join(state)}:\n{logs.stdout}{logs.stderr}")
            time.sleep(2)
    finally:
        docker("rm", "-f", "-v", container)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check what a built app image ships.")
    parser.add_argument("image", help="image name, tag or digest reference")
    parser.add_argument("--platform", required=True, choices=sorted(MACHINES), help="the platform it was built for")
    parser.add_argument("--loudness-only", action="store_true", help="check only the platform and loudness analyser")
    args = parser.parse_args(argv)

    checks = [
        ("the image is " + args.platform, lambda: check_platform(args.image, args.platform)),
        ("the patched loudness analyser runs and carries its source", lambda: run_python(args.image, LOUDNESS)),
    ]
    if not args.loudness_only:
        checks += [
            ("the credit text and speech detectors run", lambda: check_helpers(args.image)),
            ("voice activity runs with the FFmpeg a voice job picks", lambda: run_python(args.image, VOICE_FFMPEG)),
            ("the models are the ones the fetch scripts pin", lambda: check_models(args.image)),
            ("the container starts and is healthy", lambda: check_starts(args.image)),
        ]
        if args.platform == "linux/amd64":
            checks.append(
                (
                    "jellyfin-ffmpeg is new enough, can tone map and decodes every keyframe",
                    lambda: run_python(args.image, JELLYFIN_FFMPEG, MIN_FFMPEG),
                )
            )
    for title, check in checks:
        try:
            check()
        except CheckFailed as exc:
            print(f"::error::Image check failed: {title}")
            print(exc, file=sys.stderr)
            return 1
        print(f"ok   {title}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
