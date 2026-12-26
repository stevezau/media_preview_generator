"""Season audio's short picture reads on the worker's GPU, read again on the CPU when the GPU can't decode them."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from typing import TypeVar

from loguru import logger

from ..credits import frames

# The reads and GPUs (read, type, device) already warned about: one warning each for the process, since both reads
# decode a few seconds of many files and a format the GPU can't decode would warn for each one.
_WARNED: set[tuple[str, str, str | None]] = set()
_WARNED_LOCK = threading.Lock()

T = TypeVar("T")


def decode_or_on_cpu(
    decode: Callable[[str | None, str | None, int | None], T],
    *,
    read: str,
    path: str,
    gpu: str | None,
    gpu_device_path: str | None,
    ffmpeg_threads: int | None,
    row_message: str,
    fallback_callback: Callable[[str], None] | None,
) -> T:
    """Run a decode on the worker's device, and again on the CPU when its GPU decode fails.

    Args:
        decode: Called with the GPU type, device and ffmpeg thread count. The CPU rerun gets None for all three: it
            runs with ffmpeg's own thread count, as previews' CPU fallback does.
        read: What is read, for the log.
        path: The media file.
        gpu: The worker's GPU type, None on the CPU.
        gpu_device_path: The worker's device.
        ffmpeg_threads: The GPU worker's own ``ffmpeg_threads``.
        row_message: What the worker's row says about the fallback, before the decode's error.
        fallback_callback: Told on every fallback.

    Returns:
        What ``decode`` returns.

    Raises:
        frames.GpuDecodeError: On a CPU worker, which has nothing to fall back to.
        Exception: Anything else ``decode`` raises, on either device.
    """
    try:
        return decode(gpu, gpu_device_path, ffmpeg_threads)
    except frames.GpuDecodeError as exc:
        if gpu is None:
            raise
        _note(read, os.path.basename(path), gpu, gpu_device_path, exc)
        if fallback_callback is not None:
            fallback_callback(f"{row_message}: {exc}")
    return decode(None, None, None)


def _note(read: str, name: str, gpu: str, gpu_device_path: str | None, exc: Exception) -> None:
    """Log a fallback: a warning the first time for this read on this GPU, then at DEBUG."""
    key = (read, gpu, gpu_device_path)
    with _WARNED_LOCK:
        first = key not in _WARNED
        _WARNED.add(key)
    if first:
        logger.warning(
            "The {} couldn't decode {} on {} {} and decoded it on the CPU instead: {}. Its later CPU "
            "fallbacks on this GPU are logged at DEBUG.",
            read, name, gpu, gpu_device_path or "", exc,
        )  # fmt: skip
    else:
        logger.debug("The {} decodes {} on the CPU: {}", read, name, exc)
