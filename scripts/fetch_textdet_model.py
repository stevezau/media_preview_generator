#!/usr/bin/env python3
"""Fetch the credit text models for the Docker image (builder stage; stdlib only).

Downloads the pinned rapidocr_onnxruntime 1.4.4 wheel from PyPI, checks its sha256, takes the PP-OCRv4 detection model
out of it, checks that too, and writes it to --out. Then downloads PP-OCRv5's Latin recognition model from RapidOCR's
model repository at a pinned tag and checks its sha256 (spec §5.4, "A prose card"), and the same repository's Chinese
and Japanese model and Korean model (credits in those scripts). Any mismatch fails the build.

    python3 scripts/fetch_textdet_model.py --out /models
"""

from __future__ import annotations

import argparse
import hashlib
import io
import os
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

WHEEL_URL = (
    "https://files.pythonhosted.org/packages/ba/12/1e5497183bdbe782dbb91bad1d0d2297dba4d2831b2652657f7517bfc6df/"
    "rapidocr_onnxruntime-1.4.4-py3-none-any.whl"
)
WHEEL_SHA256 = "971d7d5f223a7a808662229df1ef69893809d8457d834e6373d3854bc1782cbf"
MODEL_MEMBER = "rapidocr_onnxruntime/models/ch_PP-OCRv4_det_infer.onnx"
MODEL_FILE = MODEL_MEMBER.rsplit("/", 1)[1]
MODEL_SHA256 = "d2a7720d45a54257208b1e13e36a8479894cb74155a5efe29462512d42f49da9"
MODEL_SIZE = 4_745_517
# RapidOCR's ONNX export of PaddleOCR's PP-OCRv5 Latin recognition model (both Apache-2.0), at the repository's v3.9.2
# tag: the character list is stored in the model, so it is the only file needed.
REC_URL = (
    "https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.9.2/onnx/PP-OCRv5/rec/latin_PP-OCRv5_rec_mobile.onnx"
)
REC_FILE = "latin_PP-OCRv5_rec_mobile.onnx"
REC_SHA256 = "b20bd37c168a570f583afbc8cd7925603890efbcdc000a59e22c269d160b5f5a"
REC_SIZE = 7_904_513
# The same repository and tag's models for credits in Chinese and Japanese, and in Korean: (file, sha256, size).
SCRIPT_MODELS: tuple[tuple[str, str, int], ...] = (
    ("ch_PP-OCRv5_rec_mobile.onnx", "5825fc7ebf84ae7a412be049820b4d86d77620f204a041697b0494669b1742c5", 16_631_306),
    ("korean_PP-OCRv5_rec_mobile.onnx", "cd6e2ea50f6943ca7271eb8c56a877a5a90720b7047fe9c41a2e541a25773c9b", 13_488_748),
)
# Where the app reads the models from outside the image (textdet_helper.py's *_ENV): variable -> file in --out, "" for
# --out itself (the script models are looked up there by name).
ENV_FILES = {
    "MEDIA_PREVIEW_TEXTDET_MODEL": MODEL_FILE,
    "MEDIA_PREVIEW_TEXTREC_MODEL": REC_FILE,
    "MEDIA_PREVIEW_TEXTREC_SCRIPT_DIR": "",
}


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
            # The only callers pass URLs built from the module-level constants (pinned https), never user input, and each response is sha256-checked before anything is written to disk.
            with urllib.request.urlopen(url, timeout=60) as response:  # noqa: S310  # nosec B310
                return response.read()
        except OSError:
            if attempt == 5:
                raise
            time.sleep(3 * attempt)
    raise AssertionError("unreachable")


def _kept(path: Path, size: int, sha256: str) -> bool:
    """Whether ``path`` already holds the pinned model (size and sha256), so it needn't be downloaded again."""
    return path.is_file() and path.stat().st_size == size and hashlib.sha256(path.read_bytes()).hexdigest() == sha256


def main(argv: list[str] | None = None) -> int:
    """Fetch, verify, and write the credit text models.

    Args:
        argv: Command-line arguments (excluding the program name); defaults to ``sys.argv[1:]``.

    Returns:
        0 on success.

    Raises:
        SystemExit: If the wheel or any downloaded model fails its sha256 check (nothing is written then).
    """
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--print-env", action="store_true")
    args = parser.parse_args(argv)
    out = Path(args.out)
    if args.print_env:
        for name, file in ENV_FILES.items():
            print(f"{name}={out / file if file else out}")
        return 0
    # (file, data) to write; a model already in --out with the pinned size and sha256 is kept and not downloaded.
    fetched: list[tuple[str, bytes]] = []
    if not _kept(out / MODEL_FILE, MODEL_SIZE, MODEL_SHA256):
        wheel = _download(WHEEL_URL)
        if hashlib.sha256(wheel).hexdigest() != WHEEL_SHA256:
            sys.exit("rapidocr_onnxruntime wheel sha256 mismatch")
        model = zipfile.ZipFile(io.BytesIO(wheel)).read(MODEL_MEMBER)
        if len(model) != MODEL_SIZE or hashlib.sha256(model).hexdigest() != MODEL_SHA256:
            sys.exit("text detection model sha256 mismatch")
        fetched.append((MODEL_FILE, model))
    if not _kept(out / REC_FILE, REC_SIZE, REC_SHA256):
        rec = _download(REC_URL)
        if len(rec) != REC_SIZE or hashlib.sha256(rec).hexdigest() != REC_SHA256:
            sys.exit("text recognition model sha256 mismatch")
        fetched.append((REC_FILE, rec))
    for name, sha256, size in SCRIPT_MODELS:
        if _kept(out / name, size, sha256):
            continue
        data = _download(REC_URL.rsplit("/", 1)[0] + "/" + name)
        if len(data) != size or hashlib.sha256(data).hexdigest() != sha256:
            sys.exit(f"{name} sha256 mismatch")
        fetched.append((name, data))
    out.mkdir(parents=True, exist_ok=True)
    for name, data in fetched:
        _write_atomic(out / name, data)
        print(f"{name}: {len(data)} bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
