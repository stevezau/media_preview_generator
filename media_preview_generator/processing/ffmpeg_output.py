"""What an FFmpeg run leaves behind: its progress lines, failure log and thumbnails, and the folder for them."""

import glob
import os
import re
import shutil
import time
from collections.abc import Callable

from loguru import logger

from .. import utils
from .ffmpeg_exits import diagnose_ffmpeg_exit_code, is_signal_killed

# A failure log keeps this many lines from each end: one file's stderr reached 280,594 lines (21 MB).
_FAILURE_LOG_EDGE_LINES = 200


def save_ffmpeg_failure_log(video_file: str, returncode: int | None, stderr_lines: list[str]) -> None:
    """Save FFmpeg stderr output to a per-file log for post-mortem debugging.

    Files are written to {CONFIG_DIR}/logs/ffmpeg_failures/ with a sanitised
    filename derived from the media path.  Old logs are not cleaned automatically
    — the directory is capped at 500 files (oldest removed first).  A long stderr
    is written as its first and last 200 lines with the count omitted between them.

    Args:
        video_file: Path to the media file that failed.
        returncode: FFmpeg exit code, or None while termination is pending.
        stderr_lines: Complete FFmpeg stderr output lines.

    """
    log_dir = os.path.join(utils.get_config_dir(), "logs", "ffmpeg_failures")
    try:
        os.makedirs(log_dir, exist_ok=True)
    except OSError:
        return  # best-effort

    # Build a safe filename from the media basename + timestamp
    base = re.sub(r"[^\w\-.]", "_", os.path.basename(video_file))[-120:]
    timestamp = time.strftime("%Y%m%d_%H%M%S")
    log_path = os.path.join(log_dir, f"{timestamp}_{os.getpid()}_{time.monotonic_ns() % 10**6:06d}_{base}.log")

    try:
        exit_diagnosis = (
            "process_exit_pending" if returncode is None else diagnose_ffmpeg_exit_code(returncode, stderr_lines)
        )
        kept_lines = stderr_lines
        omitted = len(stderr_lines) - 2 * _FAILURE_LOG_EDGE_LINES
        if omitted > 0:
            kept_lines = [
                *stderr_lines[:_FAILURE_LOG_EDGE_LINES],
                f"… {omitted} lines omitted …",
                *stderr_lines[-_FAILURE_LOG_EDGE_LINES:],
            ]
        with open(log_path, "w", encoding="utf-8") as fh:
            fh.write(f"file: {video_file}\n")
            fh.write(f"exit_code: {returncode}\n")
            fh.write(f"exit_diagnosis: {exit_diagnosis}\n")
            fh.write(f"signal_killed: {None if returncode is None else is_signal_killed(returncode)}\n")
            fh.write(f"lines: {len(stderr_lines)}\n")
            fh.write("-" * 72 + "\n")
            for line in kept_lines:
                fh.write(line + "\n")
        logger.debug("Saved FFmpeg failure log to {}", log_path)
    except OSError:
        pass  # best-effort

    # Cap directory at 500 files — remove oldest first
    try:
        logs = sorted(
            (os.path.join(log_dir, f) for f in os.listdir(log_dir)),
            key=os.path.getmtime,
        )
        while len(logs) > 500:
            os.remove(logs.pop(0))
    except OSError:
        pass


def verify_tmp_folder_health(path: str, min_free_mb: int = 512) -> tuple[bool, list[str]]:
    """Verify that a temporary directory is writable and has free space.

    Args:
        path: Temporary directory path to validate.
        min_free_mb: Warning threshold for free disk space in MB.

    Returns:
        Tuple of ``(is_healthy, messages)`` where messages contains warning
        and error diagnostics suitable for logging.

    """
    messages: list[str] = []

    if not path:
        return False, ["Temporary directory path is empty"]

    try:
        os.makedirs(path, exist_ok=True)
    except OSError as error:
        return False, [f"Unable to create temporary directory {path}: {error}"]

    probe_path = os.path.join(path, f".tmp_write_probe_{os.getpid()}_{time.time_ns()}")
    try:
        with open(probe_path, "w", encoding="utf-8") as probe_file:
            probe_file.write("ok")
        os.remove(probe_path)
    except OSError as error:
        try:
            if os.path.exists(probe_path):
                os.remove(probe_path)
        except OSError:
            pass
        return False, [f"Temporary directory is not writable: {path} ({error})"]

    try:
        usage = shutil.disk_usage(path)
        free_mb = usage.free / (1024 * 1024)
        if free_mb < min_free_mb:
            messages.append(f"Temporary directory {path} has low free space ({free_mb:.1f} MB < {min_free_mb} MB)")
    except OSError as error:
        messages.append(f"Unable to read disk usage for temporary directory {path}: {error}")

    return True, messages


def parse_ffmpeg_progress_line(
    line: str,
    total_duration: float | None,
    progress_callback: Callable[[float, float, float | None, str | None, float], None] | None = None,
) -> float | None:
    """Read the video's length or the position from one FFmpeg line, and report a position to the callback.

    Args:
        line: FFmpeg output line to parse.
        total_duration: The video's length in seconds as known so far.
        progress_callback: Called with the percent done, the position and the length in seconds, FFmpeg's speed
            (``"1.23x"``) and the seconds left at that speed. The speed is None while FFmpeg prints ``speed=N/A``
            (a GPU decoder warming up, a very fast run), so the worker keeps showing the last one it had.

    Returns:
        The video's length in seconds: from this line when it states one, else ``total_duration``.
    """
    if "Duration:" in line:
        stated = re.search(r"Duration: (\d{2}):(\d{2}):(\d{2}\.\d{2})", line)
        return _clock_seconds(stated) if stated else total_duration

    position = re.search(r"time=(\d{2}):(\d{2}):(\d{2}\.\d{2})", line)
    if position is None or progress_callback is None:
        return total_duration

    speed_match = re.search(r"speed=\s*([0-9]+\.?[0-9]*|\.[0-9]+)x", line)
    current_time = _clock_seconds(position)
    percent: float = 0
    remaining_time: float = 0
    if total_duration and total_duration > 0:
        # One decimal: a whole percent of a long film moves too rarely to look alive (issue #144).
        percent = min(100.0, round((current_time / total_duration) * 100, 1))
        speed = float(speed_match.group(1)) if speed_match else 0
        remaining_media = max(0, total_duration - current_time)
        remaining_time = remaining_media / speed if speed > 0 else remaining_media
    progress_callback(
        percent, current_time, total_duration, speed_match.group(1) + "x" if speed_match else None, remaining_time
    )
    return total_duration


def _clock_seconds(clock: re.Match[str]) -> float:
    """Seconds of a matched ``HH:MM:SS.ss``."""
    hours, minutes, seconds = clock.groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def clean_output_images(output_folder: str) -> None:
    """Remove any ``*.jpg`` files in ``output_folder``, silently ignoring
    files that vanish or are unremovable.

    Called at the start of each extraction — and again between FFmpeg retry
    tiers — so a run only ever counts the frames it produced itself, never
    leftovers sitting in the (deterministic) frame-cache slot.
    """
    for img in glob.glob(os.path.join(glob.escape(output_folder), "*.jpg")):
        try:
            os.remove(img)
        except OSError:
            pass
