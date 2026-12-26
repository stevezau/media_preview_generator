"""Centralised logging configuration.

Architecture
------------
:func:`setup_logging` is called **once** at startup (``create_app``) and
again on hot-reload when the user changes the log level in Settings.
Each invocation creates up to three loguru handlers — all at the same
configured level:

1. **Console** (stderr) — what ``docker logs`` shows.
2. **File** (``app.log``, JSONL) — persistent history read by
   ``GET /api/logs/history``.
3. **SocketIO broadcaster** — pushes live messages to the ``/logs``
   namespace so the web log viewer can stream in real time.

Only the handler IDs created by :func:`setup_logging` are tracked; per-job
log sinks added externally are left untouched during hot-reloads.

Standard-library ``logging`` (Flask, werkzeug, APScheduler, python-socketio,
…) is routed into loguru too (``_StdlibToLoguru``), so its lines are masked
and written by the same handlers, at the levels that reached the console
before; a library that keeps its records to itself (urllib3's and requests'
NullHandler) stays quiet as before.

Set ``LOG_FORMAT=json`` (env var) or pass ``log_format="json"`` to emit
structured JSON on stderr for log-aggregation pipelines (ELK / Loki / etc.).
"""

import inspect
import json as _json
import logging  # stdlib logging only to hand libraries' records to loguru; app code must use loguru
import os
import sys
import threading
from typing import Any, Optional

from loguru import logger

from .utils import get_config_dir, is_node_mode, log_viewer_hint, redact_secrets, redacted_traceback

# ---------------------------------------------------------------------------
# Module-level state
# ---------------------------------------------------------------------------

# Extra key on a record that belongs to one file's step-by-step job log. The job's own log takes it at its level; the
# app-wide sinks keep it only when they log DEBUG, so the default app log holds job-level lines.
PER_FILE_LOG = "per_file_log"
# Extra key on a line meant for the console (docker logs) only: a node's one-time key notice. The same name as
# nodes.server.nodelog.SECRET_EXTRA, which isn't imported here: the app's web process never loads the node server.
CONSOLE_ONLY = "node_secret"
# Extra key on a line a node holds back to log again at the level it chooses (nodes.server.nodelog.HELD_EXTRA): no
# app-wide sink keeps it.
HELD = "node_held"
_WARNING_NO = 30  # loguru's WARNING severity

DEFAULT_LOG_LEVEL = "INFO"
DEFAULT_LOG_ROTATION = "10 MB"
DEFAULT_LOG_RETENTION = 5

# Logs a line of one file's step-by-step story (a run's exit, its stderr tail): the job log shows it, the app-wide sinks
# only at DEBUG, so a failed file's one ERROR is the app log's line for it.
per_file_logger = logger.bind(**{PER_FILE_LOG: True})

# Handler IDs managed by setup_logging() — only these are removed on
# hot-reload so that per-job log sinks (added externally) are preserved.
_managed_handler_ids: list[int] = []
_initial_setup_done: bool = False
_handler_lock = threading.Lock()

# Levels the SocketIO broadcaster will emit (excludes TRACE / SUCCESS).
_BROADCAST_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})

# Numeric level values for filtering in the history API.
LEVEL_ORDER = {
    "DEBUG": 10,
    "INFO": 20,
    "SUCCESS": 25,
    "WARNING": 30,
    "ERROR": 40,
    "CRITICAL": 50,
}

_CONSOLE_FORMAT = "<green>{time:YYYY/MM/DD HH:mm:ss}</green> | {level.icon}  - <level>{message}</level>"

# ---------------------------------------------------------------------------
# Shared payload builder
# ---------------------------------------------------------------------------


def _compact_payload(record) -> dict:
    """Build the compact dict shared by the JSONL file handler and the
    SocketIO broadcaster.  Keys match what the log-viewer frontend expects.
    """
    return {
        "ts": record["time"].strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
        "level": record["level"].name,
        "msg": record["message"],
        "mod": record["name"].rsplit(".", 1)[-1] if record["name"] else "",
        "func": record["function"] or "",
        "line": record["line"],
    }


# ---------------------------------------------------------------------------
# Loguru helpers
# ---------------------------------------------------------------------------


def _mask_secrets(record) -> None:
    """Loguru patcher: mask tokens in each record's message before any handler (or a job's log) sees it.

    A message built from exception text can carry a server URL with its token (``utils.redact_secrets``). A logged
    exception's own text isn't the message: each managed handler masks its traceback (``_write_stderr``,
    ``_jsonl_format``).
    """
    record["message"] = redact_secrets(record["message"])


def _write_stderr(message: str) -> None:
    """Console sink: the formatted line, traceback included, with secrets masked."""
    sys.stderr.write(redact_secrets(message))


def _jsonl_record_patcher(record) -> bool:
    """Loguru *filter* that pre-serialises a JSONL string, and a logged exception's masked traceback, into ``extra``.

    The file handler's format (``_jsonl_format``) writes them directly.

    Returns:
        True always — level gating is done by loguru's ``level=`` parameter.
    """
    record["extra"]["_jsonl"] = _json.dumps(_compact_payload(record), default=str)
    exception = record.get("exception")
    value = getattr(exception, "value", None)
    record["extra"]["_traceback"] = f"{redacted_traceback(value)}\n" if isinstance(value, BaseException) else ""
    return True


def _jsonl_format(record) -> str:
    """app.log's line format: the JSON line, then a logged exception's traceback with secrets masked.

    A callable format, because with a string one loguru appends its own ``{exception}``, whose text isn't masked.
    """
    return "{extra[_jsonl]}\n{extra[_traceback]}"


def _json_sink(message) -> None:
    """Loguru sink: one JSON object per record on *stderr*.

    Used when ``LOG_FORMAT=json``.  Includes worker-thread context
    (``worker_id``, ``gpu_index``, etc.) when present.
    """
    record = message.record
    payload = {
        "timestamp": record["time"].isoformat(),
        "level": record["level"].name,
        "message": record["message"],
        "logger": record["name"],
        "function": record["function"],
        "line": record["line"],
        "module": record["module"],
    }
    exc = record["exception"]
    if exc is not None:
        payload["exception"] = redacted_traceback(exc.value) if exc.value is not None else redact_secrets(str(exc))
    extra = record.get("extra", {})
    for key in ("worker_id", "worker_type", "gpu_index", "media_title", "canonical_path"):
        if key in extra and extra[key] is not None:
            payload[key] = extra[key]
    sys.stderr.write(_json.dumps(payload, default=str) + "\n")
    sys.stderr.flush()


# ---------------------------------------------------------------------------
# Standard-library logging (Flask, werkzeug, APScheduler, python-socketio, …)
# ---------------------------------------------------------------------------


class _StdlibToLoguru(logging.Handler):
    """Root handler of the standard library's ``logging``: its records go through loguru, masked and written like the
    app's own lines.

    It stands in for the stdlib's last-resort handler, which printed WARNING and above of a record no handler took, so
    what reaches the logs is what reached them before: it sits at WARNING, and leaves a record to a handler of its own
    logger or a parent below the root (urllib3's and requests' NullHandler, which keep their records quiet).
    """

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        # Set while this thread hands a record to loguru: a sink that logs through ``logging`` itself, on this thread,
        # would otherwise send the record round for ever.
        self._handing_over = threading.local()

    def emit(self, record: logging.LogRecord) -> None:
        if getattr(self._handing_over, "active", False) or _built_by_loguru(record) or _handled_below_root(record):
            return
        self._handing_over.active = True
        try:
            try:
                level: str | int = logger.level(record.levelname).name
            except ValueError:
                level = record.levelno
            # Name the code that logged (loguru reads its module, function and line), not this handler or logging.
            frame, depth = inspect.currentframe(), 0
            while frame is not None and (depth == 0 or frame.f_code.co_filename == logging.__file__):
                frame = frame.f_back
                depth += 1
            logger.opt(depth=depth, exception=record.exc_info).log(level, record.getMessage())
        except Exception:
            self.handleError(record)
        finally:
            self._handing_over.active = False


def _built_by_loguru(record: logging.LogRecord) -> bool:
    """Whether loguru made the record, for a ``logging.Handler`` added as a loguru sink (the tests' caplog bridge).

    It is a loguru line already: handing it to loguru again would write it twice, and on loguru's writer thread (an
    ``enqueue`` sink) the round would never end. Loguru's standard-handler sink builds each record with its own
    ``extra`` dict as the record's ``extra`` attribute.
    """
    return isinstance(record.__dict__.get("extra"), dict)


def _handled_below_root(record: logging.LogRecord) -> bool:
    """Whether the record's logger, or a parent it propagates to below the root, has a handler of its own."""
    current: logging.Logger | None = logging.getLogger(record.name)
    while current is not None and current is not logging.root:
        if current.handlers:
            return True
        current = current.parent if current.propagate else None
    return False


def _route_stdlib_logging() -> None:
    """Send the standard library's ``logging`` through loguru (``_StdlibToLoguru``); safe to call again.

    python-socketio, python-engineio and Flask give their loggers a console handler of their own when nothing handles
    their records yet (Flask on first use, the others when the app starts): each is taken off, so their lines are
    masked and written once, WARNING and above as the root handler takes them (and not below their own logger's
    level). A handler writing anywhere else (a file, a stream of its own) stays. A logger that doesn't propagate
    (gunicorn's) keeps its handlers and never reaches the root.
    """
    if not any(isinstance(handler, _StdlibToLoguru) for handler in logging.root.handlers):
        logging.root.addHandler(_StdlibToLoguru())
    for candidate in list(logging.root.manager.loggerDict.values()):
        if not isinstance(candidate, logging.Logger) or not candidate.propagate:
            continue
        for handler in list(candidate.handlers):
            # Flask's streams to the request's ``wsgi.errors``, which is sys.stderr outside a request.
            if type(handler) is logging.StreamHandler and handler.stream in (sys.stderr, sys.stdout):
                candidate.removeHandler(handler)


def _app_sink_filter(log_level: str, *, console: bool):
    """Filter for the app-wide sinks: drop per-file job-log lines below WARNING unless the sinks log DEBUG, a
    console-only line (``CONSOLE_ONLY``: a node's one-time key notice) everywhere but the console, and a held-back
    line (``HELD``) everywhere.

    Args:
        log_level: The sinks' minimum level name.
        console: Whether the sink is the console (docker logs), the one place a console-only line may go.

    Returns:
        A loguru filter function.
    """
    debug_enabled = log_level.upper() in ("TRACE", "DEBUG")

    def keep(record) -> bool:
        if record["extra"].get(HELD):
            return False
        if not console and record["extra"].get(CONSOLE_ONLY):
            return False
        if not record["extra"].get(PER_FILE_LOG):
            return True
        return debug_enabled or record["level"].no >= _WARNING_NO

    return keep


def get_app_log_path() -> str:
    """Return the absolute path to the structured ``app.log`` file."""
    return os.path.join(get_config_dir(), "logs", "app.log")


def _known_level(value: object) -> str | None:
    """The level name loguru knows a stored value by, whatever its case; None for one it doesn't have."""
    name = str(value).strip().upper()
    try:
        logger.level(name)
    except ValueError:
        return None
    return name


def _loguru_accepts(**file_options: Any) -> bool:
    """Whether loguru can read these log file options, asked with a handler that never opens or writes a file."""
    try:
        logger.remove(logger.add(os.devnull, delay=True, filter=lambda _record: False, **file_options))
    except (TypeError, ValueError):
        return False
    return True


def _usable_settings(
    log_level: str, rotation: str, retention: int | str
) -> tuple[str, str, int | str, list[tuple[str, object, object]]]:
    """The log settings with each value loguru can't read replaced by its default.

    loguru raises on such a value. It comes from settings.json (typed by hand, or seeded from ``LOG_LEVEL``), so
    raising here would stop every start, with no web UI left to correct it in.

    Returns:
        The level, rotation and retention to use, and ``(name on the Settings page, stored value, default used)`` for
        each one replaced.
    """
    replaced: list[tuple[str, object, object]] = []
    level = _known_level(log_level)
    if level is None:
        level = DEFAULT_LOG_LEVEL
        replaced.append(("Log level", log_level, level))
    if not _loguru_accepts(rotation=rotation):
        replaced.append(("Rotation size", rotation, DEFAULT_LOG_ROTATION))
        rotation = DEFAULT_LOG_ROTATION
    if not _loguru_accepts(rotation=rotation, retention=retention):
        replaced.append(("Retention", retention, DEFAULT_LOG_RETENTION))
        retention = DEFAULT_LOG_RETENTION
    return level, rotation, retention, replaced


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def setup_logging(
    log_level: str = DEFAULT_LOG_LEVEL,
    log_format: str | None = None,
    rotation: str = DEFAULT_LOG_ROTATION,
    retention: int | str = DEFAULT_LOG_RETENTION,
) -> None:
    """Create (or replace) the managed loguru handlers.

    Called once at startup from ``create_app()`` and again whenever the
    user changes log settings via the web UI. A level, rotation or retention
    loguru can't read is replaced by its default, and a warning names it.

    Args:
        log_level: Minimum level for all three handlers, in any case.
        log_format: ``"json"`` for structured JSON, ``"pretty"`` (default)
            for coloured output.  Falls back to ``LOG_FORMAT`` env var.
        rotation: Max file size before rotating (e.g. ``"10 MB"``).
        retention: Rotated files to keep (int) or duration (``"30 days"``).
    """
    if log_format is None:
        log_format = os.environ.get("LOG_FORMAT", "pretty").lower()

    global _managed_handler_ids, _initial_setup_done

    with _handler_lock:
        # On first call, strip loguru's default handler. On later calls the
        # previous call's handlers stay until the new ones are in, so a failure
        # here never leaves the app without a log.
        if not _initial_setup_done:
            logger.remove()
            _initial_setup_done = True

        log_level, rotation, retention, replaced = _usable_settings(log_level, rotation, retention)
        added: list[int] = []
        logger.configure(patcher=_mask_secrets)

        # Every handler below sets diagnose=False: loguru's default prints each traceback frame's variable values
        # (a server's token among them) into docker logs, app.log and the live log viewer. The traceback stays.

        # --- 1. Console (stderr) handler ---
        if log_format == "json":
            hid = logger.add(
                _json_sink,
                level=log_level,
                format="{message}",
                filter=_app_sink_filter(log_level, console=True),
                enqueue=True,
                diagnose=False,
            )
        else:
            hid = logger.add(
                _write_stderr,
                level=log_level,
                format=_CONSOLE_FORMAT,
                filter=_app_sink_filter(log_level, console=True),
                colorize=True,
                enqueue=True,
                diagnose=False,
            )
        added.append(hid)

        # --- 2. Persistent JSONL file (app.log) ---
        log_path = get_app_log_path()
        try:
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            keep_line = _app_sink_filter(log_level, console=False)
            hid = logger.add(
                log_path,
                level=log_level,
                format=_jsonl_format,
                filter=lambda record: keep_line(record) and _jsonl_record_patcher(record),
                rotation=rotation,
                retention=retention,
                compression="gz",
                enqueue=True,
                diagnose=False,
            )
            added.append(hid)
        except OSError as exc:
            logger.warning(
                "Could not create the persistent log file at {}: {}. "
                "Logging continues to the console and {}, but log history won't survive restarts. "
                "Usually a permissions problem: make sure the user running this app can write to that folder "
                "(check PUID/PGID and the volume mount).",
                log_path,
                exc,
                log_viewer_hint(),
            )

        # --- 3. SocketIO broadcaster (live log viewer) ---
        broadcaster = get_log_broadcaster()
        if broadcaster is not None:
            hid = logger.add(
                broadcaster.sink,
                level=log_level,
                format="{message}",
                filter=_app_sink_filter(log_level, console=False),
                enqueue=True,
                diagnose=False,
            )
            added.append(hid)

        # Only *our* handlers go: per-job log sinks added elsewhere are preserved.
        for hid in _managed_handler_ids:
            try:
                logger.remove(hid)
            except (ValueError, TypeError):
                pass
        _managed_handler_ids = added

        # --- 4. Standard-library logging through the handlers above ---
        _route_stdlib_logging()

    for name, stored, used in replaced:
        logger.warning(
            "{} is set to {!r}, which can't be used. Using {} until it is changed ({}).",
            name,
            stored,
            used,
            "LOG_LEVEL on this node" if is_node_mode() else "Settings → Logging",
        )


# ---------------------------------------------------------------------------
# SocketIO live-log broadcaster
# ---------------------------------------------------------------------------

_broadcaster: Optional["SocketIOLogBroadcaster"] = None


def get_log_broadcaster() -> Optional["SocketIOLogBroadcaster"]:
    """Return the registered broadcaster, or *None*."""
    return _broadcaster


def set_log_broadcaster(b: "SocketIOLogBroadcaster") -> None:
    """Register the broadcaster (called once during ``create_app``)."""
    global _broadcaster
    _broadcaster = b


class SocketIOLogBroadcaster:
    """Loguru sink that pushes log records to SocketIO ``/logs`` clients.

    Each connected client joins rooms named after log levels
    (``"DEBUG"``, ``"INFO"``, …).  The record is emitted to the room
    matching its level so clients only receive messages at or above
    their chosen threshold.
    """

    def __init__(self, socketio) -> None:
        self._socketio = socketio

    def sink(self, message) -> None:
        """Loguru sink callable — build payload and emit."""
        record = message.record
        level_name = record["level"].name
        if level_name not in _BROADCAST_LEVELS:
            return

        try:
            self._socketio.emit(
                "log_message",
                _compact_payload(record),
                namespace="/logs",
                room=level_name,
            )
        except Exception:
            pass
