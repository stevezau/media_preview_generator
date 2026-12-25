"""What the two model fetch scripts share: a retried download, an atomic write and the keep-if-pinned test.

Standard library only: the Docker build and the macOS installer run the fetch scripts before the app's packages are
there.
"""

from __future__ import annotations

import hashlib
import http.client
import os
import time
import urllib.request
from pathlib import Path


def write_atomic(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` through ``path.tmp``, so a node that has the model open never reads half of it."""
    temporary = path.with_name(path.name + ".tmp")
    try:
        temporary.write_bytes(data)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def download(url: str) -> bytes:
    """Download ``url``, retrying transient network errors with backoff.

    Args:
        url: HTTPS URL to fetch.

    Returns:
        The response body.

    Raises:
        OSError: If all attempts fail to connect or read.
        http.client.HTTPException: If all attempts get a broken answer, such as a body cut short.
    """
    for attempt in range(1, 6):
        try:
            # The only callers pass URLs built from their pinned https constants, never user input, and each response
            # is sha256-checked before anything is written to disk.
            with urllib.request.urlopen(url, timeout=60) as response:  # noqa: S310  # nosec B310
                return response.read()
        # urllib wraps only the errors of sending the request in URLError (an OSError). A connection closed before the
        # answer or a body cut short comes out as it is, and IncompleteRead is no OSError.
        except (OSError, http.client.HTTPException):
            if attempt == 5:
                raise
            time.sleep(3 * attempt)
    raise AssertionError("unreachable")


def kept(path: Path, size: int, sha256: str) -> bool:
    """Whether ``path`` already holds the pinned model (size and sha256), so it needn't be downloaded again."""
    return path.is_file() and path.stat().st_size == size and hashlib.sha256(path.read_bytes()).hexdigest() == sha256
