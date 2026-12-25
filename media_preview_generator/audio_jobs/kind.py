"""What an audio job kind supplies to the shared runner (``runner.run_kind_job``), and what every kind's context
shares."""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from loguru import logger

from ..job_kinds import PARTLY_FAILED, ItemOutcome, KindHandlers
from ..jobs.worker import JOB_LOG_SKIP
from ..loudness.plex_db import SourceChangedError, SourceFingerprint
from ..loudness.settings import ServerAudioSettings, library_chosen
from ..markers.job_log import display_name, write_line
from ..markers.outcomes import FileOutcome
from ..markers.ownership import owning_servers
from ..markers.publishers.base import Capability
from ..markers.publishers.plex_db import BUSY_TIMEOUT_S
from ..processing.preview_sources import source_replaced_reason
from ..servers.base import ServerConfig, ServerType

FILE_NOT_FOUND = FileOutcome.FILE_NOT_FOUND.value
SOURCE_GONE = FileOutcome.SOURCE_GONE.value
FAILED = FileOutcome.FAILED.value


# A database that wasn't writable (Plex restarting, its lock busy) is checked again after this long.
RECHECK_S = 60.0


@dataclass(frozen=True)
class AudioJobKind:
    """What one audio job kind (loudness, voice activity) supplies to the shared runner (``run_kind_job``).

    The callables are late-bound lambdas on purpose: each looks its module's name up when a job runs, so a name a test
    replaces applies to a kind already built. Direct references would keep the originals.

    Attributes:
        kind: The job kind (``job_kinds.JOB_KIND_*``).
        label: The title users read on the job and in its log ("Plex loudness").
        noun: The feature's name inside sentences ("loudness").
        written, up_to_date, waiting, not_in_library, skipped: The kind's outcome keys.
        enabled: Whether the feature is on for a server.
        libraries: The libraries the feature goes to on a server.
        pick_ffmpeg: The FFmpeg this kind runs, from the configured one. Loudness takes the image's patched analyser,
            which is built with only what loudness needs; voice activity keeps the configured FFmpeg.
        make_context: Builds the context every item of a job shares, from keyword arguments ``registry``, ``ffmpeg``,
            ``freeze_check``, ``server_id``, ``trust_server_hash``, ``redo_older`` and ``deleted_paths``.
        check_item: The check stage for one file.
        handlers: The dispatcher handlers (``kind_handlers``).
        create: Creates a job of this kind (a retry).
        start: Starts a created job on its own thread.
        run: Runs a job on the calling thread.
    """

    kind: str
    label: str
    noun: str
    written: str
    up_to_date: str
    waiting: str
    not_in_library: str
    skipped: str
    enabled: Callable[[ServerConfig], bool]
    libraries: Callable[[ServerConfig], list]
    pick_ffmpeg: Callable[[str], str]
    make_context: Callable[..., Any]
    check_item: Callable[..., ItemOutcome | None]
    handlers: Callable[..., KindHandlers]
    create: Callable[..., Any]
    start: Callable[..., None]
    run: Callable[[str], None]

    @property
    def precedence(self) -> tuple[str, ...]:
        """A file's outcome from its per-server rows: the first of these any server has."""
        return (FAILED, self.waiting, self.not_in_library, self.written, self.up_to_date, self.skipped)

    @property
    def success_keys(self) -> frozenset[str]:
        """The outcomes that count as done."""
        return frozenset({self.written, self.up_to_date})


@dataclass
class PlexAudioContext:
    """What every item of one audio job shares: the registry, ffmpeg and each Plex server's database."""

    registry: Any
    ffmpeg: str
    freeze_check: Callable[[], bool] | None = None
    # The job's pin (``job_runner.server_pin``): only this server; None = every server with the feature on.
    server_id: str | None = None
    deleted_paths: frozenset[str] = frozenset()
    # Library scans only (``trusts_server_hash``): Plex's part hash stands in for reading the file when the size
    # matches.
    trust_server_hash: bool = False
    _dbs: dict[str, Any] = field(default_factory=dict)
    # server id → (why it can't be written, "" when it can; when that was found)
    _ready: dict[str, tuple[str, float]] = field(default_factory=dict)
    _states: dict[str, Capability] = field(default_factory=dict)
    # One lock per server: a busy Plex database doesn't hold up the others' checks.
    _locks: dict[str, threading.Lock] = field(default_factory=dict)
    _locks_lock: threading.Lock = field(default_factory=threading.Lock)
    # (server id, folder) pairs Plex was already asked to scan in this job.
    _scan_requested: set[tuple[str, str]] = field(default_factory=set)

    def state(self, server_id: str) -> Capability:
        """What the server's last database check found; UNREACHABLE when it hasn't been checked."""
        return self._states.get(server_id, Capability.UNREACHABLE)

    def _create_db(self, cfg: ServerConfig) -> Any:
        """The server's guarded database for this feature (loudness or voice activity)."""
        raise NotImplementedError

    def request_plex_scan(self, cfg: ServerConfig, path: str) -> None:
        """Ask Plex to scan the file's folder, once per folder in the job, so a file it hasn't added yet turns up before
        the retry instead of whenever Plex's own scan gets to it. A failure is logged and never fails the file."""
        key = (cfg.id, os.path.dirname(path))
        with self._locks_lock:
            if key in self._scan_requested:
                return
            self._scan_requested.add(key)
        try:
            server = self.registry.get(cfg.id)
            if server is None:
                return
            if server.trigger_refresh(item_id=None, remote_path=path):
                write_line(
                    f"{display_name(path)}: Plex hasn't added this file yet; "
                    f"requested a scan of its folder from {cfg.name}"
                )
        except Exception as exc:
            logger.warning("Couldn't ask {} to scan the folder of {}: {}", cfg.name, path, exc)

    def db(self, cfg: ServerConfig) -> tuple[Any, str]:
        """The server's Plex database, and "" when it can be written or why not.

        A writable answer holds for the job; any other is asked again after ``RECHECK_S``, so a moment when Plex was
        restarting doesn't fail a whole library. A Plex database node this app refused (``details["node_refused"]``:
        turned off, or its new id held) is asked again for the next file: the Nodes page or the registry's next check
        lifts that at any moment, and the refusal costs no request.
        """
        with self._locks_lock:
            lock = self._locks.setdefault(cfg.id, threading.Lock())
        with lock:
            db = self._dbs.get(cfg.id)
            if db is None:
                # Kept for the job: the saved server's node is read per request, so a re-pointed server stops it.
                db = self._dbs[cfg.id] = self._create_db(cfg)
            known = self._ready.get(cfg.id)
            if known is None or (known[0] and time.monotonic() - known[1] > RECHECK_S):
                report = db.file_checks(deadline=time.monotonic() + BUSY_TIMEOUT_S)
                self._states[cfg.id] = report.state
                known = ("" if report.state is Capability.READY else report.message, time.monotonic())
                if report.details.get("node_refused"):
                    self._ready.pop(cfg.id, None)
                else:
                    self._ready[cfg.id] = known
            return db, known[0]


def feature_owners(
    canonical_path: str,
    registry: Any,
    server_id: str | None,
    load_settings: Callable[[ServerConfig], ServerAudioSettings],
) -> list[ServerConfig]:
    """The enabled Plex servers with a feature on for a library holding the file (exclude rules applied), only
    ``server_id`` when given. A server whose client couldn't be built is no owner (``owning_servers``).

    Args:
        canonical_path: The file, as this app sees it.
        registry: The server registry.
        server_id: The job's pin, or None for every server.
        load_settings: The feature's ``load_server_*``.
    """
    found = []
    for cfg, _server, matches in owning_servers(canonical_path, registry):
        if not cfg.enabled or cfg.type is not ServerType.PLEX or server_id not in (None, cfg.id):
            continue
        settings = load_settings(cfg)
        if not settings.enabled:
            continue
        kinds = {lib.id: lib.kind for lib in cfg.libraries}
        if any(library_chosen(settings, library_id=m.library_id, kind=kinds.get(m.library_id)) for m in matches):
            found.append(cfg)
    return found


def server_row(cfg: ServerConfig, status: str, message: str = "", *, retryable: bool = False) -> dict:
    row: dict[str, Any] = {
        "server_id": cfg.id,
        "server_name": cfg.name,
        "server_type": "plex",
        "status": status,
        "message": message,
    }
    if retryable:
        row["retryable"] = True
    return row


def read_source(path: str) -> SourceFingerprint | None:
    """The file's identity from one stat, or None when it isn't a readable regular file (as ``os.path.isfile``)."""
    try:
        return SourceFingerprint.read(path)
    except SourceChangedError:
        return None


def not_on_disk(path: str, ctx: PlexAudioContext) -> ItemOutcome:
    """The outcome of a file not on disk, by previews' rule (``source_replaced_reason``): one a newer file replaced in
    its folder is gone for good and queues no retry; any other may still be copying in, so a webhook's job retries
    it."""
    replaced = source_replaced_reason(path, ctx.registry)
    if replaced is None:
        write_line(f"{display_name(path)}: not on disk")
        return ItemOutcome(FILE_NOT_FOUND, "Not on disk")
    logger.bind(**{JOB_LOG_SKIP: True}).info(
        "{} was replaced by a newer file ({}), so it is skipped. "
        "The newer file gets its own job, from its webhook or the next scan.",
        path,
        replaced.removeprefix("Skipped: "),
    )
    write_line(f"{display_name(path)}: {replaced}")
    return ItemOutcome(SOURCE_GONE, replaced)


def settle(rows: list[dict], spec: AudioJobKind) -> ItemOutcome:
    """The file's outcome from its per-server rows (``AudioJobKind.precedence``): a failure anywhere fails it (partly,
    when another server has the result), a server
    still to try again keeps it for the retry, else written beats up to date."""
    statuses = {r["status"] for r in rows}
    key = next(k for k in spec.precedence if k in statuses)
    partly = key == FAILED and bool(statuses & spec.success_keys)
    # Two servers saying the same thing ("Extras aren't analysed for loudness") say it once.
    message = "; ".join(dict.fromkeys(r["message"] for r in rows if r["status"] == key and r["message"]))
    return ItemOutcome(PARTLY_FAILED if partly else key, message, publisher_rows=rows)


# Sources whose jobs list a whole library (started by hand or by a schedule), not files a sender just reported.
_LIBRARY_SCAN_SOURCES = frozenset({"manual", "schedule"})


def trusts_server_hash(cfg: dict) -> bool:
    """Whether the job may use Plex's part hash without reading the file: a library scan, not a webhook, a picked
    file list or a retry, where Plex may not have rescanned the file yet. An unknown source reads the file."""
    return cfg.get("source") in _LIBRARY_SCAN_SOURCES and not cfg.get("file_paths") and not cfg.get("retry_attempt")
