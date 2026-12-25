"""The GPUs found in this container: detected once, shared by every caller, re-checked while FFmpeg gives no answer."""

import itertools
import threading
import time
from collections.abc import Callable

from loguru import logger

from ..utils import redact_secrets
from .ffmpeg_capabilities import FFmpegNoAnswerError, no_answer_wait_s

# GPU detection cache (GPUs don't change at runtime).
# Detection runs once on first access; call rescan_gpu_cache() to force a re-scan.
_gpu_cache: dict = {"result": None}
_gpu_cache_lock = threading.Lock()
# Held for a whole detection run so concurrent callers share one run instead of probing the same GPUs twice.
# Never taken while holding the settings lock: callers that resize the pool detect first, then take that lock.
_gpu_detect_lock = threading.Lock()
# Why FFmpeg gave the last detection no answer; empty when it answered. While set, the cache holds the last GPUs that
# were found (none on a first detection) and a thread runs detection again. Detection writes all three under
# _gpu_detect_lock.
_gpu_no_answer = ""
_gpu_last_found: list[dict] = []
_gpu_retry_running = False
# The error that ended the last detection, for any other reason; empty when it ran through.
_gpu_check_error = ""


def ensure_gpu_cache() -> list[dict]:
    """Run GPU detection once, cache the result and return it.

    Single-flight: while one caller detects, concurrent callers wait for its result instead of running their own.

    Returns:
        The detected GPUs (one dict per GPU; an empty list when none were found or detection failed). When FFmpeg gave
        no answer, the last GPUs found, and :func:`gpu_check_unfinished` says so. Never None, even if a re-scan clears
        the cache right after this returns.
    """
    with _gpu_cache_lock:
        if _gpu_cache["result"] is not None:
            return _gpu_cache["result"]

    with _gpu_detect_lock:
        with _gpu_cache_lock:
            if _gpu_cache["result"] is not None:
                return _gpu_cache["result"]
        return _detect_gpus_again()


def rescan_gpu_cache() -> list[dict]:
    """Run GPU detection now and return its result; other callers get the old list until it's done."""
    with _gpu_detect_lock:
        return _detect_gpus_again()


def _working_devices(gpus: list[dict]) -> set[str]:
    return {gpu["device"] for gpu in gpus if gpu.get("status") != "failed"}


def _detect_gpus_again() -> list[dict]:
    """Detect, and if this is the answer FFmpeg didn't give before, add the new GPUs' workers. Call while holding
    ``_gpu_detect_lock``."""
    was_unknown = bool(_gpu_no_answer)
    before = _working_devices(_gpu_last_found)
    gpus = _detect_and_cache_gpus()
    # Only when GPUs were added and none lost: a busy GPU can fail its test, and the refresh would drop its workers.
    if was_unknown and not _gpu_no_answer and _working_devices(gpus) > before:
        # On its own thread: the caller may hold a lock the worker pool needs.
        threading.Thread(target=_add_late_gpu_workers, name="late-gpu-workers", daemon=True).start()
    return gpus


def gpu_check_unfinished() -> str:
    """What to tell the user while FFmpeg's silence leaves the GPUs unknown; empty when detection has an answer."""
    reason = _gpu_no_answer
    if not reason:
        return ""
    meanwhile = "keeps the GPUs it found before" if _gpu_last_found else "uses the CPU"
    return f"The GPU check didn't finish: FFmpeg {reason}. This app tries again by itself and {meanwhile} until then."


def gpu_check_problem() -> str:
    """Why the last detection doesn't say which GPUs there are: FFmpeg's silence or an error. Empty when it does."""
    return gpu_check_unfinished() or _gpu_check_error


def gpu_check_error() -> str:
    """What to tell the user when the last detection ended in an error; empty when it didn't."""
    if gpu_check_unfinished() or not _gpu_check_error:
        return ""
    return (
        f"The GPU check failed: {redact_secrets(_gpu_check_error)}. The Logs page has the details. "
        "Use Rescan GPUs to try again."
    )


def _note_unanswered_detection(reason: str) -> None:
    """Remember that the GPUs aren't known and have detection run again. Call while holding ``_gpu_detect_lock``."""
    global _gpu_no_answer, _gpu_retry_running
    first = not _gpu_no_answer
    _gpu_no_answer = reason
    logger.log("WARNING" if first else "DEBUG", "{}", gpu_check_unfinished())
    if not _gpu_retry_running:
        _gpu_retry_running = True
        _start_gpu_retries()


def _start_gpu_retries() -> None:
    threading.Thread(target=_retry_unanswered_detection, name="gpu-detect-retry", daemon=True).start()


def _retry_unanswered_detection(sleep: Callable[[float], None] = time.sleep) -> None:
    """Run detection again after growing waits until FFmpeg answers (or a rescan got an answer). A thread, not the next
    caller as the Vulkan probe has it: jobs for a GPU-only worker group wait without asking for the GPUs."""
    global _gpu_retry_running
    for failures in itertools.count(1):
        sleep(no_answer_wait_s(failures))
        with _gpu_detect_lock:
            if _gpu_no_answer:
                _detect_gpus_again()
            if not _gpu_no_answer:
                _gpu_retry_running = False
                return


def _add_late_gpu_workers() -> None:
    """Give a running worker pool the workers of GPUs found after it was built, and wake the jobs waiting for them."""
    from ..jobs.group_settings import reconcile_group_settings
    from ..web.settings_manager import get_settings_manager

    reconcile_group_settings(get_settings_manager())


def _detect_and_cache_gpus() -> list[dict]:
    """Run GPU detection and store the result in the cache. Call only while holding ``_gpu_detect_lock``."""
    global _gpu_no_answer, _gpu_last_found, _gpu_check_error
    _gpu_check_error = ""
    try:
        from .detect import detect_all_gpus

        raw_gpus = detect_all_gpus()
        gpus = []
        for gpu_type, device, info in raw_gpus:
            entry = dict(info) if isinstance(info, dict) else {}
            entry.setdefault("type", gpu_type)
            entry.setdefault("device", device)
            entry.setdefault("name", f"{gpu_type} GPU")
            gpus.append(entry)
        with _gpu_cache_lock:
            _gpu_cache["result"] = gpus
        _gpu_last_found = gpus
        if _gpu_no_answer:
            _gpu_no_answer = ""
            logger.info("The GPU check finished on a later try and found {} GPU(s).", len(gpus))
        logger.debug("GPU detection complete: {} GPU(s)", len(gpus))
        return gpus
    except FFmpegNoAnswerError as exc:
        gpus = _gpu_last_found
        with _gpu_cache_lock:
            _gpu_cache["result"] = gpus
        _note_unanswered_detection(str(exc))
        return gpus
    except Exception as e:
        logger.warning(
            "GPU detection failed ({}: {}). "
            "The app will fall back to CPU-only processing: jobs will still run, just slower. "
            "If you have a GPU, check it's visible inside the container "
            "(Docker: --runtime=nvidia / --device /dev/dri:/dev/dri) and use Rescan GPUs under Settings → Processing options → GPU device tuning.",
            type(e).__name__,
            e,
        )
        _gpu_check_error = f"{type(e).__name__}: {e}"
        gpus = _gpu_last_found if _gpu_no_answer else []
        with _gpu_cache_lock:
            _gpu_cache["result"] = gpus
        return gpus


def clear_gpu_cache() -> None:
    """Forget every GPU detection result, for tests. A rescan uses :func:`rescan_gpu_cache`."""
    global _gpu_no_answer, _gpu_last_found, _gpu_check_error
    from .vulkan_check import clear_vulkan_check_cache

    with _gpu_cache_lock:
        _gpu_cache["result"] = None
        _gpu_no_answer, _gpu_last_found, _gpu_check_error = "", [], ""
    clear_vulkan_check_cache()
