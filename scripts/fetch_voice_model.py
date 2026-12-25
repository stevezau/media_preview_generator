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
import sys
from pathlib import Path

# The macOS installer runs this with `python -I`, which leaves the script's own folder off sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from model_fetch import download, kept, write_atomic  # noqa: E402

MODEL_URL = "https://github.com/snakers4/silero-vad/raw/v4.0/files/silero_vad.onnx"
# Upstream calls it silero_vad.onnx; the app's default path names the version.
MODEL_FILE = "silero_vad_v4.onnx"
MODEL_SHA256 = "a35ebf52fd3ce5f1469b2a36158dba761bc47b973ea3382b3186ca15b1f5af28"
MODEL_SIZE = 1_807_522
# Where the app reads the model from outside the image (voice/detector.py's MODEL_ENV): variable -> file in --out.
ENV_FILES = {"MEDIA_PREVIEW_VOICE_MODEL": MODEL_FILE}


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
    if kept(target, MODEL_SIZE, MODEL_SHA256):
        print(f"voice activity model: kept, sha256 {MODEL_SHA256}")
        return 0
    model = download(MODEL_URL)
    if len(model) != MODEL_SIZE or hashlib.sha256(model).hexdigest() != MODEL_SHA256:
        sys.exit("voice activity model sha256 mismatch")
    out.mkdir(parents=True, exist_ok=True)
    write_atomic(target, model)
    print(f"voice activity model: {len(model)} bytes, sha256 {MODEL_SHA256}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
