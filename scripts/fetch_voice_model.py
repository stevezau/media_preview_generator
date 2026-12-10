#!/usr/bin/env python3
"""Fetch the voice activity model for the Docker image (builder stage; stdlib only).

Downloads Silero VAD v4's ONNX model (MIT) from the upstream repository at its v4.0 tag, checks its size and sha256,
and writes it to --out under the file name the app looks for. A mismatch fails the build. --print-env prints the
environment variable that points the app at the model in --out, and downloads nothing.

    python3 scripts/fetch_voice_model.py --out /models
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
import time
import urllib.request
from pathlib import Path

MODEL_URL = "https://github.com/snakers4/silero-vad/raw/v4.0/files/silero_vad.onnx"
# Upstream calls it silero_vad.onnx; the app's default path names the version.
MODEL_FILE = "silero_vad_v4.onnx"
MODEL_SHA256 = "a35ebf52fd3ce5f1469b2a36158dba761bc47b973ea3382b3186ca15b1f5af28"
MODEL_SIZE = 1_807_522
# Where the app reads the model from outside the image (voice/detector.py's MODEL_ENV): variable -> file in --out.
ENV_FILES = {"MEDIA_PREVIEW_VOICE_MODEL": MODEL_FILE}


def _write_atomic(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` through ``path.tmp``, so a node that has the model open never reads half of it."""
    temporary = path.with_name(path.name + ".tmp")
    try:
        temporary.write_bytes(data)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _download(url: str) -> bytes:
    """Download ``url``, retrying transient network errors with backoff.

    Args:
        url: HTTPS URL to fetch.

    Returns:
        The response body.

    Raises:
        OSError: If all attempts fail.
    """
    for attempt in range(1, 6):
        try:
            # The only caller passes the module-level pinned https URL, never user input, and the response is sha256-checked before anything is written to disk.
            with urllib.request.urlopen(url, timeout=60) as response:  # noqa: S310  # nosec B310
                return response.read()
        except OSError:
            if attempt == 5:
                raise
            time.sleep(3 * attempt)
    raise AssertionError("unreachable")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def main(argv: list[str] | None = None) -> int:
    """Fetch, verify, and write the voice activity model.

    Args:
        argv: Command-line arguments (excluding the program name); defaults to ``sys.argv[1:]``.

    Returns:
        0 on success.

    Raises:
        SystemExit: If the model fails its size or sha256 check (nothing is written then).
    """
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--print-env", action="store_true")
    args = parser.parse_args(argv)
    out = Path(args.out)
    if args.print_env:
        for name, file in ENV_FILES.items():
            print(f"{name}={out / file}")
        return 0
    target = out / MODEL_FILE
    if target.is_file() and target.stat().st_size == MODEL_SIZE and _sha256(target.read_bytes()) == MODEL_SHA256:
        print(f"voice activity model: kept, sha256 {MODEL_SHA256}")
        return 0
    model = _download(MODEL_URL)
    if len(model) != MODEL_SIZE or _sha256(model) != MODEL_SHA256:
        sys.exit("voice activity model sha256 mismatch")
    out.mkdir(parents=True, exist_ok=True)
    _write_atomic(target, model)
    print(f"voice activity model: {len(model)} bytes, sha256 {MODEL_SHA256}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
