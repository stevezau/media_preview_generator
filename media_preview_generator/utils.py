"""Utility functions for Media Preview Generator.

Contains general-purpose utility functions that can be reused across
different modules in the application.
"""

import errno
import functools
import glob
import ipaddress
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from loguru import logger

# A secret's name, then its value up to a separator. The name ends in token, api key, password or secret (so
# ``plex_token``, ``PlexToken``, ``X-Emby-Token`` and ``client_secret`` count). Three ways to write one:
#   name=value         a URL query, a form, a MediaBrowser header's ``Token="…"``
#   'name': value      a quoted key: a dict's repr or JSON
#   Name: value        an HTTP header (Authorization, X-…-Token, X-…-Api-Key)
# Only those take ``:``, so prose such as "Invalid token: 401" or "The Secret: …" is left alone; a quoted word or a
# header's name before ``:`` still counts ("'Secret': 3" → "'Secret': ****"): masking a word beats leaking a token.
# The value may be quoted, a bytes literal (``b'…'``) or follow a Bearer/Basic scheme. "MediaBrowser" is no scheme
# here: its header's ``Token="…"`` is matched by its own name.
# A name starts only where a run of word characters and dashes starts, and its prefix is capped: starting at every
# ``\b`` inside a long dash-joined run (UUIDs, base64url) made each match attempt rescan the run, quadratic per line.
# Every entry point loads this module first, so nothing this process wrote is older.
# The errors that say this user isn't allowed to change something that is there.
PERMISSION_ERRNOS = frozenset({errno.EACCES, errno.EPERM})
PROCESS_STARTED = time.time()

_NAME_START = r"(?<![\w-])"
_SECRET_NAME = r"[\w-]{0,64}?(?:token|api[_-]?key|passw(?:or)?d|secret)"
_SECRET_RE = re.compile(
    r"(?i)("
    rf"{_NAME_START}{_SECRET_NAME}['\"]?\s*=\s*"
    rf"|['\"](?:{_SECRET_NAME}|authorization)['\"]\s*:\s*"
    rf"|{_NAME_START}(?:(?:proxy-)?authorization|x-[\w-]{{0,64}}?(?:token|authorization|api-?key))\s*:\s*"
    r")((?:b?['\"])?(?:(?:bearer|basic)\s+)?)"
    r"[^\s&'\",;)\]}\x1b]+"  # \x1b: a colour code after the value (a coloured console line) stays
)
# A password in a URL's userinfo: ``scheme://user:password@host``.
_URL_PASSWORD_RE = re.compile(r"(://[^\s/:@]+:)[^\s/@]+(@)")
# Every job log line is masked: most carry none of these words, and skip the two patterns above.
_SECRET_HINTS = ("token", "key", "passw", "secret", "authorization", "://")


def redact_secrets(text: str) -> str:
    """Mask tokens, API keys and passwords in text shown on a job or written to a log.

    Exception text from an HTTP client can carry the request's URL or headers (``?X-Plex-Token=…``, ``api_key=…``,
    ``http://user:password@host``).

    Args:
        text: Any text.

    Returns:
        The text with each secret's value replaced by ``****``.
    """
    if not text:
        return ""
    lowered = text.lower()
    if not any(hint in lowered for hint in _SECRET_HINTS):
        return text
    masked = _SECRET_RE.sub(lambda match: f"{match.group(1)}{match.group(2)}****", text)
    return _URL_PASSWORD_RE.sub(r"\1****\2", masked)


def redacted_traceback(exc: BaseException) -> str:
    """An exception's traceback for the log, secrets masked (:func:`redact_secrets`).

    Formatted by the standard library rather than loguru's ``logger.exception``, whose traceback repeats the
    exception's text unmasked and, with loguru's ``diagnose``, shows each frame's local values.

    Args:
        exc: The exception.

    Returns:
        The traceback text, without a trailing newline.
    """
    return redact_secrets("".join(traceback.format_exception(exc))).rstrip()


def log_failure(level: str, what: str, exc: BaseException) -> None:
    """Log an unexpected error with its type, message and traceback, secrets masked.

    Args:
        level: The loguru level name.
        what: What failed.
        exc: The error.
    """
    logger.opt(depth=1).log(
        level, "{}: {}: {}\n{}", what, type(exc).__name__, redact_secrets(str(exc)), redacted_traceback(exc)
    )


# Loguru ``extra`` key: a record bound with it stays out of a job's own log (the app log still has it) — a traceback,
# say, that belongs in the log file but would bury the job's Logs panel. Honoured by both kinds' job logs.
JOB_LOG_SKIP = "job_log_skip"


def log_swallowed(level: str, message: str, *args: object, exc: BaseException) -> None:
    """Log a failure that is caught on purpose, so that a fault in our own code can still be traced.

    Args:
        level: The message's level.
        message: The message, with loguru ``{}`` fields; it should show ``exc``.
        *args: Its fields.
        exc: The exception. Its traceback is logged at DEBUG and kept out of a job's own log.
    """
    logger.opt(depth=1).log(level, message, *args)
    logger.bind(**{JOB_LOG_SKIP: True}).opt(depth=1, lazy=True).debug(
        "Traceback of that failure:\n{}", lambda: redacted_traceback(exc)
    )


def utcnow() -> datetime:
    """The current time (UTC); the default clock of jobs and triggers, replaced in tests."""
    return datetime.now(UTC)


def parse_utc(raw: object) -> datetime | None:
    """A time the app stored as ISO-8601 text, as an aware UTC datetime; one without a zone is taken as UTC.

    Not for dates read from a media server: Plex's times without a zone are local.

    Returns:
        The time, or None when ``raw`` is missing, isn't text, can't be read or falls outside datetime's range.
    """
    if not isinstance(raw, str) or not raw:
        return None
    try:
        when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return when.replace(tzinfo=UTC) if when.tzinfo is None else when.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def to_utc_naive(value: datetime) -> datetime:
    """Convert a datetime to a UTC-naive value safe for comparison.

    plexapi returns ``addedAt`` as a *naive local time* (via
    ``datetime.fromtimestamp()`` with no tz arg), which silently
    miscompares against a naive UTC cutoff on any non-UTC server. On a
    PDT (UTC-7) host:

        added_at     = 2026-04-27 22:03 (naive local PDT)
        cutoff_naive = 2026-04-27 23:33 (naive UTC, ~30 min ago)
        22:03 < 23:33 → True → item incorrectly dropped

    This helper normalises both sides to UTC-naive so comparisons work
    regardless of host timezone. For tz-aware inputs it converts to UTC
    first; for naive inputs it assumes system local time (matching
    plexapi's convention) and converts via the timestamp() round-trip.

    See GitHub #226 for the silent zero-items repro on UTC-behind hosts.
    """
    if value.tzinfo is not None:
        return value.astimezone(UTC).replace(tzinfo=None)
    return datetime.fromtimestamp(value.timestamp(), tz=UTC).replace(tzinfo=None)


# The file types treated as video wherever the app looks at files itself rather than at what a server lists.
VIDEO_EXTENSIONS: frozenset[str] = frozenset(
    {".avi", ".flv", ".m2ts", ".m4v", ".mkv", ".mov", ".mp4", ".mpeg", ".mpg", ".ts", ".webm", ".wmv"}
)


def get_config_dir() -> str:
    """The app's config folder: ``CONFIG_DIR``, or ``/config`` when it is unset or blank. Read on every call.

    It lives here and not in the config package because the Plex database node reads it too, and its image leaves out
    what importing that package needs.
    """
    return os.environ.get("CONFIG_DIR", "").strip() or "/config"


_TRUE_WORDS = frozenset({"true", "1", "yes", "on"})
_FALSE_WORDS = frozenset({"false", "0", "no", "off"})


def parse_bool(value: object, default: bool) -> bool:
    """Read an on/off value that may have been stored or sent as text (``bool("false")`` is True).

    Args:
        value: A bool, or a number or text that stands for one.
        default: The answer for anything else, so a typo never switches a check off.

    Returns:
        The value as a bool.
    """
    if isinstance(value, bool):
        return value
    word = str(value).strip().lower()
    return word in _TRUE_WORDS or (default and word not in _FALSE_WORDS)


# Docker leaves the first in every container, Podman the second.
_CONTAINER_MARKERS = ("/.dockerenv", "/run/.containerenv")


def is_docker_environment() -> bool:
    """Check if running inside a Docker (or Podman) container."""
    return (
        any(os.path.exists(marker) for marker in _CONTAINER_MARKERS)
        or os.environ.get("container") == "docker"
        or os.environ.get("DOCKER_CONTAINER") == "true"
    )


def is_loopback_url(url: str) -> bool:
    """True when ``url`` names the machine it is opened on: inside a container, the container itself."""
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        return False
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def _cgroup_cpu_limit(cgroup_root: str) -> int | None:
    """The whole cores a container's CPU limit (``--cpus``) rounds up to, from cgroup v2 or v1; None with no limit."""
    try:
        v2 = os.path.join(cgroup_root, "cpu.max")
        if os.path.exists(v2):  # "<quota> <period>", or "max <period>" for no limit
            with open(v2, encoding="ascii") as handle:
                quota, _, period = handle.read().strip().partition(" ")
            return None if quota == "max" else math.ceil(int(quota) / int(period))
        values = []
        for name in ("cpu.cfs_quota_us", "cpu.cfs_period_us"):
            with open(os.path.join(cgroup_root, "cpu", name), encoding="ascii") as handle:
                values.append(int(handle.read().strip()))
        quota_us, period_us = values  # a quota of -1 is no limit
        return None if quota_us < 0 else math.ceil(quota_us / period_us)
    except (OSError, ValueError, ZeroDivisionError):
        return None


def available_cores(cgroup_root: str = "/sys/fs/cgroup") -> int:
    """The CPU cores this process may use: the ones it may run on, capped by a container's CPU limit (``--cpus``).

    ``os.cpu_count()`` is the host's: a container started with ``--cpus 0.5`` on a 20-core host would say 20.

    Args:
        cgroup_root: Where the cgroup files are (v2's ``cpu.max``, or v1's ``cpu/cpu.cfs_quota_us``).

    Returns:
        At least 1.
    """
    try:
        cores = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):  # macOS and Windows have no affinity call
        cores = os.cpu_count() or 1
    limit = _cgroup_cpu_limit(cgroup_root)
    return max(1, cores if limit is None else min(cores, limit))


def is_macos() -> bool:
    """Check if running on macOS operating system."""
    import platform

    return platform.system() == "Darwin"


# A node runs the same GPU, FFmpeg and logging code as the app but has no screens of its own: its log is read on the
# app's Nodes page, so a hint in a line it logs must name the app's screen for it, or the node's own setting.
def is_node_mode() -> bool:
    """Whether this process is a remote node (``MODE=node``), not the app."""
    return os.environ.get("MODE", "").strip().lower() == "node"


# What each FFmpeg run's log in scratch_dir() is named from; a node removes the ones a killed process left, at its
# start.
FFMPEG_LOG_PREFIX = "ffmpeg_output_"


def node_temp_root() -> str:
    """A node's temp folder: ``NODE_TEMP_DIR``, or ``<system temp>/mpg-node``."""
    return os.environ.get("NODE_TEMP_DIR", "").strip() or os.path.join(tempfile.gettempdir(), "mpg-node")


def cause_chain(exc: BaseException) -> Iterator[BaseException]:
    """``exc`` and the exceptions it was raised from (``__cause__``), each once.

    Stops where the chain loops back, as Python's own traceback printing does: an exception raised from itself made a
    plain ``while`` walk spin forever, holding the GIL (a production server, 2026-10-28).
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__


def scratch_dir() -> str:
    """The folder for this process's short-lived files (FFmpeg's log, a helper's stderr).

    On a node, its temp folder (:func:`node_temp_root`), the one it makes and checks at start and sweeps for what a
    killed node left: a node run read-only may have no writable system temp at all, and every file sent to it would
    fail. Else the system's temp folder.
    """
    return node_temp_root() if is_node_mode() else tempfile.gettempdir()


def server_log_prefix(name: str | None) -> str:
    """``[<name>] `` in front of a log line, so multi-server installs see which server it is about; "" without one."""
    return f"[{name}] " if name else ""


# Ends a per-file ERROR line, so a reader of that line alone knows the job did not stop.
JOB_CONTINUES = "The job carries on with the next file."


def gpu_settings_hint() -> str:
    """Where a GPU is turned off: the app's GPU settings, or for a node's GPUs, the app's worker groups."""
    return "the app's Settings → Workers" if is_node_mode() else "Settings → Processing options → GPU device tuning"


def cpu_workers_hint() -> str:
    """Where the CPU worker count is set: the app's worker groups, for a node's CPU too."""
    return "the app's Settings → Workers" if is_node_mode() else "Settings → Workers"


def gpu_details_hint() -> str:
    """Where each GPU's test result is shown."""
    if is_node_mode():
        return "this node's Overview tab on the app's Nodes page"
    return "Settings → Processing options → GPU device tuning"


def log_viewer_hint() -> str:
    """Where the live log is read."""
    return "this node's Log tab on the app's Nodes page" if is_node_mode() else "the live web log viewer"


def working_folder_hint(tmp_folder: str | None = None) -> tuple[str, str]:
    """The folder FFmpeg writes thumbnails to, and how to give it another disk: ``(name, move)``.

    ``move`` follows "or ". The app has no setting for its working folder (``tmp_folder``, seeded once from
    ``TMP_FOLDER``), so a bigger or writable one is a disk mounted where it is: the container's temp folder, or the
    folder ``TMP_FOLDER`` seeded.

    Args:
        tmp_folder: The app's working folder (``Config.tmp_folder``); None or the system's temp folder for the default.
    """
    if is_node_mode():
        return "the node's temp folder", "choose another folder (NODE_TEMP_DIR)"
    if tmp_folder and os.path.normpath(tmp_folder) != os.path.normpath(tempfile.gettempdir()):
        return "the working folder", f"mount a bigger, writable disk at {tmp_folder}"
    return "the working folder", "mount a bigger, writable disk at the container's temp folder"


_PR_SET_PDEATHSIG = 1  # linux/prctl.h
_PDEATHSIG_KILL = ("--pdeathsig", "KILL", "--")


class _SetprivUnknown(Exception):
    """The ``setpriv`` check couldn't run (no free process, a timeout): ask again next time."""


def _setpriv() -> str | None:
    """The ``setpriv`` that sets a parent death signal (util-linux 2.33 and newer), or None.

    An older ``setpriv`` refuses ``--pdeathsig``, and putting it in front of every FFmpeg would fail them all.
    """
    try:
        return _setpriv_checked()
    except _SetprivUnknown:
        return None


@functools.cache
def _setpriv_checked() -> str | None:
    """:func:`_setpriv`, kept once known; a check that couldn't run raises, so it isn't kept and runs again."""
    path = shutil.which("setpriv")
    if path is None:
        return None
    try:
        tried = subprocess.run([path, *_PDEATHSIG_KILL, "true"], capture_output=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise _SetprivUnknown from exc
    return path if tried.returncode == 0 else None


def niced(args: list[str], level: int = 10) -> list[str]:
    """``args`` behind ``nice -n level`` when ``nice`` is on PATH, for FFmpeg that should yield the CPU to previews.

    Preview and Intro & Credits FFmpeg run at the app's own niceness, so under load they get most of the CPU while
    this command still runs. GNU ``nice`` execs the command in place, so the process is the command's own pid.
    Not on Windows: a Cygwin/MSYS ``nice.exe`` there starts the command as a child, so killing the pid would
    orphan FFmpeg.

    Args:
        args: The command (FFmpeg's).
        level: The nice increment; 0 or less leaves the command as it is.

    Returns:
        The command behind ``nice``, or as it is when ``level`` is 0 or less, on Windows, or with no ``nice``.
    """
    if level <= 0 or os.name == "nt":
        return args
    nice = shutil.which("nice")
    return [nice, "-n", str(level), *args] if nice else args


def dies_with_caller(args: list[str]) -> tuple[list[str], Callable[[], None] | None]:
    """The command and ``preexec_fn`` that have a child killed (SIGKILL) when the process that started it dies, on
    Linux.

    A node run outside Docker that exits or is killed left its FFmpeg decoding. In the app, the container outlives
    a web worker that gunicorn restarts (one that missed its heartbeat): its FFmpeg, and one a pause froze with
    SIGSTOP, would be orphaned for good. Linux sends the signal when the *thread* that started the child ends, so
    use it only for a child that thread waits for (each FFmpeg run or per-file voice helper, never a long-lived
    helper process).

    ``setpriv --pdeathsig KILL`` sets the signal and then becomes FFmpeg (same process), so Python can start it the
    cheap way. A ``preexec_fn`` is only the node's fallback where there is no such ``setpriv``: it makes every start
    a full fork that runs Python in the child, which isn't safe beside threads holding locks (loguru's handlers), so
    the app never gets one. Unlike the fallback, ``setpriv`` can't tell a parent that died before the signal was
    set: that FFmpeg runs on.

    Args:
        args: The child's command (FFmpeg, or the voice helper).

    Returns:
        ``(args, preexec_fn)`` for ``subprocess.Popen``: on a Linux node, the command behind ``setpriv`` and None,
        or without that ``setpriv`` the command and a function that sets the signal in the child; for the app in
        Docker, the command behind ``setpriv`` or as it is when there is none, and None; otherwise (the app outside
        Docker, off Linux) the command as it is and None.
    """
    if not sys.platform.startswith("linux"):
        return args, None
    node = is_node_mode()
    if not node and not is_docker_environment():
        return args, None
    if _setpriv() is not None:
        return dies_with_parent(args), None
    return (args, _set_parent_death_signal()) if node else (args, None)


def dies_with_parent(args: list[str]) -> list[str]:
    """The command behind ``setpriv --pdeathsig KILL`` on Linux, so it is killed when the process that started it dies.

    For a child of a process with threads of its own (the voice helper's model), where a ``preexec_fn`` isn't safe.
    Without such a ``setpriv`` (older util-linux, off Linux) the command as it is.

    Args:
        args: The command.

    Returns:
        The command to start.
    """
    if not sys.platform.startswith("linux"):
        return args
    setpriv = _setpriv()
    return [setpriv, *_PDEATHSIG_KILL, *args] if setpriv else args


# How setpriv, which FFmpeg starts behind in Docker and on a node (``dies_with_caller``), reports a command it could
# not start; it exits 126 or 127 then. Popen only raises for setpriv itself.
_SETPRIV_UNSTARTED = "setpriv: failed to execute "


def setpriv_could_not_start(returncode: int, lines: Sequence[str]) -> str | None:
    """setpriv's reason when the exit is its own failure to start the command, else None.

    Args:
        returncode: The exit code.
        lines: The process's stderr lines.

    Returns:
        What setpriv said after "failed to execute ", or None when the command did start.
    """
    if returncode not in (126, 127):
        return None
    return next((line.removeprefix(_SETPRIV_UNSTARTED) for line in lines if line.startswith(_SETPRIV_UNSTARTED)), None)


def _set_parent_death_signal() -> Callable[[], None] | None:
    """A ``preexec_fn`` that sets SIGKILL as the child's parent death signal; None without ``prctl``."""
    import ctypes

    try:
        prctl = ctypes.CDLL(None, use_errno=True).prctl  # loaded here: the child only calls it
    except (OSError, AttributeError):
        return None
    parent = os.getpid()

    def set_parent_death_signal() -> None:
        prctl(_PR_SET_PDEATHSIG, signal.SIGKILL)
        if os.getppid() != parent:  # the node died before the signal was set: nothing would send it
            os._exit(1)

    return set_parent_death_signal


def debug_logging_hint() -> str:
    """How to see FFmpeg's detailed output (a node keeps no DEBUG lines for the app to read; its console has them)."""
    if is_node_mode():
        return "set LOG_LEVEL=DEBUG on the node and read its console output (docker logs, or the node's log files on a Mac)"
    return "enable Debug logging (Settings → Logging)"


def sanitize_path(path: str) -> str:
    """Sanitize file path for cross-platform compatibility.

    On Windows:
    - Converts forward slashes to backslashes
    - Handles UNC paths (\\\\server\\share)
    - Normalizes path separators

    On Linux/macOS:
    - Returns path as-is with normalization

    Args:
        path: The file path to sanitize

    Returns:
        str: Sanitized file path

    """
    if os.name == "nt":
        # Handle UNC paths: //server/share -> \\server\share
        if path.startswith("//"):
            path = "\\\\" + path[2:].replace("/", "\\")
        else:
            path = path.replace("/", "\\")

    # Normalize path (removes redundant separators and up-level references)
    return os.path.normpath(path)


def is_inside(path: str, folder: str) -> bool:
    """Whether ``path`` is ``folder`` or lies under it, compared by name: a caller that must follow links resolves both
    first. Two Windows drives, or a relative path beside an absolute one, are not inside."""
    path, root = os.path.normcase(path), os.path.normcase(folder)
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:
        return False


def normalise_server_path(path: object) -> str:
    """A path a webhook or a server sent, with forward slashes and no ``.`` or ``..`` parts.

    Backslashes become slashes before normalising, or the ``..\\..`` of a Windows-style path would survive it.

    Args:
        path: The path as sent.

    Returns:
        The path, or "" when there is no usable one (not text, blank, or holding a NUL byte).
    """
    text = str(path or "").strip().replace("\\", "/")
    if not text or "\0" in text:
        return ""
    return sanitize_path(text).replace("\\", "/")


def _fsync_dir(path: str, *, required: bool = False) -> None:
    """Fsync a directory so a just-renamed file survives power loss.

    Args:
        path: The directory.
        required: Raise when it can't be synced; else the sync is best-effort.
    """
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        if required:
            raise


def atomic_write_bytes(
    path: str,
    data: bytes,
    *,
    require_folder_sync: bool = False,
    temp_prefix: str | None = None,
    temp_suffix: str = ".tmp",
) -> None:
    """Replace ``path`` with ``data`` so a crash leaves the old file or the new one, never part of one.

    The folder must exist: a caller decides whether a missing one is created.

    Args:
        path: Destination file path.
        data: The file's new contents.
        require_folder_sync: Fail when the folder can't be synced, for a caller that records the file as saved and
            would lose it in a power cut. The new file is in place by then.
        temp_prefix: How the temp file's name starts, for a caller that removes what a killed run left.
        temp_suffix: How it ends.

    Raises:
        OSError: If the write or replace fails.
    """
    parent = os.path.dirname(path) or "."
    fd, tmp_path = tempfile.mkstemp(dir=parent, prefix=temp_prefix, suffix=temp_suffix)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
        _fsync_dir(parent, required=require_folder_sync)
    except BaseException:
        _remove_if_there(tmp_path)
        raise


def copy_file_atomic(src: str, dst: str) -> None:
    """Copy ``src`` to ``dst`` with its mode and modified time, leaving no cut-short ``dst`` when the copy fails.

    The copy is made under a ``.tmp`` name beside ``dst``, so it never passes for a finished backup.

    Args:
        src: The file to copy.
        dst: Where to put it.

    Raises:
        OSError: If the copy fails.
    """
    parent = os.path.dirname(dst) or "."
    fd, tmp_path = tempfile.mkstemp(dir=parent, prefix=f"{os.path.basename(dst)}.", suffix=".tmp")
    os.close(fd)
    try:
        shutil.copy2(src, tmp_path)
        with open(tmp_path, "rb") as copied:
            os.fsync(copied.fileno())
        os.replace(tmp_path, dst)
        _fsync_dir(parent)
    except BaseException:
        _remove_if_there(tmp_path)
        raise


def _remove_if_there(path: str) -> None:
    """Best-effort removal of a temp file after a failed write."""
    try:
        os.unlink(path)
    except OSError:
        pass


def atomic_json_save(filepath: str, data: Any, *, permissions: int | None = None) -> None:
    """Write JSON data to a file atomically (:func:`atomic_write_bytes`), creating its folder.

    Args:
        filepath: Destination file path.
        data: JSON-serializable data to write.
        permissions: Optional octal file permissions (e.g. 0o600).

    Raises:
        IOError: If the write or replace fails.

    """
    os.makedirs(os.path.dirname(filepath) or ".", exist_ok=True)
    atomic_write_bytes(filepath, json.dumps(data, indent=2).encode("utf-8"))
    if permissions is not None:
        try:
            os.chmod(filepath, permissions)
        except OSError:
            pass


def _backup_limit(key: str, env: str, default: int) -> int:
    """A backup limit: settings.json ``key``, else the ``env`` variable, else ``default``, held to the key's range.

    The settings manager is imported lazily to avoid an import cycle (utils → settings_manager → utils via atomic
    save), and read through :func:`peek_settings_manager`, which takes no lock. :func:`get_settings_manager` holds
    ``_settings_lock`` around ``SettingsManager.__init__``, so a save made while the singleton is being built would
    deadlock re-entering it: the constructor saves when a hand-written node record needs repair
    (``_load`` -> ``_repair_hand_written_nodes`` -> ``_save``).
    When the singleton isn't built yet, this falls through to env / default, as on a brand-new install.
    """
    from .config.limits import SETTING_INT_RANGES  # here: the config package imports this module

    low, high = SETTING_INT_RANGES[key]
    raw = None
    try:
        from .web.settings_manager import peek_settings_manager

        sm = peek_settings_manager()
        if sm is not None:
            raw = sm.get(key)
    except Exception as exc:
        logger.warning("Couldn't read the {} setting, so {} or its default is used: {}", key, env, exc)
        raw = None
    if raw in (None, ""):
        raw = os.environ.get(env, str(default))
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return default
    return max(low, min(n, high))


def backup_retention() -> int:
    """How many timestamped backups to keep per file."""
    return _backup_limit("config_backup_keep", "CONFIG_BACKUP_KEEP", 10)


def backup_max_age_days() -> int:
    """Drop backups older than this many days. 0 disables age-based pruning."""
    return _backup_limit("config_backup_max_age_days", "CONFIG_BACKUP_MAX_AGE_DAYS", 0)


_BACKUP_SUFFIX_RE = re.compile(r"\.[0-9]{8}-[0-9]{6}\.bak")


def timestamped_backups(filepath: str) -> list[str]:
    """Return the app's own backups of ``filepath`` (``{filepath}.YYYYMMDD-HHMMSS.bak``), oldest first.

    Any other ``.bak`` beside the file — the legacy ``{filepath}.bak``, a deploy script's
    ``{filepath}.pre-upgrade.bak`` — is someone else's: it is never listed here, so never counted or pruned.
    Name order is age order because the stamp is fixed-width.

    Args:
        filepath: The live file the backups were taken of.

    Returns:
        Paths of the app's own backups, oldest first.
    """
    return sorted(
        path
        for path in glob.glob(glob.escape(filepath) + ".*.bak")
        if _BACKUP_SUFFIX_RE.fullmatch(path[len(filepath) :])
    )


def app_backups(filepath: str) -> list[tuple[str, float]]:
    """The app's own backups of a file with their modified times, newest first.

    These are the :func:`timestamped_backups` and the single ``<file>.bak`` older releases wrote; one that can't be
    stat'ed is left out.
    """
    found: list[tuple[float, str]] = []
    for path in [*timestamped_backups(filepath), f"{filepath}.bak"]:
        try:
            found.append((os.path.getmtime(path), path))
        except OSError:
            continue
    found.sort(reverse=True)
    return [(path, mtime) for mtime, path in found]


def backup_file(filepath: str) -> str:
    """Copy ``filepath`` to ``{filepath}.{YYYYMMDD-HHMMSS}.bak`` unless this second already has a backup.

    Args:
        filepath: The file to back up; it must exist.

    Returns:
        The backup's path for this second (just written, or the one already there).

    Raises:
        OSError: If the copy fails.
    """
    bak_path = f"{filepath}.{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}.bak"
    # Several saves can land in one second (a settings migration makes about seven). The first copy is the file
    # before any of them; overwriting it would leave only a half-changed state to roll back to.
    if not os.path.exists(bak_path):
        copy_file_atomic(filepath, bak_path)
        # The copy carries the file's modified time; pruning by age (``prune_old_backups``) would delete the backup
        # of a file last changed before the cutoff as soon as it was made. A backup's time is when it was made.
        os.utime(bak_path)
    return bak_path


def prune_old_backups(filepath: str, keep: int, max_age_days: int = 0) -> None:
    """Drop the app's own backups of ``filepath`` beyond the newest ``keep`` AND any older than ``max_age_days``.

    Best-effort — failures are swallowed (a stale backup never blocks the
    next save). Only :func:`timestamped_backups` are counted or deleted.
    ``max_age_days=0`` disables age-based pruning so existing installs keep
    behaving exactly as before until the user opts in.
    """
    backups = timestamped_backups(filepath)
    to_delete: set[str] = set()

    excess = len(backups) - keep
    if excess > 0:
        to_delete.update(backups[:excess])

    if max_age_days > 0:
        cutoff = time.time() - (max_age_days * 86400)
        for path in backups:
            try:
                if os.path.getmtime(path) < cutoff:
                    to_delete.add(path)
            except OSError:
                pass

    for stale in to_delete:
        try:
            os.unlink(stale)
        except OSError:
            pass


def atomic_json_save_with_backup(filepath: str, data: Any, *, permissions: int | None = None) -> None:
    """Atomic JSON write that keeps the last N timestamped backups of prior contents.

    Same atomicity guarantees as ``atomic_json_save``, plus: before writing,
    if ``filepath`` already exists, copy it to ``filepath.{YYYYMMDD-HHMMSS}.bak``
    (see :func:`backup_file`) and prune oldest beyond ``CONFIG_BACKUP_KEEP``
    (default 10). Backup is best-effort — failures are logged but never block
    the primary write, since the caller's data is more important than the
    recovery copy.

    The legacy single ``filepath.bak`` (from previous app versions) is left
    in place: the inventory + restore endpoints recognise it as a
    "previous version" entry alongside the new timestamped backups.

    Designed for the small, hand-editable JSON files this app owns
    (settings.json, schedules.json, webhook_history.json, setup_state.json).
    For high-write-rate state, prefer SQLite (see web/job_storage.py).

    Args:
        filepath: Destination file path.
        data: JSON-serializable data to write.
        permissions: Optional octal file permissions (e.g. 0o600).

    Raises:
        IOError: If the primary write or replace fails. Backup failures do not raise.
    """
    if os.path.exists(filepath):
        try:
            backup_file(filepath)
            prune_old_backups(filepath, backup_retention(), backup_max_age_days())
        except OSError as exc:
            logger.warning(
                "Couldn't back up {} before saving it: {}. The save goes ahead without a backup.", filepath, exc
            )
    atomic_json_save(filepath, data, permissions=permissions)


def setup_working_directory(tmp_folder: str) -> str:
    """Create and set up a unique working temporary directory.

    Args:
        tmp_folder: Base temporary folder path

    Returns:
        str: Path to the created working directory

    Raises:
        OSError: If directory creation fails

    """
    # Create a unique subfolder for this run to avoid conflicts
    unique_id = f"plex_previews_{int(time.time())}_{str(uuid.uuid4())[:8]}"
    working_tmp_folder = os.path.join(tmp_folder, unique_id)

    # Create our specific working directory
    os.makedirs(working_tmp_folder, exist_ok=True)

    return working_tmp_folder
