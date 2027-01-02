"""What one Intro & Credits job shares between its files, and what a local detector is and answers."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ..marker_types import ONLINE_SOURCES, SOURCE_LABELS, Candidate, MarkerType, Source
from ..plex_db.errors import CapabilityReport
from ..servers.base import ServerConfig
from ..servers.registry import server_config_from_dict
from ..utils import utcnow as _utcnow
from ..web.settings_manager import get_settings_manager
from .audio.fingerprint import ChromaprintState
from .audio.season_members import SeasonReadAhead
from .changes import Change
from .credits.textdet_helper import TextDetState
from .job_log import RunNotes, totals_line
from .outcomes import ServerStatus, has_busy_row
from .season_cache import SeasonCache
from .settings import GlobalMarkersSettings
from .source_counts import DecidedByTally
from .sources.online import LookupResult
from .store import MarkerStore
from .store_rows import FileRecord

ONLINE_LABELS = {source: SOURCE_LABELS[source] for source in ONLINE_SOURCES}
LocalDetector = Callable[..., "DetectorAnswer"]
# A file a busy database refused is tried again inside its running job this often, this
# long after each try (``PipelineContext.busy_hold``), before it is left to the job's retry.
BUSY_HOLDS = 3
BUSY_HOLD_S = 180.0


class DetectorUnavailableError(Exception):
    """A local detector couldn't answer this time (its tool failed, the job was cancelled). No answer is stored for it,
    so the next run asks it again, unless the detector itself gives up at once there (credit text on a file that timed
    out lately or was found cut short).

    Attributes:
        this_file: The detector's read of this file itself failed (a frame decode error, a file cut short, a timeout or
            stall reading it): the file's result says so (``read_failure_words``). False for whatever else stopped the
            detector (no ffmpeg with chromaprint, other episodes' folders unreadable, cancelled): that leaves the file
            at nothing found, with the reason on the source's line.
        timed_out: The read of this file ran out of time or stalled on its mount, so it may read fine another day.
            ``LocalDetectorSpec.check_gave_up`` makes it final for a file the detector only reads to check.
    """

    def __init__(self, message: str = "", *, this_file: bool = False, timed_out: bool = False) -> None:
        super().__init__(message)
        self.this_file = this_file
        self.timed_out = timed_out


@dataclass(frozen=True)
class DetectorAnswer:
    """A local detector's answer with what it was based on (season audio: the season's files and fingerprints).

    The pipeline stores both in one transaction, so an answer can't be recorded as current without being stored.
    ``steps`` are the steps it went through that only some files do (``changes.Step``); None when they aren't known.
    """

    candidates: tuple[Candidate, ...]
    signature: str
    steps: frozenset[str] | None = field(default=None, compare=False)  # how it was made, no part of the answer


@dataclass(frozen=True)
class LocalDetectorSpec:
    """A detector that reads the file itself (season audio, credit text).

    Attributes:
        source: The source whose place in the user's order the detector runs at.
        types: Marker types it can decide.
        detect: ``detect(file, *, ctx, gpu, gpu_device_path, phase_callback, cancel_check, pause_check, ffmpeg_threads,
            fallback_callback, gpu_worker, progress_callback)``: a ``DetectorAnswer``, whose signature is stored as the
            answer's basis (``detector_runs``); raises ``DetectorUnavailableError`` when it
            can't answer this time. On a worker, ``pause_check`` is ``PipelineContext.freeze_check``, ``ffmpeg_threads``
            the GPU worker's own (None on a CPU worker), ``fallback_callback`` shows a CPU fallback inside the detector
            on the worker's row, and ``gpu_worker`` says whether a GPU worker runs it (its CPU rerun after a failed GPU
            decode included, where ``gpu`` is None); on the checking thread the first three are None and ``gpu_worker``
            False. ``progress_callback`` is the worker's row progress ``(percent, done_s, total_s, speed,
            remaining_s)`` as one bar for the file (:class:`.progress.FileProgress`), which each FFmpeg run of the
            detector reports its own percent to; None on the checking thread.
        stores: Sources its candidates are stored under, each candidate under its own ``source``; empty = ``source``.
        version: Stored with its answer; an answer from another version is asked again, even for decided types.
        version_of: ``version_of(file, ctx)``: the version for this file when it depends on the file or the settings
            (credit text: the window the user chose for the file's kind); None: ``version``.
        version_step: What part of a stored version is the detector's own: it is compared modulo this, 0 compares it
            whole (credit text stores the user's window above it, as ``versions.AnswerVersion.version_step``).
        changes: What each version can change (``changes``): a redo of older results leaves out the answers no version
            since theirs reaches. A version that isn't in it can change every answer.
        due: ``due(file, ctx)``: whether a stored answer of this version is out of date anyway (None: never).
        needs_worker: ``needs_worker(file, ctx)``: whether it needs a GPU/CPU worker now (None: always). One that
            doesn't runs on the checking thread, unless another detector that has to run at the same source needs a
            worker: then they all run on the worker.
        failed_here: ``failed_here(file, ctx)``: whether it failed to read the file as it is now (credit text: a decode
            error or a timeout recorded for this identity), so a rule waiting for its answer stops waiting (None:
            never).
        reads_every_answer: It reads every answer of its types once per version, whoever decided it (credit text: the
            sections and the first card only come from the file's own frames, and a release's "Credits" chapter is often
            seconds to minutes off that card), except a type the user locked: a lock is the user's whole answer, never
            re-decided and never read again.
        check_gave_up: ``check_gave_up(file, ctx)``: the failure to record when a read that only checks a file others
            decided (``reads_every_answer``, nothing waiting on the answer) timed out or stalled. ``failed_here`` then
            holds until the version changes, so the file isn't read again every run, or every day. None: such a read is
            asked again as any other.
        listing_unheard: ``listing_unheard(file, ctx)``: whether an intro listed after 35% of the file isn't in what the
            stored answer was made with, so it reads the file even for a type chapters decided alone (season audio: an
            "Intro" chapter can be the opening scene, with the titles listed later); None: never.
        compared: ``compared(file, ctx)``: whether its answer at this version had something to compare the file with,
            so finding nothing there checked a marker (season audio: another episode of the season has a fingerprint);
            None: always. A marker published before a rule change is taken off only by a detector that did
            (``keep_published_before_rule_change``).
    """

    source: Source
    types: frozenset[MarkerType]
    detect: LocalDetector
    stores: frozenset[Source] = frozenset()
    version: int = 1
    version_of: Callable[[FileRecord, PipelineContext], int] | None = None
    version_step: int = 0
    changes: Mapping[int, Change] = field(default_factory=dict)
    due: Callable[[FileRecord, PipelineContext], bool] | None = None
    needs_worker: Callable[[FileRecord, PipelineContext], bool] | None = None
    failed_here: Callable[[FileRecord, PipelineContext], bool] | None = None
    reads_every_answer: bool = False
    check_gave_up: Callable[[FileRecord, PipelineContext], str] | None = None
    compared: Callable[[FileRecord, PipelineContext], bool] | None = None
    listing_unheard: Callable[[FileRecord, PipelineContext], bool] | None = None

    def answer_version(self, rec: FileRecord, ctx: PipelineContext) -> int:
        """The version a stored answer for ``rec`` must have to count."""
        return self.version if self.version_of is None else self.version_of(rec, ctx)

    def has_failed(self, rec: FileRecord, ctx: PipelineContext) -> bool:
        """``failed_here``, False for a detector without it."""
        return self.failed_here is not None and self.failed_here(rec, ctx)

    def is_due(self, rec: FileRecord, ctx: PipelineContext) -> bool:
        """``due``, False for a detector without it."""
        return self.due is not None and self.due(rec, ctx)

    def has_compared(self, rec: FileRecord, ctx: PipelineContext) -> bool:
        """``compared``, True for a detector without it."""
        return self.compared is None or self.compared(rec, ctx)

    @property
    def stored_sources(self) -> frozenset[Source]:
        """The sources this detector's answers are stored under."""
        return self.stores or frozenset({self.source})


def live_server_config(server_id: str) -> ServerConfig | None:
    """A server's config as saved right now.

    Args:
        server_id: The server's id.

    Returns:
        Its config, or None when no saved server has that id.
    """
    for raw in get_settings_manager().get("media_servers") or []:
        if isinstance(raw, dict) and str(raw.get("id") or "") == server_id:
            return server_config_from_dict(raw)
    return None


@dataclass
class PipelineContext:
    """Everything one Intro & Credits job needs to process items.

    Attributes:
        registry: The job's ``ServerRegistry``.
        config: The job's ``Config``.
        settings: Global detection settings, read once per job.
        store: The markers store.
        priority: Returns the job's current priority (users can change it while the job runs), passed to the
            online sources' limiters.
        ffprobe: ffprobe binary.
        redo_older: Read again the answers of the detectors that read the file itself (credit text, season audio) that
            an earlier version of the code made. A run without it (and without ``force``) keeps them, except when the
            user's own setting changed (``answer_counts_as_current``).
        force: Re-detect: read chapters, every online source and the markers on servers we never published to again,
            and run every local detector, without stopping early. Publishing still skips servers that already show
            the result.
        clients: Online client per source id (``build_clients``).
        local_detectors: Detectors that read the file itself (on a worker unless their ``needs_worker`` says not).
        now: Current UTC time (tests use a fake clock).
        capability_ttl_s: How long a server's capability answer is reused.
        live_config: A server's saved config right now (None once it was removed). The registry is a snapshot from
            when the job started; consent is read from here before every write.
        recheck_empty_server_markers: Check servers: a server whose stored answer for a file is empty (or unusable) is
            read again on its backoff even when everything is decided, since its own detection may have run since
            (server-marker shortening). With a type still undecided, an unusable answer is read again as on any run,
            and an empty one a day old waits for the backoff too; a re-read that fails still counts.
        chromaprint: What the job's check for an ffmpeg with chromaprint found. Without a registered season audio
            detector, any state but UNKNOWN keeps stored season audio answers from helping decide
            (``decide_from_stored``); UNKNOWN (ffmpeg didn't answer) still registers no detector, but stored answers
            count as if it were there.
        credits_text: What the job's check for credit text detection found. ABSENT keeps stored credits text answers
            from helping decide (they may still leave a type undecided); UNKNOWN (the check didn't answer) registers no
            detector, but stored answers count as if it were there.
        decided_by: Files per marker type and source group this job decided; a file counts once its run reaches
            publishing and doesn't fail (the job summary's "Decided by" counts).
        db_timeout_s: The longest Plex's publisher waits for the database locks in one check or write; None leaves it
            at ``plex_db.locks.BUSY_TIMEOUT_S``. ``publish_now`` shortens it, since that wait alone outlasts the
            deadline a web request may take.
        busy_writes_retried: The job queues a retry for a file whose write gave up on a busy database, so its row says
            this job tries again in a few minutes rather than on the next run (``job_runner``), for up to
            ``retry_file_cap`` files (``promise_busy_retry``).
        retry_file_cap: The most files one retry job takes (``jobs.job_files.MAX_RETRY_FILES``).
        freeze_check: True while the job's running work must stop where it is, as previews' FFmpeg does: all
            processing paused (Pause all, quiet hours) or this job paused by its schedule's stop time
            (``job_runner``). A pause of this job by hand isn't one: it gives the job's slot back and lets the running
            file finish. Handed to the detectors on a worker; None: never.
        monotonic: The clock the job log's step times are read from (tests use a fake one).
        seasons: What the job's episodes share of their season (``season_cache``); keeps nothing unless it was given a
            time to (``build_context``).
        season_read_ahead: Lists the next seasons' folders into ``seasons`` ahead of the checks (``job_runner``);
            None: each season is listed by its first episode.
    """

    registry: Any
    config: Any
    settings: GlobalMarkersSettings
    store: MarkerStore
    priority: Callable[[], int]
    ffprobe: str
    force: bool = False
    redo_older: bool = False
    clients: dict[str, Any] = field(default_factory=dict)
    local_detectors: tuple[LocalDetectorSpec, ...] = ()
    now: Callable[[], datetime] = _utcnow
    capability_ttl_s: float = 300.0
    live_config: Callable[[str], ServerConfig | None] = live_server_config
    recheck_empty_server_markers: bool = False
    chromaprint: ChromaprintState = ChromaprintState.AVAILABLE
    credits_text: TextDetState = TextDetState.AVAILABLE
    db_timeout_s: float | None = None
    busy_writes_retried: bool = False
    retry_file_cap: int = 500
    freeze_check: Callable[[], bool] | None = None
    monotonic: Callable[[], float] = time.monotonic
    decided_by: DecidedByTally = field(default_factory=DecidedByTally, repr=False)
    seasons: SeasonCache = field(default_factory=SeasonCache, repr=False)
    season_read_ahead: SeasonReadAhead | None = field(default=None, repr=False)
    _capabilities: dict[str, tuple[float, CapabilityReport]] = field(default_factory=dict, repr=False)
    _capability_locks: dict[str, threading.Lock] = field(default_factory=dict, repr=False)
    _capability_guard: threading.Lock = field(default_factory=threading.Lock, repr=False)
    # Per file of a forced run: the sources it already refreshed, so the worker stage doesn't ask those sources twice
    # and still refreshes the sources after the detector that handed the item to a worker. Dropped once the file has
    # its outcome, so a library-wide forced job doesn't keep an entry for every file it ran.
    _refreshed: dict[str, set[Source]] = field(default_factory=dict, repr=False)
    # Per server id: its importer plugins of a crowd database (IntroDB/TheIntroDB, SkipDB, AniSkip), joined ("" = none),
    # or None when its plugin list couldn't be read; the copy counts as that database's group.
    _importers: dict[str, str | None] = field(default_factory=dict, repr=False)
    _importer_locks: dict[str, threading.Lock] = field(default_factory=dict, repr=False)
    _importer_guard: threading.Lock = field(default_factory=threading.Lock, repr=False)
    # Files this job checked without a source because its daily budget ran out, by source (job_runner turns this into
    # a completion warning once the job finishes). Counted when a file's run finishes, so a file asked again in the
    # same job (its worker stage after the checking thread, a retry after it changed on disk) is still one file.
    _budget_exhausted: dict[Source, int] = field(default_factory=dict, repr=False)
    # The same for a source that refused the API key: its first refusal (e.g. "TheIntroDB rejected the API key (HTTP
    # 401)") and how many files were checked without it.
    _key_refused: dict[Source, tuple[str, int]] = field(default_factory=dict, repr=False)
    # Per file whose run was handed on before it finished (to a worker, to the worker's CPU rerun, or to a retry after
    # it changed on disk): the sources its earlier stages were checked without for the whole job's reason, with the
    # answer. The stage that finishes the file counts them even when it doesn't ask that source again (a forced run
    # asks each source once), and drops one that answers when it is asked again.
    _pending_skips: dict[str, dict[Source, LookupResult]] = field(default_factory=dict, repr=False)
    # Sources whose running out this job already logged.
    _budget_warned: set[Source] = field(default_factory=set, repr=False)
    _budget_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    # Servers whose Plex database node was found older than ``PART_LENGTH_AGENT_VERSION``, said once this job.
    _old_node_warned: set[str] = field(default_factory=set, repr=False)
    # Per file being run: the thread running it and what that run computes once (``run_memo``).
    _run_memos: dict[str, tuple[int, dict[str, Any]]] = field(default_factory=dict, repr=False)
    _run_memos_guard: threading.Lock = field(default_factory=threading.Lock, repr=False)
    # Per file of this job, dropped with its outcome: the cut-short warnings already logged for it (``_log_fitted``).
    # Not in ``run_memo``, which is emptied after a detector ran and is empty on another thread's stage.
    _fitted_logged: dict[str, set[str]] = field(default_factory=dict, repr=False)
    # Per file handed on before it finished, like ``_pending_skips``: what its earlier stages did with each source, so
    # the stage that finishes it logs a source the checking thread asked as asked by this job.
    _run_notes: dict[str, RunNotes] = field(default_factory=dict, repr=False)
    # Per file of this job: its stored answers (``row_answer_key``) when the job's first stage of it began, dropped with
    # the file's outcome like ``_run_notes``: a rule-only re-decide tells a new or changed answer from one this job only
    # stored again (``keep_published_before_rule_change``).
    _answers_before: dict[str, frozenset[tuple]] = field(default_factory=dict, repr=False)
    # Per file of this job, set and dropped with ``_answers_before``: whether the file on disk was another than the one
    # stored when the job's first stage of it began. The checking stage stores the new file before it hands it to a
    # worker, so the worker's stage can't tell on its own that it publishes a replaced file (``VERIFY_LATER``).
    _replaced_at_start: dict[str, bool] = field(default_factory=dict, repr=False)
    # Files whose job log already says they wait for another job, until their run ends.
    _said_waiting: set[str] = field(default_factory=set, repr=False)
    # Files whose job log already says a worker waits in place for another job's check, until their run ends.
    _said_held: set[str] = field(default_factory=set, repr=False)
    # For the job's last lines: files written per server name.
    _sent: dict[str, int] = field(default_factory=dict, repr=False)
    _summary_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    # How many files this job has already named with each job-log title (``note_title``): a second file with the
    # same title (two copies of one film) gets a short tell-apart, the first stays plain. A dict's ``get``/``[]=``
    # aren't atomic like a set's ``add``, so this one does take a lock.
    _titles_seen: dict[str, int] = field(default_factory=dict, repr=False)
    _titles_guard: threading.Lock = field(default_factory=threading.Lock, repr=False)
    # Files this job marked missing from disk (``take_missing``).
    _missing: int = field(default=0, repr=False)
    # Files whose busy row said this job tries again in a few minutes (``promise_busy_retry``).
    _busy_promised: set[str] = field(default_factory=set, repr=False)
    # Per file: how often this job held it to try again (``busy_hold``).
    _busy_holds: dict[str, int] = field(default_factory=dict, repr=False)

    def run_memo(self, canonical_path: str) -> dict[str, Any]:
        """Values the current run of a file reads once and reuses (a detector's folder listing and due answer).

        Args:
            canonical_path: The file being run.

        Returns:
            The run's memo, dropped when the run ends and after a detector ran. Outside a run of that file on this
            thread, a new empty dict every call, so nothing is kept.
        """
        with self._run_memos_guard:
            owner = self._run_memos.get(canonical_path)
        return owner[1] if owner is not None and owner[0] == threading.get_ident() else {}

    @contextmanager
    def _running(self, canonical_path: str) -> Iterator[None]:
        with self._run_memos_guard:
            self._run_memos[canonical_path] = (threading.get_ident(), {})
        try:
            with self.store.read_memo():  # the run reads each fact of the file once, until something is written
                yield
        finally:
            with self._run_memos_guard:
                self._run_memos.pop(canonical_path, None)

    def promise_busy_retry(self, canonical_path: str) -> bool:
        """Whether a file a busy database refused may be told this job tries again in a few minutes.

        Only when the job queues retries (``busy_writes_retried``), and for at most ``retry_file_cap`` files: the retry
        job takes those first (``busy_promised``), so no row promises a retry that a file past the cap won't get.

        Args:
            canonical_path: The file.

        Returns:
            True when the file has the promise (again, for a file that already had it).
        """
        if not self.busy_writes_retried:
            return False
        with self._summary_lock:
            if canonical_path not in self._busy_promised and len(self._busy_promised) >= self.retry_file_cap:
                return False
            self._busy_promised.add(canonical_path)
            return True

    def may_promise_busy_retry(self, canonical_path: str) -> bool:
        """Whether :meth:`promise_busy_retry` would promise this file a retry, without taking a promise.

        Args:
            canonical_path: The file.

        Returns:
            True when the job queues retries and the file has a promise already or one is left.
        """
        if not self.busy_writes_retried:
            return False
        with self._summary_lock:
            return canonical_path in self._busy_promised or len(self._busy_promised) < self.retry_file_cap

    def release_busy_retry(self, canonical_path: str) -> None:
        """Give back a file's retry promise (``promise_busy_retry``) that no retry will use.

        Args:
            canonical_path: The file.
        """
        with self._summary_lock:
            self._busy_promised.discard(canonical_path)

    def busy_promised(self) -> set[str]:
        """The files promised a retry (``promise_busy_retry``)."""
        with self._summary_lock:
            return set(self._busy_promised)

    def busy_holds_left(self, canonical_path: str) -> bool:
        """Whether a busy file would still be tried again inside this job (``busy_hold``).

        Args:
            canonical_path: The file.
        """
        with self._summary_lock:
            return self._busy_holds.get(canonical_path, 0) < BUSY_HOLDS

    def busy_hold(self, canonical_path: str, rows: list[dict]) -> float | None:
        """Take one of a finished run's holds for a file that has a retry promise and a busy row, and give back the
        promise of a held file that has no busy row any more.

        Args:
            canonical_path: The file.
            rows: The run's per-server rows.

        Returns:
            Seconds after which the job runs the file again, or None when this run is its last.
        """
        busy = has_busy_row(rows)
        with self._summary_lock:
            held = self._busy_holds.get(canonical_path, 0)
            if not busy:
                if held:
                    self._busy_promised.discard(canonical_path)
                return None
            if canonical_path not in self._busy_promised or held >= BUSY_HOLDS:
                return None
            self._busy_holds[canonical_path] = held + 1
        return BUSY_HOLD_S

    def busy_holds_taken(self, canonical_path: str) -> int:
        """How many holds ``busy_hold`` has given the file."""
        with self._summary_lock:
            return self._busy_holds.get(canonical_path, 0)

    def note_missing(self) -> None:
        """Count one file this job marked missing from disk (``missing.mark_if_missing``)."""
        with self._summary_lock:
            self._missing += 1

    def take_missing(self) -> int:
        """How many files this job marked missing from disk since the last call, and start counting again.

        Returns:
            The count.
        """
        with self._summary_lock:
            taken, self._missing = self._missing, 0
        return taken

    def _note_finished(self, rows: list[dict], *, counted: Collection[str] = ()) -> None:
        """Count one file's rows for the job's totals; the servers in ``counted`` (ids) already were, by the file's
        early publish."""
        with self._summary_lock:
            for row in rows:
                if row.get("server_id") in counted:
                    continue
                name = str(row.get("server_name") or row.get("server_id") or "")
                written = row.get("status") == ServerStatus.WRITTEN.value
                self._sent[name] = self._sent.get(name, 0) + int(written)

    def summary_lines(self, outcome: dict[str, int]) -> list[str]:
        """The lines a job ends its log with: the totals.

        Args:
            outcome: The job's file counts per outcome (files finished before a restart included).

        Returns:
            The lines, e.g. ``Done: 3 files · 2 sent to Plex · 1 nothing found``.
        """
        with self._summary_lock:
            sent = dict(self._sent)
        with self._budget_lock:
            skipped: dict[str, int] = {}
            for source, count in self._budget_exhausted.items():
                skipped[ONLINE_LABELS[source]] = skipped.get(ONLINE_LABELS[source], 0) + count
            for source, (_detail, count) in self._key_refused.items():
                skipped[ONLINE_LABELS[source]] = skipped.get(ONLINE_LABELS[source], 0) + count
        return [totals_line(outcome, sent, skipped)]

    def snapshot(self) -> dict[str, Any]:
        """The job's settled counts and promises, kept while it is parked; unfinished files are freshly checked.

        Never holds clients, capability caches, file locks or detectors. The key names are what a job parked before an
        update saved, so they stay as they are.

        Returns:
            JSON values for :meth:`restore`.
        """
        with self._budget_lock:
            budget_exhausted = {source.value: count for source, count in self._budget_exhausted.items()}
            key_refused = {source.value: refusal for source, refusal in self._key_refused.items()}
        with self._summary_lock:
            return {
                "decided_by": self.decided_by.snapshot(),
                "budget_exhausted": budget_exhausted,
                "key_refused": key_refused,
                "sent": dict(self._sent),
                "missing": self._missing,
                "busy_promised": sorted(self._busy_promised),
                "busy_holds": dict(self._busy_holds),
                "replaced_at_start": dict(self._replaced_at_start),
            }

    def restore(self, saved: Mapping[str, Any]) -> None:
        """Seed a fresh context with a parked job's :meth:`snapshot`, before any file is submitted.

        Args:
            saved: The snapshot; empty restores nothing.
        """
        self.decided_by.restore(saved.get("decided_by", {}))
        with self._budget_lock:
            self._budget_exhausted = {Source(key): value for key, value in saved.get("budget_exhausted", {}).items()}
            self._key_refused = {Source(key): tuple(value) for key, value in saved.get("key_refused", {}).items()}
        with self._summary_lock:
            self._busy_promised = set(saved.get("busy_promised", []))
            self._busy_holds = dict(saved.get("busy_holds", {}))
            self._sent = dict(saved.get("sent", {}))
            self._missing = int(saved.get("missing", 0))
            self._replaced_at_start = dict(saved.get("replaced_at_start", {}))
