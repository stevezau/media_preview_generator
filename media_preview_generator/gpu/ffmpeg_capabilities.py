"""FFmpeg version and hardware-acceleration capability probes.

Small helpers that shell out to ``ffmpeg -version``, ``ffmpeg -hwaccels``
and ``ffmpeg -h filter=...`` and cache/parse the output.  Separated from the
GPU enumeration and Vulkan probing code because every other module
needs these facts and they have no dependency on device state.
"""

from __future__ import annotations

import re
import subprocess
import threading
from collections.abc import Iterator
from contextlib import contextmanager

from loguru import logger

# Minimum required FFmpeg version.  Everything below this is likely to
# be missing hwaccel features we rely on (libplacebo apply_dolbyvision,
# the tonemap_opencl Jellyfin patch, etc.).
MIN_FFMPEG_VERSION = (7, 0, 0)

# How long FFmpeg gets to answer a question about itself: a first start can read it and its libraries from a slow disk.
_FFMPEG_ANSWER_TIMEOUT_S = 30
_NO_ANSWER_RETRY_WAITS_S = (60, 300, 900)


class FFmpegNoAnswerError(Exception):
    """FFmpeg timed out, didn't start or said nothing: that says nothing about what it or the GPU can do.

    The message completes a sentence that starts with "FFmpeg".
    """


def no_answer_wait_s(failures: int) -> int:
    """How long to wait before asking again after this many FFmpegNoAnswerErrors in a row; the last wait repeats."""
    return _NO_ANSWER_RETRY_WAITS_S[min(failures, len(_NO_ANSWER_RETRY_WAITS_S)) - 1]


def ffmpeg_binary() -> str:
    """Return the FFmpeg binary jobs run (jellyfin-ffmpeg when installed), so probes test the same build."""
    from ..config import _resolve_ffmpeg_path

    return _resolve_ffmpeg_path() or "ffmpeg"


def _get_ffmpeg_version() -> tuple[int, int, int] | None:
    """Get FFmpeg version as a tuple of integers.

    Returns:
        Optional[Tuple[int, int, int]]: Version tuple (major, minor, patch)
        or None if the output couldn't be parsed (unusual git build,
        missing ffmpeg, etc.).
    """
    try:
        result = subprocess.run(
            [ffmpeg_binary(), "-version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_FFMPEG_ANSWER_TIMEOUT_S,
        )
    except Exception as e:
        logger.warning("Couldn't ask FFmpeg for its version: {}", e)
        return None
    if result.returncode != 0:
        logger.warning(
            "Couldn't ask FFmpeg for its version: it exited with code {}: {}",
            result.returncode,
            str(result.stderr or "").strip(),
        )
        return None

    # The first line, e.g. "ffmpeg version 7.1.1-1ubuntu1.2 Copyright..." (a git build of a release says "n7.1").
    version_line = result.stdout.split("\n")[0] if result.stdout else ""
    logger.debug("FFmpeg version string: '{}'", version_line)

    # A date-named git build ("ffmpeg version 2025-10-12-git-...") has no version number; its year isn't one.
    if re.search(r"ffmpeg version \d{4}-\d{2}-\d{2}-", version_line):
        logger.debug("Date-named FFmpeg git build; no version number to read")
        return None

    match = re.search(r"version n?(\d+)(?:\.(\d+))?(?:\.(\d+))?", version_line)
    if not match:
        logger.debug("Could not parse FFmpeg version from: '{}'", version_line)
        return None
    major, minor, patch = (int(part or 0) for part in match.groups())
    logger.debug("FFmpeg version detected: {}.{}.{}", major, minor, patch)
    return major, minor, patch


def _check_ffmpeg_version() -> bool:
    """Check if FFmpeg version meets minimum requirements.

    Returns:
        bool: True if version is sufficient (or unknown), False if
        below the minimum supported version.
    """
    version = _get_ffmpeg_version()
    if version is None:
        return True  # Don't fail if we can't determine version

    if version >= MIN_FFMPEG_VERSION:
        logger.debug(
            "✓ FFmpeg version {}.{}.{} meets minimum requirement {}.{}.{}",
            version[0],
            version[1],
            version[2],
            MIN_FFMPEG_VERSION[0],
            MIN_FFMPEG_VERSION[1],
            MIN_FFMPEG_VERSION[2],
        )
        return True
    logger.warning(
        "FFmpeg {}.{}.{} is older than the {}.{}.{} this app needs, so hardware acceleration may not work and the CPU will be slow. "
        "Rebuild the Docker image (it ships a recent FFmpeg) or upgrade FFmpeg on your host.",
        version[0],
        version[1],
        version[2],
        MIN_FFMPEG_VERSION[0],
        MIN_FFMPEG_VERSION[1],
        MIN_FFMPEG_VERSION[2],
    )
    return False


# This thread's answer inside :func:`hwaccels_asked_once`.
_one_answer = threading.local()


@contextmanager
def hwaccels_asked_once() -> Iterator[None]:
    """Ask FFmpeg for its accelerators once inside the block, so a slow FFmpeg isn't waited for at every check."""
    _one_answer.active, _one_answer.hwaccels = True, None
    try:
        yield
    finally:
        _one_answer.active, _one_answer.hwaccels = False, None


def _get_ffmpeg_hwaccels() -> list[str]:
    """The hardware accelerators ``ffmpeg -hwaccels`` lists (e.g. ``["cuda", "vaapi", "vulkan"]``).

    Raises:
        FFmpegNoAnswerError: FFmpeg couldn't be asked.
    """
    if not getattr(_one_answer, "active", False):
        return _ask_ffmpeg_hwaccels()
    if _one_answer.hwaccels is None:
        _one_answer.hwaccels = _ask_ffmpeg_hwaccels()
    return _one_answer.hwaccels


def _ask_ffmpeg_hwaccels() -> list[str]:
    try:
        result = subprocess.run(
            [ffmpeg_binary(), "-hwaccels"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_FFMPEG_ANSWER_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as exc:
        raise FFmpegNoAnswerError(f"didn't answer within {_FFMPEG_ANSWER_TIMEOUT_S} seconds") from exc
    except Exception as exc:
        raise FFmpegNoAnswerError(f"couldn't start: {exc}") from exc
    if result.returncode != 0:
        last_line = str(result.stderr or "").strip().rpartition("\n")[2]
        raise FFmpegNoAnswerError(f"exited with code {result.returncode}" + (f": {last_line}" if last_line else ""))
    lines = [line.strip() for line in result.stdout.split("\n") if line.strip()]
    if not lines:
        raise FFmpegNoAnswerError("printed nothing")
    return [line for line in lines if not line.startswith("Hardware acceleration methods:")]


def _is_hwaccel_available(hwaccel: str) -> bool:
    """Check if a specific hardware acceleration is available.

    Args:
        hwaccel: Hardware acceleration type to check (e.g. ``"cuda"``,
            ``"vaapi"``, ``"vulkan"``).

    Returns:
        bool: True if available in this FFmpeg build, False otherwise.

    Raises:
        FFmpegNoAnswerError: FFmpeg couldn't be asked.
    """
    is_available = hwaccel in _get_ffmpeg_hwaccels()

    if is_available:
        logger.debug("✓ {} hardware acceleration is available", hwaccel)
    else:
        logger.debug("✗ {} hardware acceleration is not available", hwaccel)

    return is_available


# Cached answer of :func:`ffmpeg_has_tonemap_cuda_dovi`; None until a probe gets a definite answer. The FFmpeg binary is
# fixed for the process's lifetime, so one answer serves every job.
_TONEMAP_CUDA_DOVI: bool | None = None
_TONEMAP_PROBE_LOCK = threading.Lock()
# Set once the NVIDIA Dolby Vision path has been logged at INFO (:func:`log_nvidia_dv5_path`).
_NVIDIA_DV5_PATH_LOGGED = False


def ffmpeg_has_tonemap_cuda_dovi() -> bool:
    """Whether the FFmpeg jobs run has ``tonemap_cuda`` with the ``apply_dovi`` option (jellyfin-ffmpeg's patch).

    That filter reads the Dolby Vision RPU on an NVIDIA GPU, so Profile 5 can be tone-mapped from CUDA frames with no
    Vulkan device. Probed with ``ffmpeg -h filter=tonemap_cuda``; concurrent first callers wait for the one probe. Only
    a definite answer (FFmpeg exited 0, listing the option or not) is cached: a probe that couldn't run FFmpeg, timed
    out or exited non-zero answers False this time and the next call probes again.

    Returns:
        True when the filter and its option are listed; False when they aren't, or FFmpeg couldn't answer.
    """
    global _TONEMAP_CUDA_DOVI
    if _TONEMAP_CUDA_DOVI is None:
        with _TONEMAP_PROBE_LOCK:
            if _TONEMAP_CUDA_DOVI is None:
                answer = _probe_tonemap_cuda_dovi()
                if answer is None:
                    return False
                _TONEMAP_CUDA_DOVI = answer
    return _TONEMAP_CUDA_DOVI


def _probe_tonemap_cuda_dovi() -> bool | None:
    """One probe: True or False when FFmpeg answered, None when it couldn't (logged at WARNING)."""
    return _probe_dovi_filter(
        "tonemap_cuda",
        "CUDA",
        "Dolby Vision Profile 5 on NVIDIA uses libplacebo on Vulkan until a later check gets an answer.",
    )


def _probe_dovi_filter(filter_name: str, tone_mapper: str, until_answered: str) -> bool | None:
    """Whether ``ffmpeg -h filter=<filter_name>`` lists ``apply_dovi`` (jellyfin-ffmpeg's Dolby Vision option).

    Args:
        filter_name: The tone-mapping filter to ask about.
        tone_mapper: Its name in the warning (``CUDA``, ``VideoToolbox``).
        until_answered: The warning's last sentence: what happens to Profile 5 until a probe answers.

    Returns:
        True or False when FFmpeg answered, None when it couldn't (logged at WARNING).
    """
    cant_check = f"Couldn't check whether FFmpeg has {tone_mapper} tone mapping for Dolby Vision"
    try:
        result = subprocess.run(
            [ffmpeg_binary(), "-hide_banner", "-h", f"filter={filter_name}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_FFMPEG_ANSWER_TIMEOUT_S,
        )
    except Exception as e:
        logger.warning("{} ({}). {}", cant_check, e, until_answered)
        return None
    if result.returncode != 0:
        logger.warning("{} (FFmpeg exited with code {}). {}", cant_check, result.returncode, until_answered)
        return None
    # An FFmpeg without the filter prints "Unknown filter '<name>'." and still exits 0.
    available = "apply_dovi" in (result.stdout or "")
    logger.debug("FFmpeg {} with apply_dovi: {}", filter_name, "available" if available else "not available")
    return available


# Cached answer of :func:`ffmpeg_has_tonemap_videotoolbox_dovi`, as for tonemap_cuda above.
_TONEMAP_VIDEOTOOLBOX_DOVI: bool | None = None


def ffmpeg_has_tonemap_videotoolbox_dovi() -> bool:
    """Whether the FFmpeg jobs run has ``tonemap_videotoolbox`` with the ``apply_dovi`` option (jellyfin-ffmpeg's).

    Dolby Vision Profile 5 on Apple needs it: the filter reads the RPU on the GPU, and macOS nodes have no other tone
    mapper for Profile 5. Probed and cached like :func:`ffmpeg_has_tonemap_cuda_dovi`.

    Returns:
        True when the filter and its option are listed; False when they aren't, or FFmpeg couldn't answer.
    """
    global _TONEMAP_VIDEOTOOLBOX_DOVI
    if _TONEMAP_VIDEOTOOLBOX_DOVI is None:
        with _TONEMAP_PROBE_LOCK:
            if _TONEMAP_VIDEOTOOLBOX_DOVI is None:
                answer = _probe_dovi_filter(
                    "tonemap_videotoolbox",
                    "VideoToolbox",
                    "Dolby Vision Profile 5 files fail on this Mac until FFmpeg answers.",
                )
                if answer is None:
                    return False
                _TONEMAP_VIDEOTOOLBOX_DOVI = answer
    return _TONEMAP_VIDEOTOOLBOX_DOVI


def dv5_uses_cuda(gpu_type: str | None) -> bool:
    """Whether Dolby Vision Profile 5 on a GPU of this type is tone-mapped with ``tonemap_cuda``, so needs no Vulkan.

    Args:
        gpu_type: The GPU's type (``NVIDIA``, ``INTEL``, ``AMD``...), None for the CPU.

    Returns:
        True for an NVIDIA GPU when this FFmpeg has ``tonemap_cuda`` with ``apply_dovi``. The probe runs only for
        NVIDIA.
    """
    return gpu_type == "NVIDIA" and ffmpeg_has_tonemap_cuda_dovi()


def log_nvidia_dv5_path(gpus: list[dict]) -> None:
    """Log once, at INFO, which Dolby Vision Profile 5 path the NVIDIA GPUs take; nothing without an NVIDIA GPU.

    Also warms the ``tonemap_cuda`` probe, so the first Dolby Vision job doesn't wait for it.

    Args:
        gpus: The detected GPUs (dicts with ``type``).
    """
    global _NVIDIA_DV5_PATH_LOGGED
    if _NVIDIA_DV5_PATH_LOGGED or not any(gpu.get("type") == "NVIDIA" for gpu in gpus):
        return
    if ffmpeg_has_tonemap_cuda_dovi():
        logger.info("Dolby Vision Profile 5 on NVIDIA: tone-mapped with CUDA, with libplacebo on Vulkan as the retry.")
    else:
        logger.info(
            "Dolby Vision Profile 5 on NVIDIA: tone-mapped with libplacebo on Vulkan (this FFmpeg has no CUDA tone "
            "mapping for Dolby Vision)."
        )
    # A probe that couldn't answer is tried (and logged) again next time.
    _NVIDIA_DV5_PATH_LOGGED = _TONEMAP_CUDA_DOVI is not None


def _reset_tonemap_cuda_dovi_cache() -> None:
    """Testing hook: forget the cached ``tonemap_cuda`` and ``tonemap_videotoolbox`` probe answers and that the NVIDIA
    path was logged."""
    global _TONEMAP_CUDA_DOVI, _TONEMAP_VIDEOTOOLBOX_DOVI, _NVIDIA_DV5_PATH_LOGGED
    _TONEMAP_CUDA_DOVI = None
    _TONEMAP_VIDEOTOOLBOX_DOVI = None
    _NVIDIA_DV5_PATH_LOGGED = False
