"""Intro & Credits per-file pipeline.

owners → identity → kind → evidence in the user's source order (a normal run stops asking once every enabled type is
decided by more than chapters alone, but still reads a server never asked for the file; a forced re-detect asks every
source) →
decide from everything stored → store →
publish to each owner. ``check_item`` runs on the dispatcher's checking threads (no worker slot); it returns
None only when a registered local detector that needs a worker has to run (a type it can decide is undecided and its
answer is due, or its stored answer is from another version), which sends the item to a GPU/CPU worker where
``process_item`` runs the same steps plus the detectors. A detector that needs no worker runs right there, unless
another detector that has to run at the same source needs one: detectors at one source go to the worker together.
"""

from __future__ import annotations

import os
import stat
import threading
import time
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Any, cast

from loguru import logger

from ..config.paths import is_path_excluded
from ..ffprobe import (
    IMPLAUSIBLE_LENGTH_MS,
    ProbeError,
    ProbeStalledError,
    ProbeTimeoutError,
    ffprobe_path_for,
    probe_media,
)
from ..filesystem import disk_identity
from ..job_kinds import PRIORITY_LOW, ItemOutcome, KindHandlers
from ..jobs.worker import JOB_LOG_SKIP
from ..library_health.failures import NO_DURATION_MESSAGE, clear_failure, record_failure
from ..library_health.models import Feature
from ..plex_db.database import PART_LENGTH_AGENT_VERSION
from ..plex_db.locks import WAIT_CANCELLED, WAIT_SLICE_S, WORKER_BUSY_TIMEOUT_S
from ..plex_db.plan import ItemRecord
from ..processing.preview_sources import source_replaced_reason
from ..processing.types import ProcessableItem
from ..servers.base import PHOTO_LIBRARY_KIND, ServerConfig, ServerType, different_title
from ..servers.ownership import OwnershipMatch
from ..servers.registry import server_config_from_dict
from ..utils import log_swallowed, redact_secrets
from ..web.settings_manager import get_settings_manager
from . import share
from .audio.fingerprint import CHROMAPRINT_RETRY_S, ChromaprintState, chromaprint_state
from .audio.matcher import QUORUM
from .audio.season import (
    SeasonOpenings,
    SeasonReadAhead,
    copied_opening_unheard,
    frame_rate_of,
    is_utf8_name,
    known_titles,
    late_listings,
    late_titles_decided,
    late_titles_named,
    listed_opening_heard,
    listed_titles,
    listing_shifts,
    opening_plays_later,
    pictured_titles,
    season_audio_spec,
    season_intro_chapter_limit,
    season_opening_ends,
)
from .carry_over import ReadNow, carry_over, is_carried_over, previous_decisions
from .credits.detector import (
    CPU_RECHECK_PHASE,
    CUT_SHORT,
    credits_text_spec,
    file_credits_limits_ms,
    readable_end_from_reason,
)
from .credits.frames import gpu_failure_lines, tail_length_s
from .credits.textdet_helper import CHECK_RETRY_S, TextDetState, text_detection_state
from .decide import (
    AUDIO_OR_SERVER,
    DECIDE_RULES,
    DECIDE_RULES_VERSION,
    HEARD_OVER_LISTED_REASON,
    INTRO_END_TOLERANCE_MS,
    INTRO_RECAP_OVERLAP_REASON,
    KNOWN_PICTURES_REASON,
    KNOWN_TITLES_REASON,
    LISTED_TITLES_REASON,
    NAME_SHOWN_REASON,
    NO_EVIDENCE_REASON,
    SEASON_OPENING_TOLERANCE_MS,
    DecisionContext,
    DecisionStatus,
    FileLimits,
    FittedCandidates,
    TypeDecision,
    answer_outcomes,
    decide,
    episode_parts,
    file_clock_may_matter,
    fit_to_readable_end,
    heard_after_a_scene,
    is_short_opening,
    keep_published,
    kept_before_rule_change,
    late_intro,
    listed_opening_ends_ms,
    openings,
    resolve_end_ms,
    rests_on_a_disagreement,
    rests_on_an_intro_chapter,
    season_audio_overruled_chapter,
    unusable_server_marker,
    without_audio_openings,
)
from .external_ids import ServerIdentity, ids_from_path, is_extra, merge_ids, server_identity, show_folder
from .importers import imported_detail, importer_plugin
from .job_log import (
    ALREADY_DECIDED,
    EPISODE_ONLY_SOURCES,
    TIME_RANGE_DASH,
    RunNotes,
    ServerResult,
    chapter_names,
    clock,
    decided_line,
    display_name,
    done_line,
    file_start_line,
    file_title,
    gpu_failure_line,
    kept_types,
    last_seasons_audio_line,
    make_source_view,
    nothing_was_sent,
    path_year,
    published_first_line,
    read_corrected_line,
    read_result_line,
    reading_line,
    server_result_line,
    server_source_line,
    show_name,
    source_line,
    source_names,
    titled,
    totals_line,
    version_tag,
    worker_completed_line,
    worker_device,
    write_line,
)
from .locks import FILE_RUN_LOCKS
from .locks import KeyedLocks as _KeyedLocks
from .missing import adopt_moved, gone_now, mark_if_missing
from .models import (
    ONLINE_SOURCES,
    SEASON_AUDIO_SOURCES,
    SERVER_SOURCES,
    SOURCE_LABELS,
    STALE_SERVER_MARKERS_DETAIL,
    Candidate,
    FileIdentity,
    Marker,
    MarkerType,
    MediaIds,
    Source,
)
from .models import utcnow as _utcnow
from .outcomes import (
    EXTRAS_NOT_CHECKED,
    FILE_BUSY,
    LOOKUP_FAILED,
    NOT_IN_LIBRARY,
    OUTCOME_KEYS,
    PLEX_DB_BUSY,
    PLEX_PASS_UNKNOWN,
    READ_BACK_FAILED,
    REPLACED_OWN,
    STATE_BY_STATUS,
    VERIFY_LATER,
    FileOutcome,
    ServerStatus,
    file_outcome,
    is_kept_own,
    kept_note,
    kept_own_reason,
    replaced_own_note,
    replaced_stale_note,
    with_kept_note,
    with_sentence,
)
from .ownership import marker_matches, owning_servers
from .publishers.base import (
    LEGACY_NEXT_RUN,
    NEXT_RUN,
    RETRY_SOON,
    SERVER_MARKERS_OFF,
    Capability,
    CapabilityReport,
    DatabaseBusyError,
    ItemNotFoundError,
    MarkerPublisher,
    PublishError,
    PublishResult,
    Shown,
    StaleAnswer,
    cancellable_waits,
    same_times,
    wait_cancelled,
)
from .publishers.factory import publisher_for, supported_types_for
from .publishers.plex_db import STALE_READ_WAIT_S
from .publishers.plex_remote import agent_older_than
from .season_cache import SeasonCache
from .settings import GlobalMarkersSettings, ServerMarkersSettings, SourceSetting, get_global_settings, load_server
from .source_counts import DecidedByTally, decided_groups
from .sources import introdb, skipdb, theintrodb
from .sources.chapters import CHAPTER_RULES_VERSION, chapter_candidates
from .sources.introdb import IntroDbClient
from .sources.online import LookupResult, Refusal
from .sources.ratelimit import after_reset, capped_waits, get_limiter
from .sources.server_markers import (
    PLEX_CHECKED_SINCE,
    READER_VERSION,
    read_server_markers,
)
from .sources.skipdb import SkipDbClient
from .sources.theintrodb import TheIntroDbClient, episode_address
from .store import (
    DURATION_REMEASURE_VERSION,
    DecisionRow,
    EvidenceRow,
    FileRecord,
    ItemPublishStateRow,
    MarkerStore,
    PreviousDecision,
    get_marker_store,
)
from .titles import NO_TITLE, TITLE_CACHE, title_of
from .titles import look_up as look_up_title

NO_DATA_RETRY = timedelta(days=14)
# A library's first run stores most "no entry" answers within a day or two. Each file waits 0-14 more days on top, set
# by its id, so a later run doesn't find them all due at once and spend hours on 2-lookups-a-second rate limits.
NO_DATA_RETRY_SPREAD_DAYS = 14
# TheIntroDB's daily budget is small (1,000 lookups with a key) and whole shows are missing from it (talk shows, some
# anime): once this many episodes of a series got "no entry" and none an answer (nor any file of the show a stored
# one), the series isn't asked about for SERIES_NO_ENTRY_PAUSE from then; the next pause needs as many new "no entry"
# answers after it ends. A forced re-detect always asks (``MarkerStore.record_series_lookup``).
SERIES_NO_ENTRY_MISSES = 3
SERIES_NO_ENTRY_PAUSE = timedelta(days=7)
_SERIES_PAUSED_SOURCES = frozenset({Source.THEINTRODB})
# Servers detect their own markers on a schedule (Plex overnight), so "none there" is asked again a day later.
EMPTY_SERVER_MARKERS_RETRY = timedelta(days=1)
# Check servers asks a server again for a decided file it had no markers for once the answer is this old, a step further
# after each re-read that stays empty, and never after the last step (a server without detection of its own is asked 5
# times in a month).
RECHECK_AFTER = tuple(timedelta(days=days) for days in (1, 2, 4, 8, 16))
# A file replaced while it is analysed is detected again from scratch; one that keeps changing is being written.
MAX_ATTEMPTS = 3
# When the first re-measure rule (which took a video's end for a truncated film's length on every probe) reached users
# (dev merge e25c742d). A file probed from then on and never stamped may hold such a length
# (``duration_remeasure_stamp``).
OLD_RULE_SHIPPED_AT = datetime(2026, 12, 12, 23, 24, 38, tzinfo=UTC)
# How long a job reuses what it read of a season (its folders' listing, its files' stored facts) for the season's next
# episodes: a file added or replaced on disk meanwhile is seen at most this late.
SEASON_CACHE_TTL_S = 60.0
_ONLINE_LABELS = {source: SOURCE_LABELS[source] for source in ONLINE_SOURCES}
PARSER_VERSIONS = {
    Source.THEINTRODB: theintrodb.PARSER_VERSION,
    Source.INTRODB: introdb.PARSER_VERSION,
    Source.SKIPDB: skipdb.PARSER_VERSION,
}
_STORED_LOOKUPS = ("ok", "no_data")
_CHAPTERS_AND_SERVERS = frozenset({Source.CHAPTERS.value, *(s.value for s in SERVER_SOURCES)})
# An intro season audio decided alone (with the previous season's hint, or beside agreeing server markers): an online
# answer may still disagree and send it to review, so the sources keep being asked on their schedule.
_SEASON_AUDIO_AND_SERVERS = frozenset(s.value for s in AUDIO_OR_SERVER)
# Plex and Emby can't tell our markers from their own, and Plex shows one marker set per item across its versions, so
# their markers are never read back from an item we published to. Jellyfin's reader leaves ours out itself.
_ITEM_WIDE_MARKERS = frozenset({ServerType.PLEX, ServerType.EMBY})
# Servers where a plugin can import a crowd skip database into the server's own markers; Plex detects its own.
_IMPORTER_PLUGIN_SERVERS = frozenset({ServerType.JELLYFIN, ServerType.EMBY})
PLUGINS_UNKNOWN_DETAIL = "Couldn't read this server's plugins, so its markers aren't used"
# A Plex answer stored while Plex couldn't tell which of its markers were made for an earlier file (a node older
# than that answer, a busy database): counted as before, and asked again like an unusable answer until Plex can tell.
STALENESS_UNKNOWN_DETAIL = "Plex couldn't tell yet whether these markers were made for this file; asked again"
UNUSABLE_SERVER_MARKERS_DETAIL = (
    "Couldn't read this server's markers, they may describe another cut, or its library hides a type in Plex"
)
# What a reader older than ``PLEX_CHECKED_SINCE`` stored from a Plex server that shows our markers now: it can't be read
# again (Plex can't tell ours from its own), so it is never checked for markers made for an earlier file, and counts for
# nothing.
OURS_SHOWN_DETAIL = "This server shows our markers now; what an older version read from it isn't used"
# The same for a Plex item this file left nothing of ours on that may show ours all the same: another version's, or a
# type kept as Plex's own that can hold a marker of ours (``MarkerStore.published_to_item``). The reader skips it too.
OURS_ON_ITEM_DETAIL = "This server's item may show our markers now; what an older version read from it isn't used"
_CANCELLED = "cancelled by user"
NAME_NOT_UTF8_MESSAGE = "Couldn't read the file: its name isn't valid UTF-8. Rename the file, then run the job again"
# Outcomes of a file nothing was checked for: its job log line says which (``_log_closing``).
_NOTHING_CHECKED = frozenset(
    o.value for o in (FileOutcome.FILE_NOT_FOUND, FileOutcome.NO_OWNERS, FileOutcome.SOURCE_GONE)
)
# A ready Plex whose Plex Pass didn't answer (usually restarting): files within this long share the answer instead of
# each running the whole check (lock probe, Plex's HTTP connect with its retries, schema and library scans).
PLEX_PASS_UNKNOWN_TTL_S = 5.0
# Answers read from the saved settings alone: cheap, and wrong the moment the user saves, so never reused.
_SETTINGS_ANSWERS = frozenset({Capability.DISABLED, Capability.NEEDS_CONFIRMATION})
# The Inspector editor's publish (``publish_now``) runs inside a web request on one of eight gunicorn threads, so it is
# bounded. Each server's own HTTP calls are capped by ``ServerConfig.timeout``, which the route shortens
# to this.
PUBLISH_NOW_SERVER_TIMEOUT_S = 8
# Plex waits on locks, not on HTTP, so its own bound is separate: ``plex_db.locks.BUSY_TIMEOUT_S`` is a job's
# 120 s wait, which alone outlasts the gate below. The publish-now path gives the database locks the same bound the
# servers' HTTP calls get, so one busy Plex can't hold a web thread for minutes.
PUBLISH_NOW_DB_WAIT_S = float(PUBLISH_NOW_SERVER_TIMEOUT_S)
# A START GATE, not a cancellation: a server the fan-out hasn't STARTED by then isn't started at all. It stops one
# unreachable server from multiplying into one wait per server; it cannot cut a server's call short once it began.
PUBLISH_NOW_DEADLINE_S = 25.0
# How long it waits for a job that is running the same file. A run can take minutes, so it gives up almost at once.
PUBLISH_NOW_LOCK_WAIT_S = 2.0
# The longest a worker-stage online lookup waits for its source's next request slot (``ratelimit.capped_waits``): the
# worker holds a GPU or CPU worker previews need, so a slot taken by another request's spacing (0.5 s at most) is waited
# for, and a longer wait (a 429 block, a queue of requests) is refused: nothing is stored, so the next job that runs the
# file asks again (the weekly online re-check only lists files a source answered "no entry" for). The checking stage,
# which holds no worker, keeps the limiter's own wait.
WORKER_LOOKUP_WAIT_S = 1.0
PUBLISH_DEADLINE_MESSAGE = "Couldn't publish to this server in time; the next Intro & Credits job publishes it"
# Not "that run publishes it": a job that already read the markers publishes the pre-save answer, and the run after
# it puts the user's marker there (the file's publish basis no longer matches, so it is written again).
PUBLISH_BUSY_MESSAGE = "Intro & Credits is running for this file; the next job publishes your marker"
ITEM_WAIT_CANCELLED = "Stopped waiting to publish this item: the job was cancelled"

LocalDetector = Callable[..., "DetectorAnswer"]


def _no_phase(_text: str) -> None:
    return None


class DetectorUnavailableError(Exception):
    """A local detector couldn't answer this time (its tool failed, the job was cancelled). No answer is stored for it,
    so the next run asks it again, unless the detector itself gives up at once there (credit text on a file that timed
    out lately or was found cut short).

    Attributes:
        this_file: The detector's read of this file itself failed (a frame decode error, a file cut short, a timeout or
            stall reading it): the file's result says so (``_read_failure``). False for whatever else stopped the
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
    """

    candidates: tuple[Candidate, ...]
    signature: str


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
            remaining_s)``, which each FFmpeg run of the detector reports its own step through
            (:class:`.progress.StepProgress`); None on the checking thread.
        stores: Sources its candidates are stored under, each candidate under its own ``source``; empty = ``source``.
        version: Stored with its answer; an answer from another version is asked again, even for decided types.
        version_of: ``version_of(file, ctx)``: the version for this file when it depends on the file or the settings
            (credit text: the window the user chose for the file's kind); None: ``version``.
        version_step: What part of a stored version is the detector's own: it is compared modulo this, 0 compares it
            whole (credit text stores the user's window above it, as ``versions.AnswerVersion.version_step``).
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
            (``_keep_published_before_rule_change``).
    """

    source: Source
    types: frozenset[MarkerType]
    detect: LocalDetector
    stores: frozenset[Source] = frozenset()
    version: int = 1
    version_of: Callable[[FileRecord, PipelineContext], int] | None = None
    version_step: int = 0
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
            user's own setting changed (``_answer_counts_as_current``).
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
            detector, any state but UNKNOWN keeps stored season audio answers from helping decide (``_decide``);
            UNKNOWN (ffmpeg didn't answer) still registers no detector, but stored answers count as if it were there.
        credits_text: What the job's check for credit text detection found. ABSENT keeps stored credits text answers
            from helping decide (they may still leave a type undecided); UNKNOWN (the check didn't answer) registers no
            detector, but stored answers count as if it were there.
        decided_by: Files per marker type and source group this job decided; a file counts once its run reaches
            publishing and doesn't fail (the job summary's "Decided by" counts).
        db_timeout_s: The longest Plex's publisher waits for the database locks in one check or write; None leaves it
            at ``plex_db.locks.BUSY_TIMEOUT_S``. ``publish_now`` shortens it, since that wait alone outlasts the
            deadline a web request may take.
        busy_writes_retried: The job queues a retry for a file whose write gave up on a busy database, or that another
            job kept running past a worker's wait for it, so its row says this job tries again in a few minutes rather
            than on the next run (``job_runner``), for up to ``retry_file_cap`` files (``promise_busy_retry``).
        retry_file_cap: The most files one retry job takes (``job_runner.MAX_RETRY_FILES``).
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
    # Server ids whose Plex can never tell on this job which of its markers were made for an earlier file (a node
    # older than that answer, ``StaleAnswer.NEVER_KNOWN``): not asked again for the job's other files.
    # A set's add and membership test are atomic under the GIL, so the check threads share it without a lock.
    _stale_unanswerable: set[str] = field(default_factory=set, repr=False)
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
    # Per file of this job: its stored answers (``_answer_key``) when the job's first stage of it began, dropped with
    # the file's outcome like ``_run_notes``: a rule-only re-decide tells a new or changed answer from one this job only
    # stored again (``_keep_published_before_rule_change``).
    _answers_before: dict[str, frozenset[tuple]] = field(default_factory=dict, repr=False)
    # Per file of this job, set and dropped with ``_answers_before``: whether the file on disk was another than the one
    # stored when the job's first stage of it began. The checking stage stores the new file before it hands it to a
    # worker, so the worker's stage can't tell on its own that it publishes a replaced file (``VERIFY_LATER``).
    _replaced_at_start: dict[str, bool] = field(default_factory=dict, repr=False)
    # For the job's last lines: files written per server name.
    _sent: dict[str, int] = field(default_factory=dict, repr=False)
    _summary_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    # How many files this job has already named with each job-log title (``_note_title``): a second file with the
    # same title (two copies of one film) gets a short tell-apart, the first stays plain. A dict's ``get``/``[]=``
    # aren't atomic like a set's ``add``, so this one does take a lock.
    _titles_seen: dict[str, int] = field(default_factory=dict, repr=False)
    _titles_guard: threading.Lock = field(default_factory=threading.Lock, repr=False)
    # Files this job marked missing from disk (``take_missing``).
    _missing: int = field(default=0, repr=False)
    # Files whose busy row said this job tries again in a few minutes (``promise_busy_retry``).
    _busy_promised: set[str] = field(default_factory=set, repr=False)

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
                skipped[_ONLINE_LABELS[source]] = skipped.get(_ONLINE_LABELS[source], 0) + count
            for source, (_detail, count) in self._key_refused.items():
                skipped[_ONLINE_LABELS[source]] = skipped.get(_ONLINE_LABELS[source], 0) + count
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
            self._sent = dict(saved.get("sent", {}))
            self._missing = int(saved.get("missing", 0))
            self._replaced_at_start = dict(saved.get("replaced_at_start", {}))


@dataclass(frozen=True)
class _Owning:
    """An enabled server with at least one library holding the file (Intro & Credits may be off there)."""

    server: Any
    config: ServerConfig
    matches: tuple[OwnershipMatch, ...]

    def item_library_ids(self) -> list[str]:
        """The libraries whose item gets the markers: all that hold the file except photo libraries."""
        photo = {lib.id for lib in self.config.libraries if lib.kind == PHOTO_LIBRARY_KIND}
        return [m.library_id for m in self.matches if m.library_id not in photo]


# A job's whole run of one file (``locks.FILE_RUN_LOCKS``).
_PATH_LOCKS = FILE_RUN_LOCKS
# How long a worker waits for a file's run lock between asking whether to stop waiting.
_PATH_LOCK_SLICE_S = 0.5
# The longest a worker waits for a file another job is running when its own job retries the file a few minutes later:
# the worker holds a GPU or CPU worker previews need, and the other run may take minutes (a season step) or be paused.
WORKER_FILE_WAIT_S = 60.0
# The longest it waits when no retry can be promised: long enough for any running file (a season step), but a worker
# must never wait out another job paused for hours (the file goes to the next run instead).
WORKER_FILE_WAIT_NO_RETRY_S = 900.0
FILE_BUSY_MESSAGE = "Another Intro & Credits job is running this file"

# The run lock holders' freeze checks (``PipelineContext.freeze_check`` of a worker's run), so a waiter can tell a
# holder stopped where it is (Pause all, its schedule's stop time) from one still running.
_FILE_RUN_HOLDERS: dict[str, Callable[[], bool]] = {}
_FILE_RUN_HOLDERS_GUARD = threading.Lock()


def _holder_frozen(path: str, logged: set[str]) -> bool:
    """Whether the run holding ``path``'s lock is frozen: it keeps the file until its job resumes.

    Args:
        path: The file.
        logged: The errors of its freeze check this wait has logged, added to in place: a waiter asks twice a second.
    """
    with _FILE_RUN_HOLDERS_GUARD:
        frozen = _FILE_RUN_HOLDERS.get(path)
    try:
        return bool(frozen is not None and frozen())
    except Exception as exc:  # another job's check failing must not end this job's run
        error = type(exc).__name__
        if error not in logged:
            logged.add(error)
            log_swallowed(
                "DEBUG",
                "Couldn't tell whether the job running {} is paused: {!r}",
                os.path.basename(path),
                exc,
                exc=exc,
            )
        return False


@contextmanager
def _file_run_lock(
    path: str,
    *,
    wait_s: float | None,
    stop: Callable[[float], bool],
    frozen: Callable[[], bool] | None = None,
) -> Iterator[bool]:
    """Hold a file's run lock (``_PATH_LOCKS``) for the block; yields whether it is held.

    Another job's worker can hold it for minutes. The checking stage doesn't wait for it (``wait_s`` 0): the file goes
    to a worker, as a preview check hands on a file it can't finish, and the checking thread is free for the job's other
    files. A worker waits for it in slices, until ``wait_s`` runs out or ``stop`` says so.

    Args:
        path: The file.
        wait_s: The longest wait; 0 tries once, None waits until ``stop``.
        stop: Asked between slices with the seconds waited so far; True gives up.
        frozen: The holder's freeze check while it holds the lock (``_holder_frozen``); None: never frozen.

    Yields:
        True while holding the lock; False when it wasn't taken.
    """
    started = time.monotonic()
    deadline = None if wait_s is None else started + wait_s
    while True:
        left = (
            _PATH_LOCK_SLICE_S if deadline is None else max(0.0, min(_PATH_LOCK_SLICE_S, deadline - time.monotonic()))
        )
        with _PATH_LOCKS.try_hold(path, left) as held:
            if not held and deadline is not None and time.monotonic() >= deadline:
                # Out of time (the check stage tries once): nothing to ask ``stop``, which may take a retry promise.
                yield False
                return
            if held:
                if frozen is not None:
                    with _FILE_RUN_HOLDERS_GUARD:
                        _FILE_RUN_HOLDERS[path] = frozen
                try:
                    yield True
                finally:
                    if frozen is not None:
                        with _FILE_RUN_HOLDERS_GUARD:
                            _FILE_RUN_HOLDERS.pop(path, None)
                return
            if stop(time.monotonic() - started):
                yield False
                return


def _run_by_another_job(item: ProcessableItem, ctx: PipelineContext, *, retried: bool) -> ItemOutcome:
    """The outcome of a file a worker gave back because another job kept running it (``_run``): every server the job
    publishes it to waits (``FILE_BUSY``), for the job's retry when it promised one, else for the next run. Nothing
    about the file was read or stored (a file the checking stage already sent never gets here: ``_run`` ends it
    published).

    Args:
        item: The file.
        ctx: The job's context.
        retried: Whether the job promised the file a retry (``PipelineContext.promise_busy_retry``).

    Returns:
        The file's outcome.
    """
    path = item.canonical_path
    owners = _publishing_owners(item, ctx)
    if isinstance(owners, ItemOutcome):
        return owners
    message = f"{FILE_BUSY_MESSAGE}; {RETRY_SOON if retried else NEXT_RUN}"
    logger.info("{}: {}", os.path.basename(path), message)
    rows = [_row(owner.config, "", ServerStatus.WAITING, message, path, reason_code=FILE_BUSY) for owner in owners]
    return ItemOutcome(FileOutcome.WAITING.value, message, rows)


def _probed_while_old_rule_ran(store: MarkerStore, file_id: int) -> bool:
    """Whether the file's last probe (when its chapters were stored) was at or after ``OLD_RULE_SHIPPED_AT``."""
    probed = store.evidence_fetched_at(file_id, Source.CHAPTERS)
    if probed is None:
        return False
    return (probed if probed.tzinfo else probed.replace(tzinfo=UTC)) >= OLD_RULE_SHIPPED_AT


def _forget_run(ctx: PipelineContext, path: str) -> None:
    """Drop what the job kept about a file's run between its stages, once the file has its outcome."""
    ctx._refreshed.pop(path, None)
    ctx._pending_skips.pop(path, None)
    ctx._run_notes.pop(path, None)
    ctx._answers_before.pop(path, None)
    ctx._replaced_at_start.pop(path, None)
    ctx._fitted_logged.pop(path, None)


# Versions of one Plex item run on different threads under different path locks. Each publish reads what is ours on
# the item, writes, and records the result; another version's publish in between would leave that record wrong and
# our markers on the item untracked.
_ITEM_LOCKS = _KeyedLocks()


class _FileChangedError(Exception):
    """The file on disk no longer has the identity that was analysed."""


class _ItemBusyError(Exception):
    """The wait for another publish of the same server item was given up: the job was cancelled, or it ran past the
    publish's database wait."""


class _ItemServers:
    """The owning servers of one file, asked for item ids, external ids and markers at most once each."""

    def __init__(
        self, item: ProcessableItem, owning: list[_Owning], cancel_check: Callable[[], bool] | None = None
    ) -> None:
        self._path = item.canonical_path
        # The job's cancel, for the database reads made on the file's behalf before detection.
        self.cancel_check = cancel_check
        # A hint for a file a photo library holds too can be that library's copy, so such a file is looked up instead.
        looked_up = {o.config.id for o in owning if len(o.item_library_ids()) < len(o.matches)}
        self._hints = {sid: hint for sid, hint in (item.item_id_by_server or {}).items() if sid not in looked_up}
        self.owning = owning
        self._item_ids: dict[str, str | None] = {}
        # Why a server couldn't be asked for the file: not the same as it not having the file.
        self._lookup_errors: dict[str, str] = {}
        self._asked_ids = False
        self._server_ids: MediaIds | None = None
        self._title: tuple[str | None, object] = NO_TITLE
        self._original_title: str | None = None
        self._identity: ServerIdentity | None = None
        self._markers: dict[str, list[Candidate] | None] = {}
        self._parts: dict[str, dict[str, list[int | None] | None]] = {}
        self._stale: dict[str, frozenset[MarkerType] | None] = {}

    def item_id(self, owner: _Owning) -> str | None:
        """The server's item id for this file (hint first); None when the server doesn't have it (yet) or couldn't be
        asked (``lookup_error`` then says why).

        Looked up in the libraries that hold the file (``_Owning.item_library_ids``): Plex otherwise searches only
        libraries with previews on.
        """
        sid = owner.config.id
        if sid not in self._item_ids:
            hint = self._hints.get(sid)
            if hint:
                self._item_ids[sid] = str(hint)
            else:
                try:
                    self._item_ids[sid] = owner.server.find_item_id(self._path, library_ids=owner.item_library_ids())
                except Exception as exc:
                    why = redact_secrets(str(exc))
                    logger.warning("Couldn't ask {} for {}: {}", owner.config.name, self._path, why)
                    self._lookup_errors[sid] = why
                    self._item_ids[sid] = None
        return self._item_ids[sid]

    def lookup_error(self, owner: _Owning) -> str | None:
        """Why ``item_id`` couldn't ask this server; None when it answered."""
        return self._lookup_errors.get(owner.config.id)

    def server_ids(self) -> MediaIds | None:
        """External ids from the first owning server that answers, or None when none could."""
        if not self._asked_ids:
            self._asked_ids = True
            for owner in self.owning:
                item_id = self.item_id(owner)
                if not item_id:
                    continue
                try:
                    raw = owner.server.get_external_ids(item_id)
                except Exception as exc:
                    log_swallowed(
                        "DEBUG", "External ids from {} failed for {}: {}", owner.config.name, self._path, exc, exc=exc
                    )
                    continue
                if isinstance(raw, dict):
                    self._identity = server_identity(raw)
                    self._server_ids = self._identity.ids
                    self._title = title_of(raw)
                    self._original_title = different_title(raw.get("original_title"), self._title[0] or "")
                    break
        return self._server_ids

    def answered_identity(self) -> ServerIdentity | None:
        """The ids, episode id and order in the external ids answer this run already has; None without one."""
        return self._identity

    def answered_original_title(self) -> str | None:
        """The film's original-language title in the external ids answer this run already has; None without one."""
        return self._original_title

    def answered_title(self) -> tuple[str | None, object] | None:
        """The title and year in the external ids answer this run already has, without asking.

        Returns:
            ``(title, year)``; ``titles.NO_TITLE`` when the run asked and no server gave a title; None when the run
            didn't ask.
        """
        return self._title if self._asked_ids else None

    def title_asks(self, owners: Iterable[_Owning]) -> list[Callable[..., object]]:
        """Per publishing owner whose item id for the file this run already knows (a hint, or looked up for another
        step), a call for its external ids answer; a server whose id isn't known yet isn't asked for it.

        The id is never searched for here: ``resolve_remote_path_to_item_id`` writes ``self._item_ids`` with no
        lock, so calling it from the title lookup while the file's own thread might be doing the same for the same
        server races -- whichever finishes last wins, even if it found nothing, which once cost a file its real
        item id and turned it FAILED/WAITING for reasons that had nothing to do with its markers. Naming the file
        is not worth that: without an id already at hand, it's simply named by its file name.
        """
        asks: list[Callable[..., object]] = []
        for owner in owners:
            item_id = self._item_ids.get(owner.config.id) or self._hints.get(owner.config.id)
            if item_id:
                asks.append(lambda server=owner.server, item_id=str(item_id): server.get_external_ids(item_id))
        return asks

    def markers(self, owner: _Owning, item_id: str, duration_ms: int | None) -> list[Candidate] | None:
        """The server's markers for this file (``read_server_markers``), read at most once per run.

        The check for types every server keeps its own markers of runs before the evidence read, so the two share one
        answer. None: they couldn't be read, or may describe another cut.
        """
        sid = owner.config.id
        if sid not in self._markers:
            server = _PartsKept(owner.server, self._parts.setdefault(sid, {}))
            try:
                self._markers[sid] = read_server_markers(
                    server, owner.config, item_id, duration_ms=duration_ms, canonical_path=self._path
                )
            except Exception as exc:
                log_swallowed(
                    "DEBUG", "Reading markers on {} failed for {}: {}", owner.config.name, self._path, exc, exc=exc
                )
                self._markers[sid] = None
        return self._markers[sid]

    def stale_types(
        self, owner: _Owning, read: Callable[[], frozenset[MarkerType] | None]
    ) -> frozenset[MarkerType] | None:
        """The types whose own markers the server shows for this file were made for an earlier file at its path, read
        at most once per run (``read``); None when the server can't tell."""
        sid = owner.config.id
        if sid not in self._stale:
            self._stale[sid] = read()
        return self._stale[sid]

    def part_count(self, owner: _Owning, item_id: str) -> int | None:
        """How many parts the server's item has across its versions (Plex), as the markers read got them; None when
        that read got no answer."""
        durations = self._parts.get(owner.config.id, {}).get(item_id)
        return len(durations) if durations else None


class _PartsKept:
    """A server client whose ``get_part_durations`` answers are kept, so the markers read's request is asked once.

    The markers read hands back the part durations from its own response, so a file asks Plex once, not twice.
    """

    def __init__(self, server: Any, kept: dict[str, list[int | None] | None]) -> None:
        self._server = server
        self._kept = kept

    def __getattr__(self, name: str) -> Any:
        return getattr(self._server, name)

    def get_markers(self, item_id: str, **kwargs: Any) -> list[dict] | None:
        seen: dict[str, list[int | None]] = {}
        rows = self._server.get_markers(item_id, part_durations=seen, **kwargs)
        if item_id in seen:
            self._kept.setdefault(item_id, seen[item_id])
        return rows

    def get_part_durations(self, item_id: str) -> list[int | None] | None:
        if item_id not in self._kept:
            self._kept[item_id] = self._server.get_part_durations(item_id)
        return self._kept[item_id]


def build_clients(settings: GlobalMarkersSettings, store: MarkerStore | None = None) -> dict[str, Any]:
    """Online clients for the enabled online sources.

    Args:
        settings: Global detection settings.
        store: The marker store. With it TheIntroDB's answers leave out rows that are only this app's own sent spans.

    Returns:
        Client per enabled online source id.
    """
    clients: dict[str, Any] = {}
    if settings.source_enabled("theintrodb"):
        clients["theintrodb"] = TheIntroDbClient(
            cast(SourceSetting, settings.source("theintrodb")).api_key,
            own_sent=store.sent_share_spans if store is not None else None,
        )
    if settings.source_enabled("introdb"):
        clients["introdb"] = IntroDbClient()
    if settings.source_enabled("skipdb"):
        clients["skipdb"] = SkipDbClient()
    return clients


def default_local_detectors(
    settings: GlobalMarkersSettings,
    config: Any,
    chromaprint: ChromaprintState = ChromaprintState.ABSENT,
    credits_text: TextDetState = TextDetState.ABSENT,
) -> tuple[LocalDetectorSpec, ...]:
    """The local detectors a job uses: season audio when its source is on and an ffmpeg with chromaprint exists, and
    credit text when its source and credits detection are on and text detection can run here.

    Args:
        settings: Global detection settings.
        config: The job's ``Config`` (its ``ffmpeg_path``).
        chromaprint: The job's :func:`chromaprint_state`, for the warning when no detector can be registered.
        credits_text: The job's :func:`text_detection_state`, for the same reason.

    Returns:
        The detector specs, in no particular order (the pipeline runs them at their source's place).
    """
    detectors: list[LocalDetectorSpec] = []
    if settings.source_enabled(Source.SEASON_AUDIO.value):
        spec = season_audio_spec(getattr(config, "ffmpeg_path", None))
        if spec is not None:
            detectors.append(spec)
        elif chromaprint is ChromaprintState.UNKNOWN:
            logger.warning(
                "Season audio is on, but FFmpeg didn't answer the chromaprint check. No episode is matched "
                "by this job. Saved season audio answers still count, and FFmpeg is checked again in "
                f"{round(CHROMAPRINT_RETRY_S / 60)} minutes."
            )
        else:
            logger.warning(
                "Season audio is on, but this FFmpeg has no chromaprint support, so TV intros come from the other "
                "sources only."
            )
    if settings.reads_credit_text:
        if credits_text is TextDetState.AVAILABLE:
            detectors.append(credits_text_spec())
        elif credits_text is TextDetState.UNKNOWN:
            logger.warning(
                "Credit text is on, but the text detection check didn't answer. This job reads no credit "
                "text. Saved credit text answers still count, and the check runs again in "
                f"{round(CHECK_RETRY_S / 60)} minutes."
            )
        else:
            logger.warning(
                "Credit text is on, but text detection isn't available here (the reason is in Settings → Intro & "
                "Credits). Credits come from the other sources only."
            )
    return tuple(detectors)


def run_detector_checks(
    ffmpeg_path: str | None, settings: GlobalMarkersSettings | None = None
) -> tuple[ChromaprintState, TextDetState]:
    """The checks that decide which local detectors a job registers, for the sources turned on now.

    Whether an ffmpeg with chromaprint exists (only while season audio is on) and whether credit text detection can run
    here (only while credits and credit text are on). Each answer is kept for the process (one that didn't come is asked
    again 10 minutes later), so only the first job pays for them; the job runner calls this before its job takes a gate
    slot, and :func:`build_context` again after it.

    Args:
        ffmpeg_path: The configured ffmpeg (None: the candidates ``fingerprint.chromaprint_state`` looks at anyway).
        settings: The detection settings (default: the saved ones).

    Returns:
        ``(chromaprint, credits_text)``; ABSENT for a source that is off.
    """
    settings = settings or get_global_settings()
    chromaprint = (
        chromaprint_state(ffmpeg_path)
        if settings.source_enabled(Source.SEASON_AUDIO.value)
        else ChromaprintState.ABSENT
    )
    credits_text = text_detection_state() if settings.reads_credit_text else TextDetState.ABSENT
    return chromaprint, credits_text


def build_context(
    *,
    registry: Any,
    config: Any,
    priority: int | Callable[[], int],
    force: bool = False,
    recheck_empty_server_markers: bool = False,
    redo_older: bool = False,
) -> PipelineContext:
    """Context from live settings (used by the job runner).

    Also runs the checks that decide which local detectors the job registers: whether an ffmpeg with chromaprint
    exists (only while season audio is on) and whether credit text detection can run here (only while credits and
    credit text are on). Each answer is kept for the process (one that didn't come is asked again 10 minutes later),
    so usually only the first job pays for it: ffmpeg listing its muxers, and a subprocess that loads the text
    detection model.

    Args:
        registry: The job's ``ServerRegistry``.
        config: The job's ``Config``.
        priority: The job's priority, or a callable returning its current value.
        force: Re-detect.
        recheck_empty_server_markers: Check servers (``PipelineContext.recheck_empty_server_markers``).
        redo_older: Redo the answers an earlier version of the code made (``PipelineContext.redo_older``).

    Returns:
        A context for one job.
    """
    settings = get_global_settings()
    store = get_marker_store()
    ffmpeg_path = getattr(config, "ffmpeg_path", None)
    chromaprint, credits_text = run_detector_checks(ffmpeg_path, settings)
    return PipelineContext(
        registry=registry,
        config=config,
        settings=settings,
        store=store,
        priority=priority if callable(priority) else (lambda: priority),
        ffprobe=ffprobe_path_for(ffmpeg_path),
        force=force,
        redo_older=redo_older,
        clients=build_clients(settings, store),
        local_detectors=default_local_detectors(settings, config, chromaprint, credits_text),
        recheck_empty_server_markers=recheck_empty_server_markers,
        chromaprint=chromaprint,
        credits_text=credits_text,
        seasons=SeasonCache(ttl_s=SEASON_CACHE_TTL_S),
    )


def markers_for_path(store: MarkerStore, canonical_path: str) -> dict[MarkerType, tuple[Marker, ...]] | None:
    """Decided markers for another local file (Plex multi-version agreement).

    Args:
        store: The markers store.
        canonical_path: Local path of the other file.

    Returns:
        Its markers by type (``{}`` = decided, nothing to show), or None when it was never decided or the file on disk
        is no longer the one that was decided (replaced or gone).
    """
    rec = store.get_file(canonical_path)
    if rec is None or not store.get_decisions(rec.id) or identity_changed(rec):
        return None
    return store.get_markers(rec.id)


def item_record_for(store: MarkerStore, server_id: str, item_id: str) -> ItemRecord | None:
    """markers.db's record of what this app last wrote to a server item (Plex: an item sharing another's file).

    Args:
        store: The markers store.
        server_id: The server.
        item_id: The server's item id.

    Returns:
        Its markers, kept types and version files; None when this app has no written record of it.
    """
    row = store.get_item_publish_state(server_id, item_id)
    if row is None or row.status != "written":
        return None
    return ItemRecord(list(row.markers), row.kept_types, row.item_files)


def _owning_servers(item: ProcessableItem, ctx: PipelineContext) -> list[_Owning]:
    return [
        _Owning(server, cfg, tuple(matches))
        for cfg, server, matches in owning_servers(item.canonical_path, ctx.registry)
    ]


def _marker_owners(owning: list[_Owning], canonical_path: str, pin: str | None = None) -> list[_Owning]:
    keep = marker_matches(canonical_path, [owner.config for owner in owning])
    return [owner for owner in owning if owner.config.id in keep and pin in (None, owner.config.id)]


def _job_pin(ctx: PipelineContext) -> str | None:
    """The one server the job publishes to (``config.server_id_filter``, set from its pin by the job runner), as a
    preview job's ``resolve_per_item_pin`` reads it; None for every server with Intro & Credits on."""
    pin = getattr(ctx.config, "server_id_filter", None)
    return pin if isinstance(pin, str) and pin else None


def _publishing_owners(
    item: ProcessableItem, ctx: PipelineContext, owning: list[_Owning] | None = None
) -> list[_Owning] | ItemOutcome:
    """The servers the job publishes this file's markers to (its pin's only, for a pinned job), or the file's
    ``NO_OWNERS`` outcome when there are none.

    Args:
        item: The file.
        ctx: The job's context.
        owning: The file's owning servers when the caller has them (``_owning_servers``).

    Returns:
        The owners, or the outcome that says why there are none.
    """
    pin = _job_pin(ctx)
    if owning is None:
        owning = _owning_servers(item, ctx)
    owners = _marker_owners(owning, item.canonical_path, pin)
    if owners:
        return owners
    if pin:
        pinned = ctx.registry.get_config(pin)
        name = pinned.name if pinned is not None and pinned.name else pin
        return ItemOutcome(
            FileOutcome.NO_OWNERS.value,
            f"This job publishes to {name} only, and {name} doesn't have Intro & Credits turned on for this file",
        )
    return ItemOutcome(FileOutcome.NO_OWNERS.value, "No server with Intro & Credits turned on has this file")


def _resolve_kind(
    path_ids: MediaIds, servers: _ItemServers, known_kind: str | None
) -> tuple[MediaIds, bool, str | None]:
    """Ids to detect with, whether online sources may be asked with them, and a newly confirmed kind to remember.

    A path "movie" can be a show folder with only a tmdb/imdb id holding a file without SxxEyy, so the owning server's
    kind wins. The kind a server gave for this version of the file is reused without asking again (ids still come
    from the server when a lookup needs them). When no server can answer the path kind stays, but online sources are
    not asked: TMDB movie and TV ids share numbers, and an answer stored for the wrong title would be kept for good.
    A later run asks again.
    """
    if path_ids.is_episode:
        return path_ids, True, None
    if known_kind is not None:
        ids = _ids_of_known_kind(path_ids, known_kind)
        return ids, ids.kind in ("movie", "episode"), None
    answer = servers.server_ids()
    if answer is None:
        return path_ids, False, None
    ids = merge_ids(path_ids, answer) if path_ids.kind == "movie" and answer.kind == "movie" else answer
    return ids, ids.kind in ("movie", "episode"), answer.kind


def _ids_of_known_kind(path_ids: MediaIds, known_kind: str) -> MediaIds:
    if known_kind == "movie" and path_ids.kind == "movie":
        return path_ids
    return MediaIds(known_kind) if known_kind in ("movie", "episode") else MediaIds()


def _lookup_ids(ids: MediaIds, servers: _ItemServers) -> MediaIds:
    """Complete ids from the server when they lack the imdb id most sources need (same kind only)."""
    if ids.kind in ("movie", "episode") and not ids.imdb:
        answer = servers.server_ids()
        if answer is not None and answer.kind == ids.kind:
            return merge_ids(ids, answer)
    return ids


def _enabled_types(settings: GlobalMarkersSettings, ids: MediaIds) -> frozenset[MarkerType]:
    """The types detection decides for a file. A preview is never one: it comes only from the user's own edit."""
    types = set()
    if settings.detect_credits:
        types.add(MarkerType.CREDITS)
    # Intros and recaps exist for TV episodes only: an "Opening" chapter in a movie is a scene.
    if ids.is_episode:
        if settings.detect_intro:
            types.add(MarkerType.INTRO)
        if settings.detect_recap:
            types.add(MarkerType.RECAP)
    return frozenset(types)


def _needs_lookup(ctx: PipelineContext, rec: FileRecord, source: Source, refresh: bool) -> bool:
    fetched = ctx.store.evidence_fetched_at(rec.id, source)
    if fetched is None or refresh or ctx.store.evidence_version(rec.id, source) != PARSER_VERSIONS[source]:
        return True
    rows = [r for r in ctx.store.evidence_rows(rec.id) if r.source is source and r.origin == ""]
    return all(r.type is None for r in rows) and ctx.now() - fetched > no_data_retry(rec.id)


def no_data_retry(file_id: int) -> timedelta:
    """How old a file's stored "no entry" gets before its source is asked again: 14 to 28 days, fixed per file.

    Args:
        file_id: The file's ``files`` row id.

    Returns:
        The file's re-ask age.
    """
    return NO_DATA_RETRY + timedelta(days=file_id % (NO_DATA_RETRY_SPREAD_DAYS + 1))


# Sources without a switch of their own, each ranked right after the source whose switch they ride on.
_RIDERS = {
    Source.SERVER_MARKERS.value: Source.SERVER_MARKERS_IMPORTED.value,
    Source.SEASON_AUDIO.value: Source.SEASON_AUDIO_PREVIOUS.value,
}
# Sources whose answers only a local detector makes (the previous-season hint included).
_LOCAL_DETECTOR_SOURCES = SEASON_AUDIO_SOURCES | {Source.CREDITS_TEXT}


def _frame_rate(
    ctx: PipelineContext, rec: FileRecord, evidence: Iterable[Candidate], order: tuple[str, ...]
) -> float | None:
    """The frame rate decisions read online times on the file's clock by (``decide`` rule 12): the stored one, read
    first for a file stored before frame rates were (``season.frame_rate_of``) only when, among the evidence of the
    sources in ``order`` (the ones turned on), an answer that may be timed on another release has a candidate of its
    type from another source to agree with (``decide.file_clock_may_matter``). A server marker made for an earlier file
    (``Candidate.stale``) isn't one: decide drops it before reading any clock. Season audio reads the rate it needs
    itself."""
    if file_clock_may_matter((c for c in evidence if c.source.value in order and not c.stale), rec.duration_ms or 0):
        return frame_rate_of(ctx, rec)
    return ctx.store.get_frame_rate(rec.id)[1]


def _decision_order(settings: GlobalMarkersSettings) -> tuple[str, ...]:
    """Enabled sources in the user's order; importer-plugin copies ride on the server-markers switch and the
    previous-season hint on the season-audio switch, each ranked right after its switch."""
    order: list[str] = []
    for source_id in settings.ordered_enabled_sources():
        order.append(source_id)
        if source_id in _RIDERS:
            order.append(_RIDERS[source_id])
    return tuple(order)


def _file_limits(rec: FileRecord) -> FileLimits:
    """The limits a server's own marker must fit for this file (``decide.unusable_server_marker``)."""
    return FileLimits(rec.duration_ms or 0, rec.size)


def _readable_end_ms(rec: FileRecord, ctx: PipelineContext) -> int | None:
    """Where the file's video can be read to when an earlier read found it cut short (an interrupted download keeps the
    length its header states), so a credits or preview marker timed on the whole file isn't published past its end.
    From the reason the credit text detector kept for the file as it is; nothing is read from the file. Emby and
    Jellyfin markers rely on that stored record alone: they have no publisher clamp (Plex's publisher also clamps to the
    length Plex measured).

    Returns:
        The end in ms; None when no such reason is kept for the file's length now.
    """
    failure = ctx.store.get_detector_failure(rec.id, Source.CREDITS_TEXT)
    return readable_end_from_reason(failure, rec.duration_ms or 0)


def _log_fitted(rec: FileRecord, fitted: FittedCandidates, end_ms: int, ctx: PipelineContext) -> None:
    """Say, once a file a job, what a cut-short file's end did to its candidates: a warning for a credits marker skipped
    and another for one shortened (both when one of each happened)."""
    credits_dropped = [c for c in fitted.dropped if c.type is MarkerType.CREDITS]
    credits_trimmed = [c for c in fitted.trimmed if c.type is MarkerType.CREDITS]
    texts = []
    if credits_dropped:
        start = min(c.start_ms for c in credits_dropped)
        texts.append(
            f"Credits marker skipped: it starts at {clock(start)} but the file can only be read to {clock(end_ms)}."
        )
    if credits_trimmed:
        texts.append(f"Credits marker shortened to {clock(end_ms)}: the file can only be read that far.")
    logged = ctx._fitted_logged.setdefault(rec.canonical_path, set())
    for text in texts:
        if text not in logged:
            logged.add(text)
            write_line(titled(display_name(rec.canonical_path), text), "WARNING")


def _decide(
    ctx: PipelineContext,
    rec: FileRecord,
    types: frozenset[MarkerType],
    intro_chapter_limit: int | None = None,
) -> dict[MarkerType, TypeDecision]:
    """Decide from everything stored for the enabled sources, so a forced and a normal run always agree.

    An intro after 35% of the file comes last, on two separate proofs (:func:`_with_a_late_intro`).

    Titles that count for the show's name on screen (``Candidate.shows_name``) give an intro where nothing else does:
    too few of the season's episodes share them for the sound to outweigh what the other answers decide. Where they
    don't give one either, the show's other episodes can (:func:`_decide_by_other_episodes`). What sources that
    contradict each other have in common comes after every other step.

    Args:
        ctx: The job's context.
        rec: The file.
        types: The enabled types.
        intro_chapter_limit: The season's limit on an intro chapter deciding alone (``season_intro_chapter_limit``).

    Returns:
        A decision for every type.
    """
    decisions = _decide_early(ctx, rec, types, intro_chapter_limit)
    if MarkerType.INTRO not in types:
        return decisions
    return _with_a_late_intro(ctx, rec, types, decisions, intro_chapter_limit)


def _with_a_late_intro(
    ctx: PipelineContext,
    rec: FileRecord,
    types: frozenset[MarkerType],
    decisions: dict[MarkerType, TypeDecision],
    intro_chapter_limit: int | None,
) -> dict[MarkerType, TypeDecision]:
    """:func:`_decide`'s answers with the intro after 35% of the file, where two separate proofs give one
    (``decide.late_intro``). The sound and the show's name on screen are only where season audio answered; a job without
    it keeps an intro they already decided and takes no new one."""
    evidence, order = ctx.store.get_evidence(rec.id), _decision_order(ctx.settings)
    enabled = [c for c in evidence if c.source.value in order]
    if not late_listings(rec, enabled):
        return decisions
    dctx = _file_context(ctx, rec, types, order, evidence, intro_chapter_limit)
    fitted = fit_to_readable_end(enabled, _readable_end_ms(rec, ctx)).candidates
    heard = named = None
    if Source.SEASON_AUDIO.value in order and _answered_at_this_version(ctx, rec, Source.SEASON_AUDIO):
        unavailable = Source.SEASON_AUDIO.value in _unavailable_sources(ctx)
        named = late_titles_named(ctx, rec, fitted, only_decided=unavailable)
        heard = late_titles_decided(ctx, rec) if unavailable else listed_titles(ctx, rec, fitted, late=True)
    late = late_intro(fitted, dctx, decisions, heard, named)
    return decisions if late is None else {**decisions, MarkerType.INTRO: late}


def _file_context(
    ctx: PipelineContext,
    rec: FileRecord,
    types: frozenset[MarkerType],
    order: tuple[str, ...],
    evidence: list[Candidate],
    intro_chapter_limit: int | None,
) -> DecisionContext:
    """What the decision rules take from the file and the settings, whichever of its answers they weigh."""
    # The window of the file's kind, chosen the way the detector chooses it (an episode has a season key); the credit
    # text detector bounds its reads with the same two numbers (``credits.detector.file_credits_limits_ms``).
    is_episode = rec.season_key is not None
    credits_window_ms, movie_cap_ms = file_credits_limits_ms(rec, ctx)
    # Only episodes can use the scan window as an exception, and only when
    # credit text independently corroborates an online start (decide.py).
    credits_scan_window_ms = (
        int(tail_length_s(is_episode=True, duration_ms=rec.duration_ms, tv_s=ctx.settings.credits_tv_s) * 1000)
        if is_episode
        else 0
    )
    return DecisionContext(
        rec.duration_ms or 0,
        rec.is_movie,
        types,
        order,
        intro_chapter_limit,
        movie_credits_max_from_end_ms=movie_cap_ms,
        credits_window_ms=credits_window_ms,
        frame_rate=_frame_rate(ctx, rec, evidence, order),
        credits_scan_window_ms=credits_scan_window_ms,
        episode_parts=episode_parts(rec.canonical_path) if is_episode else 1,
    )


def _answer_outcomes(
    ctx: PipelineContext,
    rec: FileRecord,
    types: frozenset[MarkerType],
    decisions: dict[MarkerType, TypeDecision],
    intro_chapter_limit: int | None,
) -> dict[MarkerType, list[dict]]:
    """What the decisions made of every stored answer, for the file page (``decide.answer_outcomes``)."""
    evidence, order = ctx.store.get_evidence(rec.id), _decision_order(ctx.settings)
    return answer_outcomes(
        evidence,
        _file_context(ctx, rec, types, order, evidence, intro_chapter_limit),
        decisions,
        unavailable=frozenset(_unavailable_sources(ctx)),
        readable_end_ms=_readable_end_ms(rec, ctx),
    )


def _unavailable_sources(ctx: PipelineContext) -> set[str]:
    """The local detectors' sources whose stored answers this job can't produce again (:func:`_decide_by`)."""
    registered = {source.value for spec in ctx.local_detectors for source in (spec.source, *spec.stored_sources)}
    unavailable = {source.value for source in _LOCAL_DETECTOR_SOURCES} - registered
    if ctx.chromaprint is ChromaprintState.UNKNOWN:
        unavailable -= {s.value for s in SEASON_AUDIO_SOURCES}
    if ctx.credits_text is TextDetState.UNKNOWN:
        unavailable -= {Source.CREDITS_TEXT.value}
    return unavailable


def _decide_early(
    ctx: PipelineContext,
    rec: FileRecord,
    types: frozenset[MarkerType],
    intro_chapter_limit: int | None,
) -> dict[MarkerType, TypeDecision]:
    """:func:`_decide` by the rules that take an intro only in the first 35% of the file, which a card read after it
    says nothing about."""
    stored = ctx.store.get_evidence(rec.id)
    late_card = late_titles_named(ctx, rec, stored)
    evidence = [c for c in stored if c is not late_card]
    others = [c for c in evidence if not _told_by_the_name(c, rec)]
    heard_to = None
    if len(others) < len(evidence):
        heard_to = _ends_heard_first(ctx, rec, evidence)
        decisions = _decide_by(ctx, rec, types, others, intro_chapter_limit, heard_to_ms=heard_to)
        intro = decisions[MarkerType.INTRO]
        if intro.status is not DecisionStatus.NO_EVIDENCE:
            return decisions
    decisions = _decide_by(ctx, rec, types, evidence, intro_chapter_limit)
    if MarkerType.INTRO not in types or decisions[MarkerType.INTRO].status is not DecisionStatus.NO_EVIDENCE:
        return decisions
    if heard_to is not None:  # else the first decision here asked the same; an empty tuple is an answer
        heard = _decide_by(ctx, rec, types, others, intro_chapter_limit)
        if heard[MarkerType.INTRO].status is not DecisionStatus.NO_EVIDENCE:
            return heard
    return (
        _decide_by_other_episodes(ctx, rec, types, evidence, intro_chapter_limit)
        or _decide_over_other_listings(ctx, rec, types, evidence, intro_chapter_limit)
        or _decide_by(ctx, rec, types, evidence, intro_chapter_limit, settle_intro=True)
    )


def intro_settled(
    ctx: PipelineContext, rec: FileRecord, found: Iterable[Candidate], intro_chapter_limit: int | None
) -> bool:
    """Whether the file gets an intro from the other sources' stored answers and what season audio found now, so nothing
    else has to look for one."""
    evidence = [c for c in ctx.store.get_evidence(rec.id) if c.source not in SEASON_AUDIO_SOURCES]
    decided = _decide_by(ctx, rec, frozenset({MarkerType.INTRO}), [*evidence, *found], intro_chapter_limit)
    return decided[MarkerType.INTRO].status is DecisionStatus.DECIDED


def _told_by_the_name(found: Candidate, rec: FileRecord) -> bool:
    """Whether these are titles only the show's name on screen tells: season audio's that show it, but for those half of
    the season plays, which its sound tells too. A short opening needs the name however many play it."""
    if found.source is not Source.SEASON_AUDIO or not found.shows_name:
        return False
    return found.confidence < QUORUM or is_short_opening(found, rec.duration_ms or 0)


def _ends_heard_first(ctx: PipelineContext, rec: FileRecord, evidence: Iterable[Candidate]) -> tuple[int, ...] | None:
    """Where the opening IntroDB or TheIntroDB lists has to stop in the season's other episodes
    (``listed_opening_heard``) to come before titles that count for the show's name on screen: where one of them ends
    it (Curb Your Enthusiasm: the music runs on into the scene). Heard to end elsewhere, it stops short of the titles:
    Black Mirror's end with the episode's own card, and few of Futurama's episodes share all of theirs. None when no
    such titles open the file."""
    enabled = set(_decision_order(ctx.settings))
    found = [c for c in evidence if c.source.value in enabled]
    if not any(c.source is Source.SEASON_AUDIO and c.shows_name for c in openings(found, rec.duration_ms or 0)):
        return None
    return listed_opening_ends_ms([c for c in found if c.source is not Source.SEASON_AUDIO], rec.duration_ms or 0)


def _decide_over_other_listings(
    ctx: PipelineContext,
    rec: FileRecord,
    types: frozenset[MarkerType],
    evidence: list[Candidate],
    intro_chapter_limit: int | None,
) -> dict[MarkerType, TypeDecision] | None:
    """:func:`_decide` without the intros listed online, where season audio heard the titles elsewhere: people also list
    the recap or a scene, and no two sources agree on one here. The titles show the show's name; or neither they nor
    what is listed do, or a server has the same titles, and enough other episodes play them after a scene. None for a
    short opening (a promo names the show too), where an answer that isn't online contradicts them, or with an intro
    chapter: one that doesn't decide is contradicted by listings that agree."""
    order = _decision_order(ctx.settings)
    enabled = [c for c in evidence if c.source.value in order]
    duration_ms = rec.duration_ms or 0
    online = [c for c in enabled if c.type is MarkerType.INTRO and c.source in ONLINE_SOURCES]
    if not online:
        return None  # nothing to leave out: the answers here already left the intro undecided
    on_a_server = _heard_where_a_server_has_it(enabled, duration_ms)
    if any(c.type is MarkerType.INTRO and c.source is Source.CHAPTERS for c in enabled) or not any(
        c.source is Source.SEASON_AUDIO
        and not is_short_opening(c, duration_ms)
        and (c.shows_name or heard_after_a_scene(c, online, duration_ms, on_a_server=c in on_a_server))
        for c in enabled
    ):
        return None
    heard = [c for c in enabled if c.type is not MarkerType.INTRO or c.source not in ONLINE_SOURCES]
    decisions = _decide_by(ctx, rec, types, heard, intro_chapter_limit)
    intro = decisions[MarkerType.INTRO]
    if intro.status is not DecisionStatus.DECIDED:
        return None
    return {**decisions, MarkerType.INTRO: replace(intro, reason=f"{HEARD_OVER_LISTED_REASON}; {intro.reason}")}


def _heard_where_a_server_has_it(evidence: Iterable[Candidate], duration_ms: int) -> list[Candidate]:
    """The titles season audio heard in this file that end where one of the servers has its own intro end. A short
    opening isn't one: a server marks the logo every episode opens on too."""
    intros = [c for c in evidence if c.type is MarkerType.INTRO and not c.stale]
    ends = [resolve_end_ms(c, duration_ms) for c in intros if c.source is Source.SERVER_MARKERS]
    return [
        c
        for c in intros
        if c.source is Source.SEASON_AUDIO
        and not is_short_opening(c, duration_ms)
        and any(abs(resolve_end_ms(c, duration_ms) - end) <= INTRO_END_TOLERANCE_MS for end in ends)
    ]


def _decide_by_other_episodes(
    ctx: PipelineContext,
    rec: FileRecord,
    types: frozenset[MarkerType],
    evidence: list[Candidate],
    intro_chapter_limit: int | None,
) -> dict[MarkerType, TypeDecision] | None:
    """:func:`_decide` with the titles the show's other episodes tell in place of what season audio found in the season:
    the ones listed online that they play too (``listed_titles``), or the ones they have as their intro, by their sound
    (``known_titles``) or their pictures (``pictured_titles``). None when they tell none, or the other sources
    contradict them. Season audio looks first, and where a server has the titles it heard too, none elsewhere replace
    them: every episode can also open on the same prologue, which people list (Battlestar Galactica: 0-18 s, the titles
    at 663-706 s).

    One online listing alone doesn't contradict their own intros: it can be timed on another release, or list the recap.
    In a sample of 22 files where one did, these were the titles each time.
    """
    if not _answered_at_this_version(ctx, rec, Source.SEASON_AUDIO):
        return None
    enabled = _decision_order(ctx.settings)
    others = [c for c in evidence if c.source.value in enabled and c.source not in SEASON_AUDIO_SOURCES]
    duration_ms = rec.duration_ms or 0
    heard = _heard_where_a_server_has_it((c for c in evidence if c.source.value in enabled), duration_ms)
    listed = {c.source for c in others if c.type is MarkerType.INTRO}
    without_listing = [c for c in others if c.type is not MarkerType.INTRO]
    alone = len(listed) == 1 and listed <= ONLINE_SOURCES
    over_a_listing = (others, without_listing) if alone else (others,)
    for told_by, tell, against, from_their_intros in (
        (LISTED_TITLES_REASON, lambda: listed_titles(ctx, rec, others), (others,), False),
        (KNOWN_TITLES_REASON, lambda: known_titles(ctx, rec), over_a_listing, True),
        (KNOWN_PICTURES_REASON, lambda: pictured_titles(ctx, rec), over_a_listing, True),
    ):
        if (titles := tell()) is None:
            continue
        titles_end_ms = resolve_end_ms(titles, duration_ms)
        if any(titles_end_ms <= c.start_ms or titles.start_ms >= resolve_end_ms(c, duration_ms) for c in heard):
            continue
        for answers in against:
            decisions = _decide_by(ctx, rec, types, [*answers, titles], intro_chapter_limit)
            intro = decisions[MarkerType.INTRO]
            if intro.status is DecisionStatus.DECIDED:
                reason = f"{told_by}; {intro.reason.removeprefix(f'{NAME_SHOWN_REASON}; ')}"
                told = replace(intro, reason=reason, told_by_others=from_their_intros)
                return {**decisions, MarkerType.INTRO: told}
    return None


def _decide_by(
    ctx: PipelineContext,
    rec: FileRecord,
    types: frozenset[MarkerType],
    evidence: list[Candidate],
    intro_chapter_limit: int | None,
    *,
    heard_to_ms: tuple[int, ...] | None = None,
    settle_intro: bool = False,
) -> dict[MarkerType, TypeDecision]:
    """:func:`_decide` by these of the stored answers.

    Stored answers of a local detector this job doesn't have can't be produced again by this job (season audio can't be
    re-matched as the season changes; credit text can't be re-read at all), so they may leave a type undecided but never
    help decide it: a type the decision with them decides is decided again without them, and an intro chapter they
    overrule isn't published instead (:func:`_decided_again_without_them`). When the chromaprint check
    didn't answer (``ctx.chromaprint`` UNKNOWN), stored season audio answers count as usual until it does, and the same
    for credit text while ``ctx.credits_text`` is UNKNOWN.
    ``intro_chapter_limit`` is the season's limit on an intro chapter deciding alone (``season_intro_chapter_limit``).
    With ``heard_to_ms``, a listed opening the season's other episodes play (``listed_opening_heard``) only counts when
    their sound ends at one of these. With ``settle_intro``, an intro that agreeing sources leave contradicted is
    settled (``decide``), but not by such an opening: it can be the logos before the chapter (Alien: Earth).
    """
    order = _decision_order(ctx.settings)
    # A lock always wins: the editor only ever writes a lock the user asked for, and dropping it here
    # would silently republish over that edit with no way back (the detected answer a lock replaced isn't stored). To
    # let detection decide a type again the user unlocks it.
    locked = ctx.store.get_locked(rec.id)
    file_ctx = _file_context(ctx, rec, types, order, evidence, intro_chapter_limit)
    readable_end_ms = _readable_end_ms(rec, ctx)

    season_openings = (
        season_opening_ends(ctx, rec, evidence, set(order)) if MarkerType.INTRO in types else SeasonOpenings()
    )
    unheard = MarkerType.INTRO in types and copied_opening_unheard(ctx, rec, evidence, set(order))
    shifts = listing_shifts(ctx, rec, evidence, set(order)) if MarkerType.INTRO in types else {}
    heard: Candidate | None = None
    later = False
    unavailable = _unavailable_sources(ctx)
    # A rule waiting for a local detector's answer (credit text checking a credits chapter SkipDB contradicts) must not
    # wait for one with nothing stored that can't run here, that found nothing at its version now, or that failed to
    # read the file as it is (decisions are automatic, never an open-ended wait). An older version's "nothing" is read
    # again (``_detector_pending``), so the rule waits for that.
    answered = {c.source.value for c in evidence}
    cant_answer = frozenset(
        Source(source_id)
        for source_id in order
        if source_id not in answered
        and Source(source_id) in _LOCAL_DETECTOR_SOURCES
        and (source_id in unavailable or not _may_still_answer(ctx, rec, Source(source_id)))
    )

    def decide_from(sources: tuple[str, ...]) -> dict[MarkerType, TypeDecision]:
        enabled = set(sources)
        dctx = replace(
            file_ctx,
            source_order=sources,
            answered_sources=cant_answer,
            season_opening_ends_ms=season_openings.others,
            confirmed_opening_ends_ms=season_openings.confirmed_before,
            copied_opening_unheard=unheard,
            opening_plays_later=later,
            heard_opening=heard,
            listing_shifts_ms=shifts,
        )
        fitted = fit_to_readable_end([c for c in evidence if c.source.value in enabled], readable_end_ms)
        if readable_end_ms is not None:
            _log_fitted(rec, fitted, readable_end_ms, ctx)
        return decide(fitted.candidates, dctx, locked, settle_intro=settle_intro)

    decisions = decide_from(order)
    audio = Source.SEASON_AUDIO.value
    undecided = MarkerType.INTRO in types and decisions[MarkerType.INTRO].status is not DecisionStatus.DECIDED
    if undecided and audio in order and audio not in unavailable:
        if Source.SEASON_AUDIO not in cant_answer:
            later = opening_plays_later(ctx, rec, evidence, set(order))
        elif not settle_intro:  # season audio has no answer to give
            heard = listed_opening_heard(ctx, rec, evidence, set(order))
            if heard is not None and heard_to_ms is not None:
                heard_ms = resolve_end_ms(heard, rec.duration_ms or 0)
                if all(abs(heard_ms - end) > SEASON_OPENING_TOLERANCE_MS for end in heard_to_ms):
                    heard = None
            if heard is not None:
                cant_answer -= {Source.SEASON_AUDIO}
        if heard or later:
            decisions = decide_from(order)
    if not any(c.source.value in unavailable and c.source.value in order for c in evidence):
        return decisions
    without = decide_from(tuple(source_id for source_id in order if source_id not in unavailable))
    return {
        mtype: _decided_again_without_them(decision, without[mtype])
        if decision.status is DecisionStatus.DECIDED
        else decision
        for mtype, decision in decisions.items()
    }


def _decided_again_without_them(decision: TypeDecision, without: TypeDecision) -> TypeDecision:
    """The decision without the stored answers this job can't produce again. An intro chapter stored season audio
    overrules is left undecided instead of published: those answers may leave a type undecided."""
    overrules_the_chapter = season_audio_overruled_chapter(decision.reason)
    if without.status is not DecisionStatus.DECIDED or not overrules_the_chapter:
        return without
    if season_audio_overruled_chapter(without.reason):  # season audio still runs here; another detector doesn't
        return without
    return TypeDecision(without.type, DecisionStatus.NO_EVIDENCE, (), without.markers[0], decision.reason)


def _may_still_answer(ctx: PipelineContext, rec: FileRecord, source: Source) -> bool:
    """Whether a local detector registered here may still give an answer stored under ``source`` for this file: it
    hasn't answered at its version now, and hasn't failed to read the file as it is (``LocalDetectorSpec.failed_here``).
    """
    if _answered_at_this_version(ctx, rec, source):
        return False
    return not any(source in spec.stored_sources and spec.has_failed(rec, ctx) for spec in ctx.local_detectors)


def _answered_at_this_version(ctx: PipelineContext, rec: FileRecord, source: Source) -> bool:
    """Whether a local detector stored an answer under ``source`` for this file at its version now. A detector not
    registered here can't say what its version is, so its stored answer counts as it is. Its ``due`` isn't asked: season
    audio's reads the whole season, and credit text's is true for an answer read against another credits chapter than
    the rules choose now, which a rule waiting for credit text still counts as an answer: its start is the file's own
    reading either way."""
    if ctx.store.evidence_fetched_at(rec.id, source) is None:
        return False
    return all(
        _answer_counts_as_current(ctx, rec, spec, source)
        for spec in ctx.local_detectors
        if source in spec.stored_sources
    )


def _answer_counts_as_current(ctx: PipelineContext, rec: FileRecord, spec: LocalDetectorSpec, source: Source) -> bool:
    """Whether the answer stored under ``source`` counts as the detector's answer now.

    A stored version equal to the detector's does. One with another window part (``spec.version_step``: the user changed
    a setting) never does, so that re-read stays automatic. One from older code is held, so an upgrade never redoes a
    finished file, unless the run is forced, or is ``redo_older`` and some type the detector answers isn't locked. One
    from newer code (a rolled-back app) is held too. An answer with no version or no fetch time is as it was: only an
    equal version counts.

    Args:
        ctx: The job's context.
        rec: The file.
        spec: The detector.
        source: One of the sources the detector stores its answers under.

    Returns:
        True when the stored answer needs no new read for its version.
    """
    stored = ctx.store.evidence_version(rec.id, source)
    current = spec.answer_version(rec, ctx)
    if stored == current:
        return True
    if stored is None or ctx.store.evidence_fetched_at(rec.id, source) is None:
        return False
    step = spec.version_step
    if step and stored // step != current // step:
        return False
    stored_code, current_code = (stored % step, current % step) if step else (stored, current)
    if stored_code > current_code:
        return True
    if ctx.force:
        return False
    if not ctx.redo_older:
        return True
    return spec.types <= ctx.store.get_locked(rec.id).keys()


def _carry_over(
    ctx: PipelineContext,
    rec: FileRecord,
    servers: _ItemServers,
    owners: list[_Owning],
    decisions: dict[MarkerType, TypeDecision],
) -> dict[MarkerType, TypeDecision]:
    """The file's final decisions with the carry-over (``carry_over``): a type no source answered
    for keeps what the file it replaced had decided, at the same length, unless only content detectors that read this
    file now decided it. The servers' item ids are asked only when a type has no evidence (publishing asks them next
    anyway); a server that can't name the item, or a replaced file's disk that can't tell, leaves a marker carried
    before as it is."""

    def previous(wanted: frozenset[MarkerType]) -> dict[MarkerType, PreviousDecision | None]:
        item_ids = {owner.config.id: servers.item_id(owner) for owner in owners}
        items = [(server_id, item_id) for server_id, item_id in item_ids.items() if item_id]
        configs = list(ctx.registry.configs())
        return previous_decisions(
            ctx.store,
            rec,
            items,
            wanted=wanted,
            gone=lambda other: gone_now(other, configs),
            items_known=len(items) == len(item_ids),
        )

    return carry_over(
        decisions,
        rec.duration_ms or 0,
        previous,
        kept=ctx.store.get_markers(rec.id),
        enabled=_decision_order(ctx.settings),
        read_by=lambda mtype: _content_read_by(ctx, rec, mtype),
    )


def _content_read_by(ctx: PipelineContext, rec: FileRecord, mtype: MarkerType) -> dict[str, ReadNow]:
    """The local detectors of a type whose stored answer is today's verdict on the file (``_read_now``), per source
    their answers are stored under, with the version they read it at (the carry-over's ``read_by``)."""
    return {
        source.value: ReadNow(spec.answer_version(rec, ctx), spec.version_step)
        for spec in _read_now(ctx, rec, mtype)
        for source in spec.stored_sources
    }


def _read_now(ctx: PipelineContext, rec: FileRecord, mtype: MarkerType) -> list[LocalDetectorSpec]:
    """The local detectors of a type whose stored answer is today's verdict on the file: read at their version now,
    with something to compare it with (``LocalDetectorSpec.compared``), and not out of date (``LocalDetectorSpec.due``).
    An answer that is due and whose read again failed this time (the detector unavailable, a cancel) is an older
    verdict: season audio's "nothing" from before a sibling was fingerprinted counts for nothing, though "compared"
    asked now would say it had one."""
    return [
        spec
        for spec in ctx.local_detectors
        if mtype in spec.types
        and _answered_at_this_version(ctx, rec, spec.source)
        and spec.has_compared(rec, ctx)
        and not spec.is_due(rec, ctx)
    ]


def _keep_published_before_rule_change(
    ctx: PipelineContext, rec: FileRecord, decisions: dict[MarkerType, TypeDecision]
) -> dict[MarkerType, TypeDecision]:
    """The file's decisions with a marker published before the decision rules changed kept where today's rules leave
    its type without a marker (``decide.keep_published``): a rule change alone never takes a marker
    off the servers; new or changed evidence can, and so can a detector that read the file and found nothing to agree
    with a marker resting only on sources that never decide alone (below).

    A type is looked at when its stored decision is decided with a marker of ours, and either it was kept this way
    before, or the file was last decided under older rules (``DECIDE_RULES`` in ``version_reruns``) and a server was
    sent that marker (its type and start in a publish state). Only answers of the sources turned on count; the new or
    changed ones are those not stored when the job's first stage of the file began (``_answers_before``), so an answer
    only stored again (a forced run, a parser's new version) is no news. A locked type is always decided (``decide``),
    and a marker carried over from a replaced file rests on no source, so neither is ever kept here. The local detectors
    of the type whose stored answer is today's verdict on the file (``_read_now``: at their version now, with something
    to compare it with, not due) go with it (``read_by``): a lone online answer isn't kept once one of them read the
    file without an answer agreeing with it. Season audio with no other episode to match finds nothing whatever the file
    holds, so it doesn't count. A recap today's intro took the place of isn't kept: it would lie over that intro.
    """
    undecided = [
        t
        for t, d in decisions.items()
        if d.status is DecisionStatus.NO_EVIDENCE and not _intro_took_its_place(t, decisions)
    ]
    if not undecided:
        return decisions
    stored = ctx.store.get_decisions(rec.id)
    markers = ctx.store.get_markers(rec.id)
    older_rules = ctx.store.version_rerun(rec.id, DECIDE_RULES) != DECIDE_RULES_VERSION
    sent: set[tuple[MarkerType, int]] | None = None
    answers: list[tuple[Candidate, tuple]] | None = None
    known = ctx._answers_before.get(rec.canonical_path, frozenset())
    out = dict(decisions)
    for mtype in undecided:
        row, spans = stored.get(mtype), markers.get(mtype, ())
        # Keeping a published answer is a rule of the start (one span); a type with several sections isn't re-kept.
        if row is None or row.status is not DecisionStatus.DECIDED or len(spans) != 1:
            continue
        marker = spans[0]
        if not kept_before_rule_change(row.reason):
            if not older_rules:
                continue
            if sent is None:
                sent = {(m.type, m.start_ms) for state in ctx.store.publish_states(rec.id) for m in state.markers}
            if (mtype, marker.start_ms) not in sent:
                continue
        if answers is None:
            answers = _answers_now(ctx, rec)
            if _season_audio_is_current(ctx, rec):
                # A short opening it found again is no answer (``decide`` counts it as none): it keeps no logo an older
                # version published, and is no news against another marker. One held from before Redo still is.
                stands = without_audio_openings([c for c, _key in answers], rec.duration_ms or 0)
                answers = [(c, key) for c, key in answers if c in stands]
        of_type = [(c, key) for c, key in answers if c.type is mtype]
        out[mtype] = keep_published(
            decisions[mtype],
            marker,
            candidates=[c for c, _key in of_type],
            changed=[c for c, key in of_type if key not in known],
            duration_ms=rec.duration_ms or 0,
            read_by=[spec.source for spec in _read_now(ctx, rec, mtype)],
            told_by_others=row.told_by_others,
        )
    return out


def _intro_took_its_place(mtype: MarkerType, decisions: Mapping[MarkerType, TypeDecision]) -> bool:
    """Whether this is a recap left undecided because it overlaps an intro that is decided."""
    intro = decisions.get(MarkerType.INTRO)
    return (
        mtype is MarkerType.RECAP
        and decisions[mtype].reason == INTRO_RECAP_OVERLAP_REASON
        and intro is not None
        and intro.status is DecisionStatus.DECIDED
    )


def _season_audio_is_current(ctx: PipelineContext, rec: FileRecord) -> bool:
    """Whether season audio's stored answer is from its version now, not an older one an upgrade holds until Redo."""
    return any(
        spec.source is Source.SEASON_AUDIO
        and ctx.store.evidence_version(rec.id, spec.source) == spec.answer_version(rec, ctx)
        for spec in ctx.local_detectors
    )


def _answer_key(row: EvidenceRow) -> tuple:
    """What one stored answer says, whenever it was stored."""
    return (row.source, row.origin, row.type, row.start_ms, row.end_ms)


def _answers_now(ctx: PipelineContext, rec: FileRecord) -> list[tuple[Candidate, tuple]]:
    """The file's stored answers from the sources turned on, each with its ``_answer_key``; a server's marker made for
    an earlier file (``Candidate.stale``) left out, as ``decide`` leaves it out. Credit text's answer that a credits
    chapter sits on story (``chapter_over_story``) stays in: it speaks against a marker published from that chapter."""
    enabled = set(_decision_order(ctx.settings))
    return [
        (Candidate(row.type, row.start_ms, row.end_ms, row.source), _answer_key(row))
        for row in ctx.store.evidence_rows(rec.id)
        if row.type is not None
        and row.start_ms is not None
        and row.source.value in enabled
        and row.detail != STALE_SERVER_MARKERS_DETAIL
    ]


def _decisions_changed(
    store: MarkerStore,
    file_id: int,
    stored: Mapping[MarkerType, DecisionRow],
    decisions: dict[MarkerType, TypeDecision],
    fingerprint: str,
) -> bool:
    """Whether saving would change anything (``decided_at`` and marker times then mean "last changed")."""
    markers = store.get_markers(file_id)
    for mtype, d in decisions.items():
        row = stored.get(mtype)
        proposed = (d.proposed.start_ms, d.proposed.end_ms) if d.proposed else (None, None)
        if row is None or (
            row.status,
            row.reason,
            (row.proposed_start_ms, row.proposed_end_ms),
            row.told_by_others,
        ) != (d.status, d.reason, proposed, d.told_by_others):
            return True
        if row.settings_fingerprint != fingerprint:
            return True
        current = markers.get(mtype, ())
        if any(m.locked for m in current):
            continue
        if current != (d.markers if d.status is DecisionStatus.DECIDED else ()):
            return True
    return False


def _rests_only_on(decision: TypeDecision, sources: frozenset[str]) -> bool:
    """Whether a decided type's marker was decided by these sources alone."""
    if decision.status is not DecisionStatus.DECIDED or not decision.markers:
        return False
    return {source for marker in decision.markers for source in marker.decided_by} <= sources


def _decided_beyond_chapters(decision: TypeDecision) -> bool:
    """Decided, and not by chapters alone nor by season audio alone (:func:`_needs_another_source`): two agreeing
    sources may still veto a chapter. A marker carried over from a replaced file stands only until the file has evidence
    of its own.

    A chapter or season audio answer that markers already on servers shortened or confirmed still stands alone: server
    markers never decide on their own (rule 7).
    """
    if decision.status is not DecisionStatus.DECIDED or any(is_carried_over(m) for m in decision.markers):
        return False
    return not (_rests_only_on(decision, _CHAPTERS_AND_SERVERS) or _needs_another_source(decision))


def _needs_another_source(decision: TypeDecision) -> bool:
    """Whether season audio decided a type alone, where one disagreeing source takes it back, or sources that disagree
    left only what they have in common, where one more source can give the whole of it."""
    return _rests_only_on(decision, _SEASON_AUDIO_AND_SERVERS) or rests_on_a_disagreement(decision.reason)


def _all_decided(decisions: dict[MarkerType, TypeDecision], types: frozenset[MarkerType]) -> bool:
    return all(_decided_beyond_chapters(decisions[t]) for t in types)


def _only_confirming_chapters(decisions: dict[MarkerType, TypeDecision], types: frozenset[MarkerType]) -> bool:
    """Every type is decided and some only by chapters, so the search goes on only to let sources contradict them.

    A type that :func:`_needs_another_source` isn't: TheIntroDB is asked for it on its usual schedule, like every online
    source.
    """
    return (
        all(decisions[t].status is DecisionStatus.DECIDED for t in types)
        and not _all_decided(decisions, types)
        and not any(_needs_another_source(decisions[t]) for t in types)
    )


def _stale_evidence(ctx: PipelineContext, rec: FileRecord, source: Source) -> bool:
    """Whether stored evidence of an online source or a local detector was made by an older parser or detector
    version, so it is derived again. (Markers on servers are always visited; ``_server_markers_due`` checks their
    reader version per server.)"""
    if source in _ONLINE_LABELS:
        stored = ctx.store.evidence_fetched_at(rec.id, source) is not None
        return stored and ctx.store.evidence_version(rec.id, source) != PARSER_VERSIONS[source]
    return any(_answer_from_another_version(ctx, rec, spec) for spec in ctx.local_detectors if spec.source is source)


def _refreshing(ctx: PipelineContext, path: str, source: Source) -> bool:
    """Whether a forced run still has to ask ``source`` again for this file."""
    return ctx.force and source not in ctx._refreshed.get(path, ())


def _mark_refreshed(ctx: PipelineContext, path: str, source: Source) -> None:
    if ctx.force:
        ctx._refreshed.setdefault(path, set()).add(source)


def _answer_from_another_version(ctx: PipelineContext, rec: FileRecord, spec: LocalDetectorSpec) -> bool:
    """Whether the detector stored an answer (under any of its sources) with a version other than its own."""
    return any(
        ctx.store.evidence_fetched_at(rec.id, source) is not None
        and not _answer_counts_as_current(ctx, rec, spec, source)
        for source in spec.stored_sources
    )


def _detector_due(ctx: PipelineContext, rec: FileRecord, spec: LocalDetectorSpec) -> bool:
    """Whether a detector's stored answer is missing, from another version, or out of date by its own ``due``."""
    if not all(_answer_counts_as_current(ctx, rec, spec, source) for source in spec.stored_sources):
        return True
    return spec.is_due(rec, ctx)


def _rests_on_detector(
    spec: LocalDetectorSpec, decisions: dict[MarkerType, TypeDecision], wanted: frozenset[MarkerType]
) -> bool:
    """Whether a decided type's marker was decided with this detector's own answer (a user's lock never counts).

    Such a decision can change when the answer does (season audio: a 1/1 match made before the rest of the season
    arrived), so a due answer is asked again even though the type is decided.
    """
    answers = {source.value for source in spec.stored_sources}
    return any(
        decisions[t].status is DecisionStatus.DECIDED
        and any(not marker.locked and not answers.isdisjoint(marker.decided_by) for marker in decisions[t].markers)
        for t in wanted
    )


def _detector_pending(
    ctx: PipelineContext,
    rec: FileRecord,
    spec: LocalDetectorSpec,
    decisions: dict[MarkerType, TypeDecision],
    types: frozenset[MarkerType],
    *,
    refresh: bool,
) -> bool:
    """Whether a detector has to run at its source now.

    A forced run runs it once per file, and again (on the worker after the checking thread ran it) only when its answer
    is due. A normal run runs it when its stored answer is from another version, even for decided types (like an older
    parser's answer), or when its answer is due and a type it can decide is still undecided, holds only what its
    disagreeing sources have in common, or was decided with that answer, or (``reads_every_answer``) whoever decided it,
    unless the user locked it. A read that only checks a decided file isn't asked again once it failed on the file as it
    is now (``failed_here``).
    """
    wanted = spec.types & types
    if spec.reads_every_answer:
        wanted = frozenset(t for t in wanted if not decisions[t].is_locked)
    if not wanted:
        return False
    if refresh or _answer_from_another_version(ctx, rec, spec):
        return True
    asks = (
        ctx.force
        or any(
            decisions[t].status is not DecisionStatus.DECIDED or rests_on_a_disagreement(decisions[t].reason)
            for t in wanted
        )
        or _rests_on_detector(spec, decisions, wanted)
        or (
            spec.reads_every_answer
            # The decision stands without the answer: a file the detector failed on isn't read again for it.
            and not spec.has_failed(rec, ctx)
        )
        or (
            spec.listing_unheard is not None
            and any(rests_on_an_intro_chapter(decisions[t]) for t in wanted)
            and not spec.has_failed(rec, ctx)
            and spec.listing_unheard(rec, ctx)
        )
    )
    return asks and _detector_due(ctx, rec, spec)


def _decided_by_chapters_alone(decision: TypeDecision) -> bool:
    """Decided by chapters (markers already on servers may have confirmed or shortened it), not locked."""
    return bool(decision.markers) and not decision.is_locked and _rests_only_on(decision, _CHAPTERS_AND_SERVERS)


def _decided_with_a_due_answer(
    ctx: PipelineContext,
    rec: FileRecord,
    source: Source,
    decisions: dict[MarkerType, TypeDecision],
    types: frozenset[MarkerType],
) -> bool:
    """Whether a detector at ``source`` has to read the file again: a type was decided with its answer and that answer
    is due, or it reads every answer (``reads_every_answer``) of a type that isn't locked, and its answer is due."""
    return any(
        spec.source is source
        and (
            _rests_on_detector(spec, decisions, spec.types & types)
            or _reads_every_answer(ctx, rec, spec, decisions, types)
        )
        and _detector_due(ctx, rec, spec)
        for spec in ctx.local_detectors
    )


def _reads_every_answer(
    ctx: PipelineContext,
    rec: FileRecord,
    spec: LocalDetectorSpec,
    decisions: dict[MarkerType, TypeDecision],
    types: frozenset[MarkerType],
) -> bool:
    """Whether a detector that reads every answer (``reads_every_answer``) reads this file: one of its types is not the
    user's lock, and the detector didn't fail on the file as it is now."""
    return (
        spec.reads_every_answer
        and any(not decisions[t].is_locked for t in spec.types & types)
        and not spec.has_failed(rec, ctx)
    )


def _only_checks(
    spec: LocalDetectorSpec, decisions: dict[MarkerType, TypeDecision], types: frozenset[MarkerType]
) -> bool:
    """Whether a detector that reads every answer (``reads_every_answer``) reads this file only to check it: each of its
    types is decided by other sources, not by its own answer, by chapters alone (it moves their start) or by the
    user."""
    wanted = spec.types & types
    return bool(wanted) and all(
        decisions[t].status is DecisionStatus.DECIDED
        and not _decided_by_chapters_alone(decisions[t])
        and not _rests_on_detector(spec, decisions, frozenset({t}))
        and not decisions[t].is_locked
        for t in wanted
    )


def _only_readers_of_decided(
    pending: list[LocalDetectorSpec], decisions: dict[MarkerType, TypeDecision], types: frozenset[MarkerType]
) -> bool:
    """Whether every detector left to run reads every answer (``reads_every_answer``) and each type it reads is already
    decided, so the file can be published before the read (once the remaining sources leave it decided)."""
    return all(
        spec.reads_every_answer and all(decisions[t].status is DecisionStatus.DECIDED for t in spec.types & types)
        for spec in pending
    )


def _needs_worker(ctx: PipelineContext, rec: FileRecord, spec: LocalDetectorSpec) -> bool:
    return spec.needs_worker is None or spec.needs_worker(rec, ctx)


def _run_detector(
    ctx: PipelineContext,
    rec: FileRecord,
    spec: LocalDetectorSpec,
    *,
    gpu: str | None,
    gpu_device_path: str | None,
    phase: Callable[[str], None],
    cancel_check: Callable[[], bool] | None,
    pause_check: Callable[[], bool] | None,
    ffmpeg_threads: int | None = None,
    fallback_callback: Callable[[str], None] | None = None,
    gpu_worker: bool = False,
    progress_callback: Callable[..., None] | None = None,
) -> DetectorUnavailableError | None:
    """Run one detector and store its answer under each of its sources with its version, and its basis when it gave one,
    in one transaction.

    Anything but ``DetectorUnavailableError`` propagates, so a GPU error reaches the worker's CPU fallback.

    Returns:
        None once the answer is stored; the error saying why there was none when the detector couldn't answer this
        time (its ``this_file`` tells a failed read of the file from anything else).
    """
    try:
        answer = spec.detect(
            rec,
            ctx=ctx,
            gpu=gpu,
            gpu_device_path=gpu_device_path,
            phase_callback=phase,
            cancel_check=cancel_check,
            pause_check=pause_check,
            ffmpeg_threads=ffmpeg_threads,
            fallback_callback=fallback_callback,
            gpu_worker=gpu_worker,
            progress_callback=progress_callback,
        )
        found = list(answer.candidates)
    except DetectorUnavailableError as exc:
        logger.info(
            "{} had no answer for {} this time: {}", spec.source.value, os.path.basename(rec.canonical_path), exc
        )
        return exc
    stray = [c for c in found if c.source not in spec.stored_sources]
    if stray:
        logger.warning("{} returned candidates for sources it doesn't store: {}", spec.source.value, stray)
    ctx.store.replace_detector_answer(
        rec.id,
        {source: [c for c in found if c.source is source] for source in spec.stored_sources},
        version=spec.answer_version(rec, ctx),
        run=(spec.source, answer.signature),
    )
    return None


def _warn_budget_exhausted(ctx: PipelineContext, source: Source) -> None:
    """Log that ``source``'s daily budget ran out, once per job per source.

    Not once per file: a run-dry source can affect hundreds of files, and a line per file would flood the log for no
    extra information. Never logs the key.
    """
    with ctx._budget_lock:
        first = source not in ctx._budget_warned
        ctx._budget_warned.add(source)
    if first:
        logger.warning(
            "{}'s daily lookup budget ran out; checking remaining files without it until it resets",
            _ONLINE_LABELS[source],
        )


# Refusals that hold for the whole job: a used-up daily budget, or an API key the source won't take.
_JOB_WIDE_REFUSALS = frozenset({Refusal.BUDGET, Refusal.KEY_REFUSED, Refusal.ACCOUNT_LOCKED})


def _job_wide_refusal(result: LookupResult | None) -> LookupResult | None:
    """``result`` when the source refused the lookup for a reason that holds for the whole job, otherwise None."""
    return result if result is not None and result.reason in _JOB_WIDE_REFUSALS else None


def _count_skipped(ctx: PipelineContext, skipped: dict[Source, LookupResult]) -> None:
    """Count one file whose finished run was checked without these sources, each with the answer that stopped it (a
    used-up daily budget or a refused API key)."""
    with ctx._budget_lock:
        for source, answer in skipped.items():
            if answer.reason is Refusal.BUDGET:
                ctx._budget_exhausted[source] = ctx._budget_exhausted.get(source, 0) + 1
            else:
                first_detail, count = ctx._key_refused.get(source, (answer.detail, 0))
                ctx._key_refused[source] = (first_detail, count + 1)


def _files_were(count: int) -> str:
    return f"{count} file was" if count == 1 else f"{count} files were"


def budget_exhausted_warnings(ctx: PipelineContext) -> list[str]:
    """Job-completion warnings for online sources this job checked files without: a daily budget that ran out, or an
    API key the source refused (one line per source, whatever the number of files).

    Args:
        ctx: The job's context, read after every file has run.

    Returns:
        User-facing warnings (empty when every source answered), e.g. "TheIntroDB's daily lookup limit was reached: 39
        files were checked without it. Run an Intro & Credits job again after it resets at 2026-12-11 14:32 UTC, or let
        its schedule do it (or add a TheIntroDB API key for a higher limit)." (the key only where none is saved) or
        "TheIntroDB rejected the API key (HTTP 401): 39 files were checked without it. Check the TheIntroDB API key in
        Settings → Intro & Credits."
    """
    with ctx._budget_lock:
        exhausted = dict(ctx._budget_exhausted)
        refused = dict(ctx._key_refused)
    theintrodb_setting = ctx.settings.source(Source.THEINTRODB.value)
    key_saved = theintrodb_setting is not None and bool(theintrodb_setting.api_key)
    warnings = []
    for source in sorted(exhausted, key=lambda s: _ONLINE_LABELS[s]):
        label = _ONLINE_LABELS[source]
        when = after_reset(get_limiter(source.value).resets_at())
        can_add_key = source is Source.THEINTRODB and not key_saved
        key_hint = " (or add a TheIntroDB API key for a higher limit)" if can_add_key else ""
        warnings.append(
            f"{label}'s daily lookup limit was reached: {_files_were(exhausted[source])} checked without it. "
            f"Run an Intro & Credits job again {when}, or let its schedule do it{key_hint}."
        )
    for source in sorted(refused, key=lambda s: _ONLINE_LABELS[s]):
        detail, count = refused[source]
        label = _ONLINE_LABELS[source]
        warnings.append(
            f"{detail}: {_files_were(count)} checked without it. Check the {label} API key in Settings → Intro & "
            "Credits."
        )
    return warnings


def _lookup(
    client: Any,
    source: Source,
    ids: MediaIds,
    rec: FileRecord,
    ctx: PipelineContext,
    cancel_check: Callable[[], bool] | None,
    *,
    max_wait_s: float | None = None,
    identity: ServerIdentity | None = None,
) -> LookupResult | None:
    """Ask one online source and store what it found.

    Args:
        client: The source's client.
        source: The source.
        ids: The ids to look up.
        rec: The file.
        ctx: The job's context.
        cancel_check: True once the job is cancelled.
        identity: What the file's server said about the episode. TheIntroDB is then asked by the episode's TheTVDB id
            when there is one, and not asked at all for a non-default episode order without one (its numbers are
            TheTVDB's aired order).
        max_wait_s: The longest the source's limiter may wait for a request slot (``ratelimit.capped_waits``); None
            leaves the limiter's own wait.

    Returns:
        The source's answer (stored when ``ok`` or ``no_data``), or None when the client raised or answered with
        something that isn't a ``LookupResult``.
    """
    extra: dict[str, str] = {}
    if source is Source.THEINTRODB and ids.is_episode and identity is not None:
        episode_tvdb = identity.usable_episode_tvdb()
        if episode_tvdb:
            extra["tvdb_episode_id"] = episode_tvdb
        elif episode_address(identity.episode_order) != ("tvdb", None):  # also an unreadable order
            detail = f"{_ONLINE_LABELS[source]} is skipped for this episode order"
            # An answer saved under the file numbers of another order no longer holds.
            ctx.store.replace_evidence(rec.id, source, [], detail=detail, version=PARSER_VERSIONS[source])
            return LookupResult("not_applicable", detail=detail)
    try:
        with capped_waits(max_wait_s):
            result = client.lookup(
                ids, duration_ms=rec.duration_ms, priority=ctx.priority(), cancel_check=cancel_check, **extra
            )
    except Exception as exc:
        log_swallowed(
            "WARNING", "{} lookup failed for {}: {!r}", _ONLINE_LABELS[source], rec.canonical_path, exc, exc=exc
        )
        return None
    if not isinstance(result, LookupResult):
        logger.debug("{} lookup for {}: {}", _ONLINE_LABELS[source], rec.canonical_path, result)
        return None
    if result.status in _STORED_LOOKUPS:
        ctx.store.replace_evidence(
            rec.id, source, list(result.candidates), detail=result.detail, version=PARSER_VERSIONS[source]
        )
        return result
    # unavailable / not_applicable: nothing is stored, so the next run asks again. A refused TheIntroDB key is logged
    # by its client, once per client (a job builds its own clients).
    if result.reason is Refusal.BUDGET:
        _warn_budget_exhausted(ctx, source)
    else:
        logger.debug("{} lookup for {}: {}", _ONLINE_LABELS[source], rec.canonical_path, result)
    return result


def _series_lookups_paused_until(ctx: PipelineContext, source: Source, ids: MediaIds, path: str) -> datetime | None:
    """Until when ``source`` isn't asked about this episode: enough of its series' episodes had no entry there.

    A forced run (a re-detect) always asks.

    Returns:
        The end of the pause, or None when the episode may be asked now. The file's job log line names the skip.
    """
    key = theintrodb.series_key(ids) if source in _SERIES_PAUSED_SOURCES else None
    if key is None or ctx.force:
        return None
    return ctx.store.series_lookups_paused_until(
        source, key, pause=SERIES_NO_ENTRY_PAUSE, show_folder=show_folder(path)
    )


def _note_series_answer(
    ctx: PipelineContext, source: Source, ids: MediaIds, path: str, result: LookupResult | None
) -> None:
    """Remember a stored answer for the episode's series, and say so when it starts a pause."""
    if source not in _SERIES_PAUSED_SOURCES or result is None or result.status not in _STORED_LOOKUPS:
        return
    key = theintrodb.series_key(ids)
    if key is None or ids.season is None or ids.episode is None:
        return
    until = ctx.store.record_series_lookup(
        source,
        key,
        f"S{ids.season:02d}E{ids.episode:02d}",
        found=result.status == "ok",
        misses=SERIES_NO_ENTRY_MISSES,
        pause=SERIES_NO_ENTRY_PAUSE,
        show_folder=show_folder(path),
    )
    if until is not None:
        logger.info(
            "{} has no entry for {} or more episodes of {} ({}); its episodes aren't looked up there until {}",
            _ONLINE_LABELS[source],
            SERIES_NO_ENTRY_MISSES,
            show_name(path),
            key,
            until.strftime("%Y-%m-%d %H:%M UTC"),
        )


def _importer_plugin(ctx: PipelineContext, owner: _Owning) -> tuple[bool, str | None]:
    """Whether the server's plugin list could be read, and its importer plugins of a crowd database (IntroDB/TheIntroDB,
    SkipDB, AniSkip), joined; the copy counts as that database's group. Asked once per server per job."""
    sid = owner.config.id
    with ctx._importer_guard:
        lock = ctx._importer_locks.setdefault(sid, threading.Lock())
    with lock:
        if sid not in ctx._importers:
            try:
                names = owner.server.get_plugin_names()
            except Exception as exc:
                log_swallowed("DEBUG", "Plugin list on {} failed: {!r}", owner.config.name, exc, exc=exc)
                names = None
            ctx._importers[sid] = None if names is None else (importer_plugin(names) or "")
        found = ctx._importers[sid]
    return found is not None, found or None


def _counted_as(ctx: PipelineContext, owner: _Owning, found: list[Candidate]) -> tuple[Source, list[Candidate], str]:
    """The source a server's markers count as, the markers, and the detail stored with them.

    Markers on a server with an importer plugin are that database's copy; on one whose plugin list couldn't be read
    they may be, so they count as "none there" and are read again like an empty answer.
    """
    if found and owner.config.type in _IMPORTER_PLUGIN_SERVERS:
        readable, importer = _importer_plugin(ctx, owner)
        if not readable:
            return Source.SERVER_MARKERS, [], PLUGINS_UNKNOWN_DETAIL
        if importer:
            return Source.SERVER_MARKERS_IMPORTED, found, imported_detail(importer)
    return Source.SERVER_MARKERS, found, ""


def _read_server_markers(
    ctx: PipelineContext,
    rec: FileRecord,
    servers: _ItemServers,
    refresh: bool,
    *,
    first_read_only: bool,
    notes: RunNotes | None = None,
) -> tuple[set[str], set[str]]:
    """Store each owning server's current markers for the file as evidence, when they are due.

    Args:
        ctx: The job's context.
        rec: The file.
        servers: The file's owning servers and their item ids.
        refresh: A forced run: read every server we never published to, and Jellyfin (a redo of older answers reads
            Jellyfin too).
        first_read_only: Every wanted type is already decided, so only a server never asked for this file (or asked by
            an older reader), and not showing our markers, is read -- its own markers can still shorten decided credits.
            An empty or unusable answer isn't asked again on such a run, unless the job checks
            servers (``ctx.recheck_empty_server_markers``): then it is on its backoff
            (``MarkerStore.server_recheck_due``). A Plex answer stored while Plex couldn't tell whether its markers
            were made for this file is read again once it can (``_staleness_known_now``). A server showing our markers
            is never read (Jellyfin only by a forced run or a redo), nor a Plex or Emby item that may show ours
            (another version's, or a type kept as the server's own); an answer from such a Plex server or item stored
            before ``PLEX_CHECKED_SINCE`` stops counting (``_drop_older_reader_answer``) -- the server itself is never
            contacted for that.
        notes: The file's run notes, so a server never read at all for this file says why (``server_not_read``); None
            when nothing logs this run (``publish_now``'s own use of this function).

    Returns:
        ``(asked, dropped)``: the ids of the servers actually contacted this run, and of the servers whose stored
        answer was cleared without contacting them (``_drop_older_reader_answer``).
    """
    asked: set[str] = set()
    dropped: set[str] = set()
    for owner in servers.owning:
        cfg = owner.config
        published = ctx.store.get_publish_state(rec.id, cfg.id)
        # Jellyfin's reader leaves ours out, so a redo asks it again too: an intro it had once and no longer has would
        # contradict the other sources for good.
        jellyfin_again = cfg.type is ServerType.JELLYFIN and (refresh or ctx.redo_older)
        if published and published.markers and not jellyfin_again:
            # What's there now is (partly) ours: never a second opinion.
            if notes is not None:
                notes.server_not_read[cfg.id] = "this server shows this app's markers"
            if cfg.type is ServerType.PLEX and _drop_older_reader_answer(ctx, rec, cfg.id):
                dropped.add(cfg.id)
            continue
        if (
            not (refresh or jellyfin_again)
            and not _server_markers_due(ctx, rec, cfg.id, first_read_only=first_read_only)
            and not _staleness_known_now(ctx, rec, servers, owner)
        ):
            if notes is not None:
                notes.server_not_read[cfg.id] = "not due yet"
            continue
        item_id = servers.item_id(owner)
        if not item_id:
            if notes is not None:
                notes.server_not_read[cfg.id] = "not in this server's library yet"
            continue
        item_wide = cfg.type in _ITEM_WIDE_MARKERS
        if item_wide and ctx.store.published_to_item(cfg.id, item_id):
            if notes is not None:
                notes.server_not_read[cfg.id] = "another version of this item shows this app's markers"
            if cfg.type is ServerType.PLEX and _drop_older_reader_answer(ctx, rec, cfg.id, OURS_ON_ITEM_DETAIL):
                dropped.add(cfg.id)
            continue
        found = servers.markers(owner, item_id, rec.duration_ms)
        if found is None:
            rows = _server_rows(ctx, rec, cfg.id)
            if not rows or ctx.store.evidence_version(rec.id, rows[0].source, cfg.id) != READER_VERSION:
                # Remembered, so a run with everything decided doesn't ask again; a run still missing evidence does.
                # An older reader's answer goes too: it would be due again on every run, and this reader can't vouch
                # for it (a Plex library that hides a type used to read as "none there").
                ctx.store.replace_evidence(
                    rec.id,
                    Source.SERVER_MARKERS,
                    [],
                    origin=cfg.id,
                    detail=UNUSABLE_SERVER_MARKERS_DETAIL,
                    version=READER_VERSION,
                    also_replaces=SERVER_SOURCES - {Source.SERVER_MARKERS},
                )
                asked.add(cfg.id)  # servers.markers() above did contact it -- it just had nothing usable to give
            else:
                if notes is not None:
                    notes.kept_saved_answer(cfg.id)
                if ctx.recheck_empty_server_markers:
                    # The stored answer stays, but the re-read counts: a read that always fails (another cut on a Plex
                    # item, a server that can't serve markers) stops being asked after the last backoff step too.
                    ctx.store.count_failed_server_reread(rec.id, cfg.id)
            continue
        if item_wide and ctx.store.published_to_item(cfg.id, item_id):
            # Another version of this item was published while the read was out: it may show ours.
            if notes is not None:
                notes.server_not_read[cfg.id] = "another version of this item shows this app's markers"
            if cfg.type is ServerType.PLEX and _drop_older_reader_answer(ctx, rec, cfg.id, OURS_ON_ITEM_DETAIL):
                dropped.add(cfg.id)
            continue
        source, found, detail = _counted_as(ctx, owner, found)
        if found and cfg.type is ServerType.PLEX:
            stale = _plex_types_not_made_for_file(ctx, servers, owner, item_id)
            if stale is None:
                # Counted as before, and kept due so the next run asks Plex again (``_server_markers_due``).
                detail = STALENESS_UNKNOWN_DETAIL
            else:
                # Stored flagged, so decide counts them for nothing (``Candidate.stale``) and the Inspector says why.
                found = [replace(c, stale=True) if c.type in stale else c for c in found]
        ctx.store.replace_evidence(
            rec.id,
            source,
            list(found),
            origin=cfg.id,
            detail=detail,
            version=READER_VERSION,
            also_replaces=SERVER_SOURCES - {source},
        )
        asked.add(cfg.id)
    return asked, dropped


def _drop_older_reader_answer(
    ctx: PipelineContext, rec: FileRecord, server_id: str, detail: str = OURS_SHOWN_DETAIL
) -> bool:
    """Stop counting a Plex answer stored before answers were checked for markers made for an earlier file
    (``PLEX_CHECKED_SINCE``), once the server shows (or its item may show) our markers.

    Such an answer can't be read again to be checked, so, as when the reader can't read the server
    (``_read_server_markers``), it goes: kept, a stale Plex marker would still confirm online times timed on another
    release. A checked answer stays as it was stored, whatever ``READER_VERSION`` is now: counted, flagged as made for
    an earlier file (``Candidate.stale``), or counted while Plex couldn't tell (``STALENESS_UNKNOWN_DETAIL``; dropping
    that one would take Plex's own marker away wherever Plex can never tell, e.g. a node older than the answer). It
    is recorded as today's reader's, so it isn't due, and its item looked up, on every run after a version bump.

    Args:
        ctx: The job's context.
        rec: The file.
        server_id: The Plex server.
        detail: Why, as stored with the empty answer.

    Returns:
        Whether the stored answer was replaced.
    """
    rows = _server_rows(ctx, rec, server_id)
    if not rows:
        return False
    version = ctx.store.evidence_version(rec.id, rows[0].source, server_id)
    if version is not None and version >= PLEX_CHECKED_SINCE:
        if version != READER_VERSION:
            ctx.store.restamp_evidence_version(rec.id, rows[0].source, server_id, READER_VERSION)
        return False
    ctx.store.replace_evidence(
        rec.id,
        Source.SERVER_MARKERS,
        [],
        origin=server_id,
        detail=detail,
        version=READER_VERSION,
        also_replaces=SERVER_SOURCES - {Source.SERVER_MARKERS},
    )
    return True


def _staleness_known_now(ctx: PipelineContext, rec: FileRecord, servers: _ItemServers, owner: _Owning) -> bool:
    """Whether Plex, which couldn't tell last time whether its stored markers were made for this file, can tell now.

    Then the answer is read again and stored flagged even on a run that needs no more evidence, so decide stops
    counting markers Plex now says were made for an earlier file.
    """
    if not any(r.detail == STALENESS_UNKNOWN_DETAIL for r in _server_rows(ctx, rec, owner.config.id)):
        return False
    item_id = servers.item_id(owner)
    return bool(item_id) and _plex_types_not_made_for_file(ctx, servers, owner, cast(str, item_id)) is not None


def _server_rows(ctx: PipelineContext, rec: FileRecord, server_id: str) -> list[EvidenceRow]:
    return [r for r in ctx.store.evidence_rows(rec.id) if r.source in SERVER_SOURCES and r.origin == server_id]


_ASKED_AGAIN_DETAILS = frozenset(
    {UNUSABLE_SERVER_MARKERS_DETAIL, STALE_SERVER_MARKERS_DETAIL, STALENESS_UNKNOWN_DETAIL}
)


def _server_markers_due(ctx: PipelineContext, rec: FileRecord, server_id: str, *, first_read_only: bool) -> bool:
    rows = _server_rows(ctx, rec, server_id)
    if not rows or ctx.store.evidence_version(rec.id, rows[0].source, server_id) != READER_VERSION:
        return True
    if first_read_only:
        if not ctx.recheck_empty_server_markers:
            return False
        # Check servers: an empty answer is asked again on its backoff (RECHECK_AFTER), then no more.
        return ctx.store.server_recheck_due(rec.id, server_id, now=ctx.now(), after=RECHECK_AFTER)
    if any(r.detail in _ASKED_AGAIN_DETAILS for r in rows):
        # Unreadable, another cut, a Plex library hiding a type, markers made for an earlier file, or Plex couldn't tell
        # whether they were, last time: asked again on every run that still needs evidence.
        return True
    fetched = max(datetime.fromisoformat(r.fetched_at) for r in rows)
    if not all(r.type is None for r in rows) or ctx.now() - fetched <= EMPTY_SERVER_MARKERS_RETRY:
        return False
    if ctx.recheck_empty_server_markers:
        # Check servers keeps to its backoff for an empty answer it already read again.
        return ctx.store.server_recheck_due(rec.id, server_id, now=ctx.now(), after=RECHECK_AFTER)
    return True


def _plex_types_not_made_for_file(
    ctx: PipelineContext, servers: _ItemServers, owner: _Owning, item_id: str
) -> frozenset[MarkerType] | None:
    """The types whose markers Plex shows for this file were made for an earlier file at its path.

    Plex keeps an item's markers when its file is replaced, and only its database can tell (the HTTP API has no
    timestamps), so the publisher reads it (``types_not_made_for_file``), locally or through the Plex database node,
    briefly and stopping when the job is cancelled. Asked once per run for the file.

    Returns:
        Those types. Empty when this job may not use the server's database at all (Intro & Credits off, or the
        database write not confirmed): nothing will ever tell, so every marker counts as before. None when Plex
        couldn't tell this time (a node older than the answer, a busy or unreachable database): counted as before,
        and asked again on the next run -- a node too old to tell isn't asked again for this job's other files
        (``ctx._stale_unanswerable``).
    """
    cfg = owner.config

    def read() -> frozenset[MarkerType] | None:
        if cfg.id in ctx._stale_unanswerable:
            return None
        try:
            # Built to wait briefly: its capability check waits for the database locks too, and a busy database means
            # "can't tell" (asked again next run), never a writer's wait for every file.
            publisher = publisher_for(
                owner.server,
                cfg,
                settings_provider=lambda: _live_markers_settings(ctx, cfg),
                ui_details=False,
                db_timeout_s=STALE_READ_WAIT_S,
            )
            with cancellable_waits(servers.cancel_check):
                report = _cached_capability(ctx, cfg, publisher, wait_s=STALE_READ_WAIT_S)
                if report is None:
                    return None
                if report.state in _SETTINGS_ANSWERS:
                    return frozenset()
                if not report.ready:
                    return None
                stale = publisher.types_not_made_for_file(item_id)
            if stale is StaleAnswer.NEVER_KNOWN:
                ctx._stale_unanswerable.add(cfg.id)
                return None
            return stale
        except Exception as exc:
            log_swallowed("DEBUG", "Couldn't ask {} which markers are stale: {!r}", cfg.name, exc, exc=exc)
            return None

    return servers.stale_types(owner, read)


def _own_types_now(
    ctx: PipelineContext, rec: FileRecord, servers: _ItemServers, owner: _Owning, *, stale_counts: bool = False
) -> frozenset[MarkerType]:
    """The types a server shows markers of its own detection of for this file, read from the server on this run.

    Not from stored evidence: a stored answer with markers is never read again, and a server that lost its marker must
    be seen on the next run. The evidence read shares this answer (``_ItemServers.markers``), so a server the run
    reads anyway is asked once. "Own" comes from the same code the evidence comes from: the reader
    answers None for another cut (a Plex item with a version more than 2 s apart, another version's Emby item), an
    importer plugin's copy counts as its database (``_counted_as``), and Jellyfin's and Emby's readers leave ours out.
    Plex can't tell ours from its own, so a type this app has on the item or left there from this file is never the
    server's own, and after a failed write, when what is ours there may be unknown, no type is.

    Nor, for Plex, a type whose every marker can't be right for the file, or (unless ``stale_counts``) one whose
    markers were made for an earlier file at its path: the file is read for it. ``stale_counts`` is for a type left
    undecided once the file was read: then Plex's stale marker is still the closest there is, and "Keep Plex's" keeps
    it.
    """
    cfg = owner.config
    item_id = servers.item_id(owner)
    if not item_id:
        return frozenset()
    item_row = ctx.store.get_item_publish_state(cfg.id, item_id)
    if item_row is not None and item_row.status == "failed":
        return frozenset()
    last = ctx.store.get_publish_state(rec.id, cfg.id)
    ours = {m.type for m in (item_row.markers if item_row else ())} | {m.type for m in (last.markers if last else ())}
    found = servers.markers(owner, item_id, rec.duration_ms)
    if found is None:
        return frozenset()
    source, found, _detail = _counted_as(ctx, owner, found)
    if source is not Source.SERVER_MARKERS:
        return frozenset()
    own = frozenset(c.type for c in found) - ours
    if cfg.type is ServerType.PLEX:
        # A type whose every marker can't be right for this file means Plex hasn't really processed it for that type:
        # the file is read for it, and Plex's publisher doesn't keep those markers either (``_kept_types``). Emby's
        # plugin keeps its own rows whatever they say, so reading the file for Emby would find an answer never shown.
        limits = _file_limits(rec)
        usable = {c.type for c in found if not unusable_server_marker(c, limits)}
        own &= usable
        if own and not stale_counts:
            own -= _plex_types_not_made_for_file(ctx, servers, owner, item_id) or frozenset()
    if own and cfg.type is ServerType.PLEX and servers.part_count(owner, item_id) != 1:
        # Plex shows one marker set per item and writes a type only once every version decided it alike, so a version
        # left undecided keeps the others waiting. An item with several versions (or parts we can't count) is read as
        # before this feature.
        return frozenset()
    return own


def _kept_own_applies(ctx: PipelineContext, cfg: ServerConfig, rec: FileRecord, store: MarkerStore) -> bool:
    """Whether a stored kept status still names this server: it keeps its own now and the last run published there."""
    if store.is_use_ours(rec.id):
        return False
    try:
        keeps = _live_markers_settings(ctx, cfg).keeps_server_markers
    except Exception as exc:
        log_swallowed("WARNING", "Couldn't read the saved settings of {}: {!r}", cfg.name, exc, exc=exc)
        return False
    return keeps and store.get_publish_state(rec.id, cfg.id) is not None


def _kept_by_every_destination(
    ctx: PipelineContext,
    rec: FileRecord,
    servers: _ItemServers,
    owners: list[_Owning],
    types: frozenset[MarkerType],
    *,
    stale_counts: bool = False,
) -> frozenset[MarkerType]:
    """The types no answer of ours would be shown for: no local detector reads the file for them, and one left
    undecided has no answer of ours (``stale_counts``: see ``_own_types_now``).

    A type qualifies when every server the file's markers go to keeps its own markers ("Keep Plex's", "Keep Emby's")
    and shows its own of that type now; a locked type never does (a lock wins). Worked out on every
    run from the saved settings and what the servers show, and never stored, so switching a server to "Use ours", a
    server losing its marker or a new destination without one reads the file again. Every server's setting is checked
    before any server is asked.

    A file the user set to use this app's markers keeps none: it is read and sent like a locked one.

    Returns:
        Those types; empty when any server's settings or markers can't be read.
    """
    if ctx.store.is_use_ours(rec.id):
        return frozenset()
    candidates = types - frozenset(ctx.store.get_locked(rec.id))
    for owner in owners:
        # Only a type a server can show can be its own: a recap under Plex asks no server.
        candidates &= supported_types_for(owner.config.type)
    if not candidates or not owners:
        return frozenset()
    try:
        if not all(_live_markers_settings(ctx, owner.config).keeps_server_markers for owner in owners):
            return frozenset()
    except Exception as exc:
        log_swallowed(
            "WARNING", "Couldn't read the saved server settings for {}: {!r}", rec.canonical_path, exc, exc=exc
        )
        return frozenset()
    for owner in owners:
        candidates &= _own_types_now(ctx, rec, servers, owner, stale_counts=stale_counts)
        if not candidates:
            break
    return candidates


def _row(
    cfg: ServerConfig,
    adapter_name: str,
    status: ServerStatus,
    message: str,
    path: str,
    *,
    reason_code: str | None = None,
    kept_types: frozenset[MarkerType] = frozenset(),
) -> dict:
    row: dict[str, Any] = {
        "server_id": cfg.id,
        "server_name": cfg.name,
        "server_type": cfg.type.value,
        "adapter_name": adapter_name or "markers",
        "status": status.value,
        "message": message,
        "canonical_path": path,
        "frame_source": "",
        "output_paths": [],
        # The item's kept types as of this same write, under the same lock the write itself already took (see
        # ``_ITEM_LOCKS`` above) -- so the job log's per-server line (``_server_result``) can read it straight
        # from here instead of taking that lock again just to log, which would otherwise queue behind another
        # version's write to the same item with no bound.
        "kept_types": kept_types,
    }
    if reason_code:
        row["reason_code"] = reason_code
    return row


def _plex_pass_unknown(report: CapabilityReport) -> bool:
    return "plex_pass" in report.details and report.details["plex_pass"] is None


def _still_fresh(ctx: PipelineContext, cached: tuple[float, CapabilityReport] | None) -> bool:
    if cached is None:
        return False
    ttl = ctx.capability_ttl_s
    if _plex_pass_unknown(cached[1]):
        ttl = min(ttl, PLEX_PASS_UNKNOWN_TTL_S)
    return time.monotonic() - cached[0] < ttl


def cached_capability(ctx: PipelineContext, cfg: ServerConfig, publisher: MarkerPublisher) -> CapabilityReport:
    """Per-server capability, cached for ``capability_ttl_s``; one fetch per server even when every check thread misses.

    An off or unconfirmed answer isn't cached: Plex reads it from the saved settings, and switching Intro & Credits
    back on must reach the job's next file, not one 5 minutes later. Nor is one that gave up on a busy database
    (``details["db_busy"]``), nor one that waits for a Plex database node that didn't answer or is still to be checked
    (``details["node_waits"]``), nor one this app refused to send to the node (``details["node_refused"]``: turned off,
    or its new id held until its key is typed again), which the Nodes page or the registry's next check lifts. A ready
    Plex whose Plex Pass didn't answer is reused for ``PLEX_PASS_UNKNOWN_TTL_S`` only.
    """
    report = _cached_capability(ctx, cfg, publisher, wait_s=None)
    assert report is not None  # waiting without a bound always gets the check
    return report


def _cached_capability(
    ctx: PipelineContext, cfg: ServerConfig, publisher: MarkerPublisher, *, wait_s: float | None
) -> CapabilityReport | None:
    """:func:`cached_capability`, waiting at most ``wait_s`` for another thread's check of the server to finish.

    That check may wait minutes for a busy Plex database, so a caller that must answer briefly (the read of which Plex
    markers were made for an earlier file) waits in slices that stop once the job is cancelled
    (``base.cancellable_waits``), and gets None when the wait runs out. ``wait_s`` None waits for it.
    """
    cached = ctx._capabilities.get(cfg.id)
    if _still_fresh(ctx, cached):
        return cast(tuple[float, CapabilityReport], cached)[1]
    with ctx._capability_guard:
        lock = ctx._capability_locks.setdefault(cfg.id, threading.Lock())
    if wait_s is None:
        lock.acquire()
    elif not _acquire_briefly(lock, wait_s):
        return None
    try:
        cached = ctx._capabilities.get(cfg.id)
        if _still_fresh(ctx, cached):
            return cast(tuple[float, CapabilityReport], cached)[1]
        report = publisher.capability()
        _note_node_without_part_length(ctx, cfg, report)
        if report.details.get("db_busy") or report.details.get("node_waits") or report.details.get("node_refused"):
            # A database busy just now, or a Plex database node a check or the Nodes page may clear seconds from now,
            # says nothing about the job's next file, which asks again.
            ctx._capabilities.pop(cfg.id, None)
        elif report.state not in _SETTINGS_ANSWERS:
            ctx._capabilities[cfg.id] = (time.monotonic(), report)
        return report
    finally:
        lock.release()


def _note_node_without_part_length(ctx: PipelineContext, cfg: ServerConfig, report: CapabilityReport) -> None:
    """Say once per job per server that its Plex database node is too old to send Plex's part length.

    The publish still succeeds; only the clamp to a cut-short file's playable part is missing. Not an error.
    """
    agent = report.details.get("agent")
    version = agent.get("version") if isinstance(agent, dict) else ""
    if not (report.ready and version and agent_older_than(version, PART_LENGTH_AGENT_VERSION)):
        return
    with ctx._budget_lock:
        first = cfg.id not in ctx._old_node_warned
        ctx._old_node_warned.add(cfg.id)
    if first:
        logger.info(
            "Update the Plex database node to {} so markers stay inside the part of a cut-short file that plays.",
            PART_LENGTH_AGENT_VERSION,
        )


def _acquire_briefly(lock: threading.Lock, wait_s: float) -> bool:
    """Take ``lock`` within ``wait_s``, giving up early once this thread's job is cancelled (``wait_cancelled``)."""
    deadline = time.monotonic() + wait_s
    while not wait_cancelled():
        left = deadline - time.monotonic()
        if left <= 0:
            return False
        if lock.acquire(timeout=min(WAIT_SLICE_S, left)):
            return True
    return False


def identity_changed(rec: FileRecord) -> bool:
    """Whether the file on disk is no longer the one this record describes (path + size + mtime).

    Args:
        rec: The stored file record.

    Returns:
        True when the file was replaced or is gone, so nothing stored about it can be trusted.
    """
    return disk_identity(rec.canonical_path) != (rec.size, rec.mtime_ns)


def _one_version_shows_other_times(cfg: ServerConfig, item_row: ItemPublishStateRow, wanted: list[Marker]) -> bool:
    """Whether a one-version Plex item holds times of ours other than decided for a type both have.

    A one-version item holds other times when Plex's own length of a cut-short file cut a marker short
    (``publishers.plex_db``): sending it again is what restores the full marker once Plex measures the file again. So
    does an item written before 2026-09-25, which kept its earlier times when a decision moved by under
    ``VERSION_AGREEMENT_MS``. Neither changes the decision, so the publish basis still matches and only this sends it
    again.
    """
    if cfg.type is not ServerType.PLEX or item_row.item_files is None or len(item_row.item_files) != 1:
        return False
    for mtype in {m.type for m in item_row.markers}:
        decided = [m for m in wanted if m.type is mtype]
        if decided and not same_times([m for m in item_row.markers if m.type is mtype], decided):
            return True
    return False


def _previous_on_item(item_row: ItemPublishStateRow | None, publisher: MarkerPublisher) -> list[Marker] | None:
    """What this app last left on the server item, from any file (None = unknown).

    Plex serves one set per item across its versions, so this is the item's record, not the file's. After a failed
    write it is still exact for an atomic publisher (Plex: one transaction); the Jellyfin plugin may have stored data
    before its error, so there it is unknown, and a publisher then clears what it can prove is ours.
    """
    if item_row is None:
        return []
    if item_row.status == "failed" and not publisher.atomic_writes:
        return None
    return list(item_row.markers)


def _consent_problem(ctx: PipelineContext, cfg: ServerConfig, path: str) -> str | None:
    """Why the saved settings no longer allow writing this file to this server, or None when they do.

    A Plex block whose database-write confirmation was cleared loads as off.
    """
    live = ctx.live_config(cfg.id)
    if live is None:
        return "This server was removed"
    if not live.enabled:
        return "This server is turned off on the Servers page"
    if not load_server(live.markers, live.type.value).enabled:
        return SERVER_MARKERS_OFF
    if live.exclude_paths and is_path_excluded(path, live.exclude_paths):
        return "This file is excluded on this server"
    if not marker_matches(path, [live]):
        return "This library isn't selected for Intro & Credits on this server"
    return None


def _shown_on_server(
    publisher: MarkerPublisher,
    cfg: ServerConfig,
    item_id: str,
    ours: list[Marker],
    kept_types: frozenset[MarkerType],
    item_files: tuple[str, ...] | None,
) -> Shown | None:
    """What the server shows of ``ours`` (and of the types it keeps as its own, and of the item's versions) now.

    Returns:
        None when it couldn't be read.
    """
    try:
        return publisher.shows(item_id, ours, kept_types=kept_types, item_files=item_files)
    except Exception as exc:
        # A transient read problem mustn't fail or rewrite a file whose records say it is up to date.
        log_swallowed(
            "DEBUG", "Couldn't read back the markers on {} for item {}: {!r}", cfg.name, item_id, exc, exc=exc
        )
        return None


def _live_markers_settings(ctx: PipelineContext, cfg: ServerConfig) -> ServerMarkersSettings:
    live = ctx.live_config(cfg.id)
    if live is None or not live.enabled:
        return load_server(None, cfg.type.value)
    return load_server(live.markers, live.type.value)


def _busy_wording(ctx: PipelineContext, message: str, path: str) -> str:
    """A busy database's message for a file's row: "this job tries again in a few minutes" only where the job does queue
    the file's retry (``PipelineContext.promise_busy_retry``), its own "trying again on the next job" otherwise."""
    if not ctx.promise_busy_retry(path):
        return message
    return message.replace(NEXT_RUN, RETRY_SOON).replace(LEGACY_NEXT_RUN, RETRY_SOON)


def _record_not_written(
    store: MarkerStore,
    rec: FileRecord,
    cfg: ServerConfig,
    status: ServerStatus,
    message: str,
    *,
    name: str = "",
    item_id: str | None = None,
    reason_code: str | None = None,
) -> dict:
    """Record that a file's markers weren't sent to a server this time, so the next run sends them.

    Args:
        store: markers.db.
        rec: The file.
        cfg: The server.
        status: The row's status.
        message: Why nothing was sent.
        name: The publisher's name, when one was built.
        item_id: The server's item, when known; else the file keeps the one it was last on.
        reason_code: The row's reason code.

    Returns:
        The server's row.
    """
    last = store.get_publish_state(rec.id, cfg.id)
    store.clear_publish_basis(rec.id, cfg.id)
    store.set_publish_state(
        rec.id,
        cfg.id,
        item_id=item_id or (last.item_id if last else None),
        markers=None,
        status=STATE_BY_STATUS[status],
        message=message,
    )
    return _row(cfg, name, status, message, rec.canonical_path, reason_code=reason_code)


def _publish_to(
    owner: _Owning,
    rec: FileRecord,
    markers: dict[MarkerType, tuple[Marker, ...]],
    servers: _ItemServers,
    ctx: PipelineContext,
    phase: Callable[[str], None],
    *,
    kept_own: frozenset[MarkerType] = frozenset(),
    brief_db_wait: bool = False,
    notes: RunNotes | None = None,
    cancellable: bool = False,
) -> dict:
    """Send a file's decided markers to one server and record the result (``_ServerPublish``).

    Args:
        owner: The server and its client.
        rec: The file.
        markers: The file's stored markers by type.
        servers: The file's item ids on its servers.
        ctx: The job's context.
        phase: Told what the run is doing.
        kept_own: Types left undecided while every server keeps its own and shows one. The row's wording names them,
            and the file is recorded on its item even with nothing to send; what is sent is exactly what an undecided
            type sends.
        brief_db_wait: A worker whose job retries a busy write waits for Plex's database only
            ``plex_db.locks.WORKER_BUSY_TIMEOUT_S`` (the retry comes a few minutes later), also for another thread's
            check of it.
        notes: So the job log's "Sent to" line can say "our last sent" (``RunNotes.sent_before``); None: unknown, the
            manual "publish now" path logs nothing.
        cancellable: The caller's job can be cancelled (``cancellable_waits``), which ends the wait for the item's
            lock.

    Returns:
        The server's row.

    Raises:
        _FileChangedError: The file changed on disk before it was written.
    """
    return _ServerPublish(
        owner,
        rec,
        markers,
        servers,
        ctx,
        phase,
        kept_own=kept_own,
        brief_db_wait=brief_db_wait,
        notes=notes,
        cancellable=cancellable,
    ).run()


class _ServerPublish:
    """One file's publish to one server (``_publish_to`` documents the arguments): check the server takes markers, find
    the item, and under the item's lock decide whether it needs a write, write and record."""

    # Set by ``_check_server``, ``run`` and ``_read_records``.
    publisher: MarkerPublisher
    item_id: str
    wanted: list[Marker]
    decided_hash: str
    basis: tuple[str, int] | None
    own_previous: list[Marker] | None
    attempted_item: str
    # The types locked for this send only ("use ours"); None when the send keeps their real lock state.
    locked_types: frozenset[MarkerType] | None

    def __init__(
        self,
        owner: _Owning,
        rec: FileRecord,
        markers: dict[MarkerType, tuple[Marker, ...]],
        servers: _ItemServers,
        ctx: PipelineContext,
        phase: Callable[[str], None],
        *,
        kept_own: frozenset[MarkerType],
        brief_db_wait: bool,
        notes: RunNotes | None,
        cancellable: bool,
    ) -> None:
        self.owner = owner
        self.rec = rec
        self.servers = servers
        self.ctx = ctx
        self.phase = phase
        self.kept_own = kept_own
        self.brief_db_wait = brief_db_wait
        self.notes = notes
        self.cancellable = cancellable
        self.cfg = cfg = owner.config
        self.path = rec.canonical_path
        self.vendor = cfg.type.value.capitalize()
        self.db_timeout_s = ctx.db_timeout_s
        if self.db_timeout_s is None and brief_db_wait:
            self.db_timeout_s = WORKER_BUSY_TIMEOUT_S
        self.store = store = ctx.store
        if store.is_use_ours(rec.id):
            # A lock already beats "Keep Plex's" / "Keep Emby's" in every publisher, so the file's markers go out as
            # locked copies. The stored ones stay unlocked: this is a choice about sending, not a user's edit.
            # Only the publisher is sent them: what is recorded of the send keeps the markers' real lock state.
            self.locked_types = frozenset(mtype for mtype, spans in markers.items() if any(m.locked for m in spans))
            markers = {mtype: tuple(replace(m, locked=True) for m in spans) for mtype, spans in markers.items()}
        else:
            self.locked_types = None
        self.markers = markers
        self.publisher_name = ""  # until ``_check_server`` builds the publisher
        self.last = store.get_publish_state(rec.id, cfg.id)

    def run(self) -> dict:
        refused = self._check_server()
        if refused is not None:
            return refused
        item_id = self.servers.item_id(self.owner)
        if not item_id:
            why = self.servers.lookup_error(self.owner)
            if why is not None:
                message = f"Couldn't ask {self.vendor} for this file: {why}"
                return self._not_written(ServerStatus.WAITING, message, reason_code=LOOKUP_FAILED)
            message = "Not in this server's library yet"
            return self._not_written(ServerStatus.WAITING, message, reason_code=NOT_IN_LIBRARY)
        self.item_id = item_id
        self._read_records()
        return self._under_item_lock()

    def _not_written(
        self, status: ServerStatus, message: str, *, item_id: str | None = None, reason_code: str | None = None
    ) -> dict:
        return _record_not_written(
            self.store,
            self.rec,
            self.cfg,
            status,
            message,
            name=self.publisher_name,
            item_id=item_id,
            reason_code=reason_code,
        )

    def _check_server(self) -> dict | None:
        """Build the publisher and check the server can take markers now.

        Returns:
            None to go on, else the server's row saying why nothing was sent.
        """
        ctx, cfg, path, store = self.ctx, self.cfg, self.path, self.store
        owner, brief_db_wait, db_timeout_s = self.owner, self.brief_db_wait, self.db_timeout_s
        publisher = publisher_for(
            owner.server,
            cfg,
            sibling_markers=lambda p: markers_for_path(store, p),
            item_record=lambda other: item_record_for(store, cfg.id, other),
            settings_provider=lambda: _live_markers_settings(ctx, cfg),
            ui_details=False,  # Plex's own detection settings are for the Edit dialog: one more Plex request per check
            db_timeout_s=db_timeout_s,
        )
        self.publisher, self.publisher_name = publisher, publisher.name
        # Another thread's check of the same Plex server can itself wait minutes for its busy database.
        capability_wait_s = db_timeout_s if brief_db_wait and cfg.type is ServerType.PLEX else None
        try:
            report = _cached_capability(ctx, cfg, publisher, wait_s=capability_wait_s)
        except Exception as exc:
            log_swallowed("WARNING", "Couldn't check whether {} can receive markers: {!r}", cfg.name, exc, exc=exc)
            message = f"Couldn't check this server: {type(exc).__name__}"
            return self._not_written(ServerStatus.FAILED, message)
        if report is None:
            if wait_cancelled():
                return self._not_written(ServerStatus.FAILED, WAIT_CANCELLED)
            message = _busy_wording(
                ctx, f"Another Intro & Credits task is still checking this Plex server; {NEXT_RUN}", path
            )
            return self._not_written(ServerStatus.FAILED, message, reason_code=PLEX_DB_BUSY)
        if report.details.get("db_busy"):
            # The check gave up on a busy database: the file fails as a busy write does, and the job retries it.
            return self._not_written(
                ServerStatus.FAILED,
                _busy_wording(ctx, report.message, path),
                reason_code=PLEX_DB_BUSY,
            )
        if not report.ready:
            return self._not_written(ServerStatus.SKIPPED, report.message or report.state.value)
        if _plex_pass_unknown(report):
            # Plex serves no markers without a Pass. Usually Plex is restarting: a file a few seconds later
            # asks again and the job retries this one.
            return self._not_written(
                ServerStatus.WAITING,
                "Can't reach Plex to confirm Plex Pass",
                reason_code=PLEX_PASS_UNKNOWN,
            )
        return None

    def _read_records(self) -> None:
        """What is sent, what this file last sent here and the item that sending it is recorded against."""
        cfg, rec, last, item_id, publisher = self.cfg, self.rec, self.last, self.item_id, self.publisher
        if self.notes is not None:
            # A row's own ``markers`` field is trustworthy as what the server was last sent whenever it's non-empty (a
            # WAITING row can still store ``published=ours``; a FAILED row keeps the last WRITTEN set, per
            # ``_record_not_written``: "rows that don't know the item keep the last one") or when the status really is
            # ``written`` (which can itself carry an empty tuple -- markers we deliberately cleared, still a known
            # answer). A merge or split can move the file to a different item since that row was stored, whose markers
            # we've never sent.
            known = last is not None and last.item_id == item_id and (last.status == "written" or last.markers)
            self.notes.sent_before[cfg.id] = tuple(last.markers) if last is not None and known else None

        self.wanted = publisher.project([m for spans in self.markers.values() for m in spans])
        self.decided_hash = MarkerStore.markers_hash(self.wanted)
        self.basis = self.store.get_publish_basis(rec.id, cfg.id)
        # After a merge or split the file's part still carries what it published on its old item.
        moved = last is not None and last.item_id is not None and last.item_id != item_id and bool(last.markers)
        self.own_previous = list(last.markers) if last is not None and moved else None
        # Until the write lands, the old item is where this file's markers are: a failed attempt keeps pointing there
        # so the next run offers them again.
        self.attempted_item = (last.item_id if last is not None and moved else None) or item_id

    def _unchanged(self, item_version: int) -> bool:
        # Neither this file's decided set nor the item changed since this file last published there: another
        # version's publish (or failure) on the same Plex item changes the item row's version, and this file's own
        # failed attempts clear its basis.
        return (
            self.last is not None
            and self.last.item_id == self.item_id
            and self.last.status == "written"
            and self.basis == (self.decided_hash, item_version)
        )

    def _shown_differently(self, ours: list[Marker]) -> str:
        # How the server shows some of ours other than decided (Emby: credits that end before the file does).
        return self.publisher.projection_note(ours, duration_ms=self.rec.duration_ms)

    def _up_to_date(self, kept_types: frozenset[MarkerType]) -> dict:
        kept = kept_note(kept_types, self.wanted, self.vendor, not_decided=self.kept_own)
        message = with_kept_note("", kept) or "Up to date"
        shown = self._shown_differently([m for m in self.wanted if m.type not in kept_types])
        message = with_kept_note(message, shown)
        return _row(self.cfg, self.publisher.name, ServerStatus.UP_TO_DATE, message, self.path, kept_types=kept_types)

    def _under_item_lock(self) -> dict:
        """Hold the item's lock from reading what is ours on it until the result is recorded (lock order: see
        ``KeyedLocks``). Items one write covers together (``items_sharing_files``) are all held, taken in sorted order
        so two publishes can't each wait for the other's."""
        ctx, cfg = self.ctx, self.cfg
        # The holder writes under this lock and may sit out its own database wait there, so waiting for it is bounded
        # like that wait. A worker's brief wait ends it for Plex only: just a busy Plex write is retried by the job.
        item_wait_s = self.db_timeout_s if cfg.type is ServerType.PLEX else ctx.db_timeout_s
        give_up_at = None if item_wait_s is None else time.monotonic() + item_wait_s

        def _stop_waiting() -> None:
            if wait_cancelled() or (give_up_at is not None and time.monotonic() >= give_up_at):
                raise _ItemBusyError

        # Nothing ends the wait of a run that can't be cancelled and has no database bound.
        while_waiting = _stop_waiting if self.cancellable or give_up_at is not None else None
        try:
            with ExitStack() as held:
                for item_id in sorted({self.item_id, *self.publisher.items_sharing_files(self.item_id)}):
                    held.enter_context(_ITEM_LOCKS.hold((cfg.id, item_id), while_waiting=while_waiting))
                return self._publish_item()
        except _ItemBusyError:
            if wait_cancelled():
                return self._not_written(ServerStatus.FAILED, ITEM_WAIT_CANCELLED)
            message = f"Another Intro & Credits task is still publishing this item; {NEXT_RUN}"
            busy = None
            if cfg.type is ServerType.PLEX:
                message, busy = _busy_wording(ctx, message, self.path), PLEX_DB_BUSY
            return self._not_written(ServerStatus.FAILED, message, item_id=self.attempted_item, reason_code=busy)

    def _publish_item(self) -> dict:
        ctx, cfg, path = self.ctx, self.cfg, self.path
        # The job's registry is a snapshot: switching Intro & Credits (or the server, or a library) off must stop
        # a running or paused job's very next write.
        try:
            refused = _consent_problem(ctx, cfg, path)
        except Exception as exc:
            log_swallowed("WARNING", "Couldn't read the saved settings of {}: {!r}", cfg.name, exc, exc=exc)
            ctx._capabilities.pop(cfg.id, None)
            message = f"Couldn't read this server's saved settings ({type(exc).__name__})"
            return self._not_written(ServerStatus.FAILED, message)
        if refused:
            ctx._capabilities.pop(cfg.id, None)
            return self._not_written(ServerStatus.SKIPPED, refused)
        item_row = self.store.get_item_publish_state(cfg.id, self.item_id)
        # A forced re-detect and a waiting row always look at the item again: a version may have been added (never
        # decided) or removed without this file's decision or the item row changing.
        if not ctx.force and item_row is not None and self._unchanged(item_row.version):
            reason = self._why_send_again(item_row)
            if isinstance(reason, dict):
                return reason
            logger.info("{} item {}: {}; publishing again", cfg.name, self.item_id, reason)
        return self._send(item_row)

    def _why_send_again(self, item_row: ItemPublishStateRow) -> str | dict:
        """Read back an item whose records say it is up to date.

        Returns:
            Why it is written again, else the up-to-date row.
        """
        ctx, cfg, publisher, item_id, wanted = self.ctx, self.cfg, self.publisher, self.item_id, self.wanted
        # Our records can't see the server: its own detection, or a rescan of the file, can drop or replace ours.
        # Whether a type is kept as the server's own (Keep Plex's) is the publisher's call, so any difference
        # goes through its write; so does a kept type once the server is set to restore ours.
        reason: str
        if not item_row.markers and not item_row.kept_types:
            return self._up_to_date(item_row.kept_types)  # nothing of ours there to look for
        if _one_version_shows_other_times(cfg, item_row, wanted):
            reason = "it shows other times than decided"
        else:
            shown = _shown_on_server(
                publisher, cfg, item_id, list(item_row.markers), item_row.kept_types, item_row.item_files
            )
            if shown is None:
                return {**self._up_to_date(item_row.kept_types), READ_BACK_FAILED: True}
            # A kept type goes back to ours once the server is set to use ours — and once the user locks it, since
            # a marker the user adjusted or locked wins over "Keep Plex's" / "Keep Emby's".
            # A lock alone doesn't change the decided times, so without this the unchanged test above would leave
            # the server showing its own markers for a type the user just took over.
            # The other episodes of a multi-episode file have their own kept types, and only this file runs.
            kept = item_row.kept_types | publisher.sibling_kept_types(item_id)
            released = bool(kept) and (
                not _live_markers_settings(ctx, cfg).keeps_server_markers
                or bool(kept & {m.type for m in wanted if m.locked})
            )
            if shown is Shown.OURS and not released:
                return self._up_to_date(item_row.kept_types)
            reasons = {
                Shown.OURS: "set to restore this app's markers",
                Shown.VERSIONS_CHANGED: "the item's versions changed since last run",
                Shown.GONE: "the server no longer has this item",
            }
            reason = reasons.get(shown, f"markers {shown.value} since last run")
        return reason

    def _send(self, item_row: ItemPublishStateRow | None) -> dict:
        """Write the item (when there is anything to send or record) and record the result."""
        ctx, cfg, rec, path, store = self.ctx, self.cfg, self.rec, self.path, self.store
        publisher, item_id, wanted, markers = self.publisher, self.item_id, self.wanted, self.markers
        own_previous, kept_own, phase = self.own_previous, self.kept_own, self.phase
        attempted_item = self.attempted_item
        previous = _previous_on_item(item_row, publisher)
        # A kept type is released by the write alone: Emby's plugin still stores ours for it out of sight, and a Plex
        # record left holding one would be read back as drift on every Check servers run. Plex sends nothing then.
        holds_kept = item_row is not None and bool(item_row.kept_types)
        # A type left to the server's own marker goes through the write too, which sends nothing (no markers, nothing
        # of ours before) but records the file on its item, so Check servers reads the server's own marker back.
        nothing_to_send = not wanted and previous == [] and own_previous is None and not holds_kept
        if nothing_to_send and not kept_own:
            message = "This server can't show the markers found for this file" if markers else "No markers found"
            return _row(cfg, publisher.name, ServerStatus.NONE, message, path)

        if identity_changed(rec):
            raise _FileChangedError(path)
        phase(f"Publishing to {cfg.name}…")
        try:
            result = publisher.write(
                item_id,
                wanted,
                previous=previous,
                own_previous=own_previous,
                duration_ms=rec.duration_ms,
                canonical_path=path,
                kept_types=item_row.kept_types if item_row is not None else frozenset(),
                limits=_file_limits(rec),
            )
        except ItemNotFoundError as exc:
            return self._not_written(
                ServerStatus.WAITING,
                str(exc),
                item_id=attempted_item,
                reason_code=NOT_IN_LIBRARY,
            )
        except PublishError as exc:
            if exc.state not in (None, Capability.READY):
                # The server stopped being able to take markers (DB moved, Plex down, schema changed): check it again.
                # Per-item failures carry no state and say nothing about the server.
                ctx._capabilities.pop(cfg.id, None)
            store.set_item_publish_state(cfg.id, item_id, None, "failed")
            # A database locked past the wait is usually free again within minutes: the job retries the file, and
            # only then does the row say so.
            busy = PLEX_DB_BUSY if isinstance(exc, DatabaseBusyError) else None
            message = _busy_wording(ctx, str(exc), path) if busy else str(exc)
            return self._not_written(ServerStatus.FAILED, message, item_id=attempted_item, reason_code=busy)
        except Exception as exc:
            logger.exception("Publishing markers to {} failed for {}", cfg.name, path)
            store.set_item_publish_state(cfg.id, item_id, None, "failed")
            message = f"{type(exc).__name__}: {exc}"
            return self._not_written(ServerStatus.FAILED, message, item_id=attempted_item)

        return self._record(item_row, result, nothing_to_send=nothing_to_send)

    def _record(self, item_row: ItemPublishStateRow | None, result: PublishResult, *, nothing_to_send: bool) -> dict:
        """Record a write that went through, and build its row."""
        cfg, rec, store, publisher = self.cfg, self.rec, self.store, self.publisher
        item_id, wanted, vendor = self.item_id, self.wanted, self.vendor
        ours = sorted(result.ours, key=lambda m: (m.start_ms, m.type.value))
        if self.locked_types is not None:
            # The use-ours locking was for this send only: recorded as locked, the copies would read back as the user's
            # lock (``previous``, and the removal of a server's own row of that type).
            ours = [m if m.type in self.locked_types else replace(m, locked=False) for m in ours]
        changed, kept, replaced_own = result.changed, result.kept_types, result.replaced_own
        if nothing_to_send and item_row is not None and item_row.status != "written":
            # Nothing was sent: another version's failed write stays on record for its retry (files_of_failed_items).
            version = item_row.version
        else:
            version = store.set_item_publish_state(
                cfg.id, item_id, ours, "written", kept_types=kept, item_files=result.item_files
            )
            # The other episodes of a multi-episode file were written with it: each keeps its own record, read back and
            # passed to the next write like the item's.
            for other, (other_ours, other_kept) in result.siblings.items():
                store.set_item_publish_state(
                    cfg.id,
                    other,
                    sorted(other_ours, key=lambda m: (m.start_ms, m.type.value)),
                    "written",
                    kept_types=other_kept,
                    item_files=result.item_files,
                )
        if not changed and self._unchanged(version):
            return self._up_to_date(kept)  # a forced run whose write changed nothing
        store.set_publish_basis(rec.id, cfg.id, decided_hash=self.decided_hash, item_version=version)
        note = with_kept_note(kept_note(kept, wanted, vendor, not_decided=self.kept_own), self._shown_differently(ours))
        # Ours replaced markers the server keeps: the user's lock, or the server's markers were made for an earlier
        # file.
        override = with_sentence(
            replaced_own_note(replaced_own, vendor),
            replaced_stale_note(result.replaced_stale, vendor),
        )

        if ours:
            message = f"{len(ours)} marker(s)"
        else:
            message = "Cleared this app's markers from this server" if changed or not note else ""
        message = with_sentence(with_kept_note(message, note), override)
        store.set_publish_state(
            rec.id,
            cfg.id,
            item_id=item_id,
            markers=ours,
            status=STATE_BY_STATUS[ServerStatus.WRITTEN],
            message=message,
        )
        written = _row(cfg, publisher.name, ServerStatus.WRITTEN, message, self.path, kept_types=kept)
        # Recorded either way, but only a write that changed the server says so: it already showed this.
        if not changed:
            return self._up_to_date(kept)
        # The user's lock took the server's own markers off it although the server keeps its own: the row names the
        # types so the Inspector and the editor can say which servers that happened on.
        if replaced_own:
            written[REPLACED_OWN] = [t.value for t in MarkerType if t in replaced_own]
        return written


class FileNotAnalysedError(Exception):
    """The file has no stored duration, so nothing can be published for it yet (it was never detected)."""


class FileChangedError(Exception):
    """The file on disk is no longer the one markers.db describes."""


def publish_now(
    canonical_path: str,
    *,
    registry: Any,
    live_config: Callable[[str], ServerConfig | None] = live_server_config,
    deadline_s: float = PUBLISH_NOW_DEADLINE_S,
    lock_wait_s: float = PUBLISH_NOW_LOCK_WAIT_S,
    clock: Callable[[], float] = time.monotonic,
) -> list[dict]:
    """Publish a file's stored markers to every owning server once, inside one bounded web request.

    This is the Inspector editor's publish, not a job: it takes no worker slot, queues nothing and starts no thread,
    and every server it reaches goes through the same ``_publish_to`` a job uses — the same ``previous``,
    ``duration_ms``, ``canonical_path``, ``own_previous`` and ``kept_types`` arguments, the same ``publish_state`` rows
    and the same messages (types the last run left to the servers' own markers read from its stored decisions), so
    Check servers can't tell the two apart.

    The bound has two halves. Each of a server's own calls is capped by its ``ServerConfig.timeout`` (HTTP), which the
    caller shortens for this path, or by ``PUBLISH_NOW_DB_WAIT_S`` (Plex's database locks) — **per call**, so a Plex
    leg that checks the server and then writes can spend that wait several times over (a wait for another publish of
    the same server item is bounded by ``PUBLISH_NOW_DB_WAIT_S`` too). On top of that, ``deadline_s``
    is a start gate: a server the fan-out hasn't started by then isn't started at all, its row says so and its publish
    basis is cleared, so the next run publishes it. So N slow servers can't multiply, and one server already under way
    runs to a small multiple of the shortened wait instead of a small multiple of ``plex_db.locks.BUSY_TIMEOUT_S``.

    Args:
        canonical_path: Local path of the file (already validated by the caller).
        registry: A ``ServerRegistry``, ideally built with shortened per-server timeouts.
        live_config: A server's saved config right now; consent is read from it before every write, as in a job.
        deadline_s: Seconds the whole fan-out may take before the servers left are reported instead of contacted.
        lock_wait_s: Seconds to wait for a job that is running this file right now.
        clock: Monotonic clock (tests pass a fake).

    Returns:
        One row per owning server, in registry order, in the job's ``publisher_rows`` shape. Servers with Intro &
        Credits off are included, as ``markers_skipped`` rows saying why.

    Raises:
        FileNotAnalysedError: The file isn't in markers.db, or its duration was never read.
        FileChangedError: The file on disk changed since it was analysed.
    """
    store = get_marker_store()
    rec = store.get_file(canonical_path)
    if rec is None or not rec.duration_ms:
        raise FileNotAnalysedError(canonical_path)
    if identity_changed(rec):
        raise FileChangedError(canonical_path)
    ctx = PipelineContext(
        registry=registry,
        config=None,  # only build_context's detector checks read it; this path runs no detector
        settings=get_global_settings(),
        store=store,
        priority=lambda: PRIORITY_LOW,
        ffprobe="",  # nothing here probes: the file was probed by the run that stored its duration
        clients={},
        local_detectors=(),
        chromaprint=ChromaprintState.ABSENT,
        credits_text=TextDetState.ABSENT,
        live_config=live_config,
        db_timeout_s=PUBLISH_NOW_DB_WAIT_S,
    )
    item = ProcessableItem(canonical_path=canonical_path, server_id="", item_id_by_server={})
    owning = _owning_servers(item, ctx)
    marker_owners = _marker_owners(owning, canonical_path)
    owner_ids = {owner.config.id for owner in marker_owners}
    servers = _ItemServers(item, marker_owners)
    markers = store.get_markers(rec.id)
    decisions = store.get_decisions(rec.id)
    # The types the file's last run left to the servers' own markers, so the rows say so as that run's did.
    kept_own = frozenset(mtype for mtype, d in decisions.items() if is_kept_own(d.status, d.reason))
    stop_at = clock() + deadline_s

    rows = []
    # A job already running this file decided from the evidence as it was before the save, so letting the two publish
    # at once could leave the user's edit on markers.db and the old answer on the servers. Waiting for the whole run
    # would block a web thread for minutes, so the request gives up quickly and leaves the publish to the next run.
    with _PATH_LOCKS.try_hold(canonical_path, lock_wait_s) as taken:
        for owner in owning:
            cfg = owner.config
            if cfg.id not in owner_ids:
                try:
                    refused = _consent_problem(ctx, cfg, canonical_path)
                except Exception as exc:
                    log_swallowed("WARNING", "Couldn't read the saved settings of {}: {!r}", cfg.name, exc, exc=exc)
                    refused = f"Couldn't read this server's saved settings ({type(exc).__name__})"
                rows.append(_row(cfg, "", ServerStatus.SKIPPED, refused or SERVER_MARKERS_OFF, canonical_path))
                continue
            if not taken:
                rows.append(_record_not_written(store, rec, cfg, ServerStatus.WAITING, PUBLISH_BUSY_MESSAGE))
                continue
            if clock() >= stop_at:
                rows.append(_record_not_written(store, rec, cfg, ServerStatus.FAILED, PUBLISH_DEADLINE_MESSAGE))
                continue
            try:
                # Only a server that still keeps its own and took the last run's rows: one switched to Use ours or
                # added since gets what an undecided type gets.
                left = kept_own if _kept_own_applies(ctx, cfg, rec, store) else frozenset()
                rows.append(_publish_to(owner, rec, markers, servers, ctx, _no_phase, kept_own=left))
            except _FileChangedError:
                message = "The file changed while it was being published"
                rows.append(_record_not_written(store, rec, cfg, ServerStatus.FAILED, message))
            except Exception as exc:
                logger.exception("Publishing the user's markers to {} failed for {}", cfg.name, canonical_path)
                message = f"{type(exc).__name__}: {exc}"
                rows.append(_record_not_written(store, rec, cfg, ServerStatus.FAILED, message))
    return rows


def _summary(
    decisions: dict[MarkerType, TypeDecision], types: frozenset[MarkerType], budget_exhausted: tuple[str, ...] = ()
) -> str:
    parts = []
    for mtype in MarkerType:
        d = decisions[mtype]
        if mtype not in types and not d.is_locked:
            continue
        if d.status is DecisionStatus.DECIDED and d.markers:
            spans = ", ".join(
                f"{clock(m.start_ms)}{TIME_RANGE_DASH}{clock(m.end_ms)} ({', '.join(source_names(m.decided_by))})"
                for m in d.markers
            )
            parts.append(f"{mtype.value} {spans}")
        elif d.status is DecisionStatus.DISABLED:
            # Only a type every server keeps its own of is off among the enabled types (``kept_own_reason``).
            parts.append(f"{mtype.value}: {d.reason}")
        elif d.reason == NO_EVIDENCE_REASON:
            parts.append(f"{mtype.value}: none")
        else:
            parts.append(f"{mtype.value}: none ({d.reason})")
    text = "; ".join(parts) or "Nothing to detect for this file"
    # Only when this file's result could still change once the source is available again: everything already
    # decided beyond chapters alone means asking it again would tell the user nothing new.
    if budget_exhausted and not _all_decided(decisions, types):
        note = "; ".join(f"{label} not checked (daily limit reached)" for label in budget_exhausted)
        return f"{text}; {note}"
    return text


def _not_on_disk(path: str, ctx: PipelineContext) -> ItemOutcome:
    """The outcome of a file not on disk, by previews' rule (``source_replaced_reason``): one a newer file replaced in
    its folder (on any disk of its library) is gone from disk for good, and its job queues no retry (the newer file is
    run on its own); any other is not found, and a webhook's job tries it again (it may still be copying in)."""
    replaced = source_replaced_reason(path, ctx.registry)
    if replaced is None:
        return ItemOutcome(FileOutcome.FILE_NOT_FOUND.value, "File not found on disk")
    # The app log's account; the job's log gets the file's one line (``_log_closing``).
    logger.bind(**{JOB_LOG_SKIP: True}).info(
        "Source file {} is no longer on disk and a newer file took its place ({}); skipping without a retry. "
        "The newer file gets its own Intro & Credits run from its own webhook or the next scan.",
        path,
        replaced.removeprefix("Skipped: "),
    )
    return ItemOutcome(FileOutcome.SOURCE_GONE.value, replaced)


def _built_line(build: Callable[[], str | None]) -> str | None:
    """``build()``, or None (logged at debug) when building it raised."""
    try:
        return build()
    except Exception as exc:
        log_swallowed("DEBUG", "Couldn't write a job log line: {!r}", exc, exc=exc)
        return None


def _node_label(gpu: str | None, gpu_device_path: str | None) -> str:
    """``<node>/<GPUn|CPU>`` when this thread's reads run on a node, else ""."""
    from ..nodes.executor import placement_label

    try:
        return placement_label(None if gpu is None else (gpu, gpu_device_path or ""))
    except Exception as exc:  # a log line's wording must never stop the read
        log_swallowed("DEBUG", "Couldn't name the node for a job log line: {!r}", exc, exc=exc)
        return ""


def _emit(notes: RunNotes | None, line: str, level: str = "INFO") -> None:
    """Write one of the file's lines, or hold it while the checking thread has only re-read what's stored.

    A file that ends with nothing new to send writes none of its held lines (``_log_file``), like an unchanged
    preview; a file a detector reads, or that a worker picks up, is real work and logs live, so what a long read
    is doing is never hidden until it finishes.

    Args:
        notes: The run's notes; None writes at once.
        line: The line.
        level: Its level.
    """
    if notes is None or notes.live or notes.worker:
        write_line(line, level)
    else:
        notes.held.append((line, level))


def _flush_held(notes: RunNotes, *, go_live: bool = True) -> None:
    """Write the lines held so far, in order, and (by default) log the rest of the file's lines as they happen."""
    held, notes.held = notes.held, []
    if go_live:
        notes.live = True
    for line, level in held:
        write_line(line, level)


def _log_live(build: Callable[..., str], level: str = "INFO", *, notes: RunNotes | None = None) -> None:
    """Log one line as the file's work happens: live, or held until the file reads something (``_emit``). Never raises:
    a bug building it (an unexpected shape in a step's own data) mustn't fail the file or hold up another owner's write
    -- the same guard ``_log_file`` gives the file's last lines, for every line logged before them.

    Args:
        build: Builds the line's text; logged only when it doesn't raise.
        level: The line's level.
        notes: The run's notes, when the line may be held (``_emit``).
    """
    line = _built_line(build)
    if line is not None:
        _emit(notes, line, level)


def _log_source(notes: RunNotes, key: tuple[Source, str], build: Callable[..., str]) -> None:
    """A source's (or a server's own markers') line, guarded like ``_log_live`` -- but logged at most once per run
    for the same ``key`` (a source, or a server's id for its own markers): a worker picking up where the checking
    thread left off, with nothing new to say about it, doesn't repeat the line. A fresh answer to that key clears
    it first (``RunNotes.answered``), so a genuine change is never held back by it, even for a source (an online
    lookup, say) whose own line is logged through here every time, answered or not.

    Args:
        notes: The run's notes (``logged_sources`` remembers each key, across stages).
        key: The source, and a server's id for its own markers' line (else "").
        build: Builds the line's text; logged only when it doesn't raise and this key hasn't logged yet this run.
    """
    if key in notes.logged_sources:
        return
    line = _built_line(build)
    if line is None:
        return
    notes.logged_sources.add(key)
    _emit(notes, line)


def _queue_shares(
    ctx: PipelineContext,
    rec: FileRecord,
    markers: dict[MarkerType, tuple[Marker, ...]],
    servers: _ItemServers,
    title: str,
) -> None:
    """Queue the file's confident markers for TheIntroDB when sharing is on; a failure never changes the file's
    outcome."""
    shared = share.sharing_key(ctx.settings)
    if shared is None:
        return

    def ref() -> share.ShareRef | None:
        servers.server_ids()
        return share.share_ref(rec.canonical_path, servers.answered_identity())

    answered = servers.answered_identity()
    try:
        share.queue_file(
            ctx.store,
            rec,
            markers,
            mode=shared[1],
            ref=ref,
            log_title=title,
            now=ctx.now(),
            ref_is_free=answered is not None and share.identity_is_definite(answered),
        )
    except Exception as exc:
        log_swallowed(
            "WARNING", "Couldn't queue {} for sharing with TheIntroDB: {!r}", rec.canonical_path, exc, exc=exc
        )


class _Turns(Enum):
    """How the sources' turns ended."""

    TAKEN = "taken"
    CANCELLED = "cancelled"
    NEEDS_WORKER = "needs_worker"


class _FileRun:
    """One run of a file through one stage: identify and probe it, give each enabled source its turn, then decide,
    publish and report (``run``). A checking stage that needs a worker stops part way and returns None."""

    # Set by ``_identify``.
    servers: _ItemServers
    path_ids: MediaIds
    ids: MediaIds
    lookups_allowed: bool
    types: frozenset[MarkerType]
    title: str
    rec: FileRecord
    # Set by ``_take_turns``, and kept current as sources answer.
    intro_limit: int | None
    decisions: dict[MarkerType, TypeDecision]

    def __init__(
        self,
        item: ProcessableItem,
        ctx: PipelineContext,
        *,
        local: bool,
        gpu: str | None,
        gpu_device_path: str | None,
        phase: Callable[[str], None],
        cancel_check: Callable[[], bool] | None,
        pause_check: Callable[[], bool] | None,
        skipped: dict[Source, LookupResult],
        notes: RunNotes,
        ffmpeg_threads: int | None = None,
        fallback_callback: Callable[[str], None] | None = None,
        gpu_worker: bool = False,
        progress_callback: Callable[..., None] | None = None,
    ) -> None:
        """``skipped`` (updated in place) holds the sources the file was checked without for the whole job's reason,
        carried over from its earlier stages (``_run`` counts them once the file has its outcome), and ``notes``
        (updated in place) what the file's stages did with each source, for its job log lines."""
        self.item = item
        self.path = item.canonical_path
        self.ctx = ctx
        self.local = local
        self.gpu = gpu
        self.gpu_device_path = gpu_device_path
        self.phase = phase
        self.cancel_check = cancel_check
        self.pause_check = pause_check
        self.skipped = skipped
        self.notes = notes
        self.ffmpeg_threads = ffmpeg_threads
        self.fallback_callback = fallback_callback
        self.gpu_worker = gpu_worker
        self.progress_callback = progress_callback
        self.owning: list[_Owning] = []
        self.owners: list[_Owning] = []
        # The file's row as it was before this run, and whether the file is still the one it describes.
        self.existing: FileRecord | None = None
        self.unchanged = False
        self.lookup_ids: MediaIds | None = None
        # Types every server the markers go to keeps its own of and shows now: an answer of ours would never be shown,
        # so no local detector reads the file for them. Asked once a detector would run or a type ends undecided, at
        # most once per run.
        self.kept_everywhere: frozenset[MarkerType] | None = None
        # A source skipped as "not needed (already decided)", with the types it was skipped for: a later step can take
        # away the evidence they were decided with (an older reader's Plex answer dropped, markers Plex now says were
        # made for an earlier file), so each is asked once more at the end of this run while one of them is no longer
        # decided.
        self.skipped_decided: dict[Source, frozenset[MarkerType]] = {}
        # The types of a read that only waits on a file already decided (``reads_every_answer``): after the remaining
        # sources, the file is published now if they are all still decided, and goes on to a worker for the read.
        self.deferred_types: frozenset[MarkerType] = frozenset()
        # The servers' markers are read ahead of the credit text when they come after it in the order (the reader
        # checks their credits sections, ``credits.detector.server_credits_sections_ms``); their own turn reports this
        # read.
        self.servers_read = False

    def run(self) -> ItemOutcome | None:
        """Run the stage.

        Returns:
            The file's outcome, or None when a worker has to go on with it.

        Raises:
            _FileChangedError: The file changed on disk while it was analysed.
        """
        ctx = self.ctx
        self.owning = _owning_servers(self.item, ctx)
        owners = _publishing_owners(self.item, ctx, self.owning)
        if isinstance(owners, ItemOutcome):
            return owners
        self.owners = owners
        stopped = self._identify()
        if stopped is not None:
            return stopped
        if not self.rec.duration_ms:
            return ItemOutcome(FileOutcome.FAILED.value, NO_DURATION_MESSAGE)
        turns = self._take_turns()
        if turns is _Turns.NEEDS_WORKER:
            return None
        if (
            turns is _Turns.CANCELLED or self._cancelled()
        ):  # a detector stopped part way decides nothing: the file is left for the next run
            return self._cancelled_outcome()
        if self.deferred_types:
            self._note_title()  # the worker's pickup line names the file
            # A later source (a server's own markers) can take away the evidence the types were decided with: then
            # nothing is published before the read, as it was before.
            later = _decide(ctx, self.rec, self.types, self.intro_limit)
            if all(later[t].status is DecisionStatus.DECIDED for t in self.deferred_types):
                return _publish_before_reading(self._settle, ctx, self.notes, self.title, self.types)
            return None
        settled = self._settle()
        if isinstance(settled, ItemOutcome):
            return settled
        return self._finish(*settled)

    def _cancelled(self) -> bool:
        return bool(self.cancel_check and self.cancel_check())

    def _cancelled_outcome(self) -> ItemOutcome:
        return ItemOutcome(FileOutcome.FAILED.value, _CANCELLED)

    def _note_title(self) -> str:
        return _note_title(self.ctx, self.notes, self.item, self.ids, self.servers, self.owners)

    def _identify(self) -> ItemOutcome | None:
        """Find the file on disk, probe it when needed and store what it is (``rec``, ``ids``, ``types``).

        Returns:
            None to go on, else the outcome that ends the run here.
        """
        ctx, path, notes = self.ctx, self.path, self.notes
        if not is_utf8_name(path):  # before the first store lookup, which would raise a codec error
            return ItemOutcome(FileOutcome.FAILED.value, NAME_NOT_UTF8_MESSAGE)
        try:
            st = os.stat(path)
        except (FileNotFoundError, NotADirectoryError):
            # Held under the file's run lock; the row is read before its disk is checked.
            if mark_if_missing(ctx.store, ctx.store.get_file(path), list(ctx.registry.configs())):
                ctx.note_missing()
            return _not_on_disk(path, ctx)
        except OSError as exc:
            return ItemOutcome(FileOutcome.FAILED.value, f"Couldn't read the file: {type(exc).__name__}")
        if not stat.S_ISREG(st.st_mode):
            return ItemOutcome(FileOutcome.FILE_NOT_FOUND.value, "File not found on disk")

        refresh_probe = _refreshing(ctx, path, Source.CHAPTERS)
        existing = ctx.store.get_file(path) or adopt_moved(ctx.store, path, st.st_size, st.st_mtime_ns)
        if existing is not None and existing.missing_since is not None:
            ctx.store.clear_missing(existing.id)  # on disk again, even if this run stops before storing it
        unchanged = existing is not None and (existing.size, existing.mtime_ns) == (st.st_size, st.st_mtime_ns)
        self.existing, self.unchanged = existing, unchanged
        unchanged_rec = cast(FileRecord, existing)  # only read while ``unchanged``, which implies a stored row
        if path not in ctx._answers_before:
            ctx._answers_before[path] = (
                frozenset(_answer_key(r) for r in ctx.store.evidence_rows(unchanged_rec.id))
                if unchanged
                else frozenset()
            )
            ctx._replaced_at_start[path] = existing is not None and not unchanged
        probe = None
        stale_rules = (
            unchanged and ctx.store.evidence_version(unchanged_rec.id, Source.CHAPTERS) != CHAPTER_RULES_VERSION
        )
        # A stored length that looks wrong is measured once per file as it is (one ffprobe, no decode): one over 12 h
        # (an older build took a subtitle track's garbage length as the file's), or one measured again by the first
        # rule, which replaced a truncated film's real length with its video's end. Whatever the answer, it isn't
        # asked again.
        remeasure_stamp = ctx.store.duration_remeasure_stamp(unchanged_rec.id) if unchanged else None
        # Measured by the first rule (a v1 stamp), or probed while it ran and never stamped: its length may be a
        # video's end under a truncated film's real one, and the credit text answer made against it is wrong. Repaired
        # once, with the answer forgotten when the length comes back different.
        repairing = unchanged and (
            (remeasure_stamp is not None and remeasure_stamp < DURATION_REMEASURE_VERSION)
            or (remeasure_stamp is None and _probed_while_old_rule_ran(ctx.store, unchanged_rec.id))
        )
        needs_remeasure = unchanged and (
            repairing or (remeasure_stamp is None and (unchanged_rec.duration_ms or 0) > IMPLAUSIBLE_LENGTH_MS)
        )
        must_probe = refresh_probe or not unchanged or not unchanged_rec.duration_ms or stale_rules
        if must_probe or needs_remeasure:
            self.phase("Reading chapters…")
            try:
                probe = probe_media(path, ffprobe=ctx.ffprobe)
            except ProbeError as exc:
                if not os.path.exists(path):
                    return _not_on_disk(path, ctx)
                if must_probe:
                    return ItemOutcome(FileOutcome.FAILED.value, f"Couldn't read the file: {exc}")
                logger.debug("Couldn't measure {} again; its stored length stands: {}", os.path.basename(path), exc)
                # A stalled or timed-out ffprobe (a stuck mount) never looked at the length, so it isn't stamped.
                looked = not isinstance(exc, ProbeStalledError | ProbeTimeoutError)
                if needs_remeasure and not repairing and looked:
                    # A v1-stamped file keeps its wrong length and answers until a probe works: asked again next run.
                    ctx.store.mark_duration_remeasured(unchanged_rec.id)
        if self._cancelled():
            return self._cancelled_outcome()

        self.servers = servers = _ItemServers(self.item, self.owning, self.cancel_check)
        known_kind = ctx.store.get_server_kind(unchanged_rec.id) if unchanged else None
        self.path_ids = path_ids = ids_from_path(path)
        self.ids, self.lookups_allowed, confirmed_kind = _resolve_kind(path_ids, servers, known_kind)
        ids = self.ids
        self.types = types = _enabled_types(ctx.settings, ids)
        notes.types, notes.is_episode = types, ids.is_episode
        self.title = title = self._note_title()
        if not notes.worker and not notes.start_logged:
            # A worker's own pickup line already named this (``log_pickup``); the checking thread names itself here,
            # live, rather than waiting for the file to finish.
            notes.start_logged = True
            _log_live(lambda: file_start_line(title, types, is_episode=ids.is_episode), notes=notes)
        new_length = probe.duration_ms if probe is not None else None
        if probe is not None and probe.end_read_unanswered and unchanged and unchanged_rec.duration_ms:
            new_length = None  # a length nothing checked doesn't replace the stored one
        if needs_remeasure and new_length and new_length != unchanged_rec.duration_ms:
            # Before the new length is stored: a stop between the two leaves the stamp, so the next run forgets again.
            ctx.store.forget_length_answers(unchanged_rec.id)  # read against the old length: asked again
        self.rec = rec = ctx.store.upsert_file(
            FileIdentity(path, st.st_size, st.st_mtime_ns),
            duration_ms=new_length,
            season_key=os.path.dirname(path) if ids.is_episode else None,
            is_movie=ids.kind == "movie",
            original_title=self.item.original_title or servers.answered_original_title(),
        )
        if probe is not None and not probe.end_read_unanswered:
            ctx.store.mark_duration_remeasured(rec.id)  # last: once the length and its answers are settled
        if confirmed_kind is not None:
            ctx.store.set_server_kind(rec.id, confirmed_kind)
        if probe is not None:
            ctx.store.set_frame_rate(rec.id, probe.frame_rate, identity=(rec.size, rec.mtime_ns))
            # The episode-only chapter names read the kind from the PATH, not the resolved kind: the path is
            # part of the file's identity, so stored candidates can never disagree with it, while a resolved
            # kind can change under a cache that only re-reads on CHAPTER_RULES_VERSION. Measured cost of the
            # stricter input: none.
            ctx.store.replace_evidence(
                rec.id,
                Source.CHAPTERS,
                chapter_candidates(probe, is_episode=path_ids.is_episode),
                version=CHAPTER_RULES_VERSION,
            )
            notes.answered(Source.CHAPTERS)
        # Read this run or saved, the line comes from what is stored.
        self._log_source_line(Source.CHAPTERS, {}, frozenset())
        _mark_refreshed(ctx, path, Source.CHAPTERS)
        return None

    def _source_view(self, decided: dict[MarkerType, TypeDecision], for_types: frozenset[MarkerType]) -> Any:
        rows = self.ctx.store.evidence_rows(self.rec.id)
        return make_source_view(rows, self.notes, self.skipped, decided, for_types)

    def _log_source_line(
        self, source: Source, decided: dict[MarkerType, TypeDecision], for_types: frozenset[MarkerType]
    ) -> None:
        # A source that is off is never shown, nor an episode-only one for a film.
        hidden = source in EPISODE_ONLY_SOURCES and not self.notes.is_episode
        if self.ctx.settings.source_enabled(source.value) and not hidden:
            _log_source(
                self.notes,
                (source, ""),
                lambda: titled(self.title, source_line(source, self._source_view(decided, for_types))),
            )

    def _sources_in_order(self) -> Iterator[Source]:
        yield from (Source(source_id) for source_id in self.ctx.settings.ordered_enabled_sources())
        for skipped_source, skipped_for in list(self.skipped_decided.items()):
            if not _all_decided(self.decisions, skipped_for):
                self.notes.not_asked.pop(skipped_source, None)
                # It's being asked for real this time (a later step took away the evidence it was "already decided"
                # with): its "not needed" line from earlier in this same run mustn't hold back the answer it gets.
                self.notes.logged_sources.discard((skipped_source, ""))
                yield skipped_source

    def _take_turns(self) -> _Turns:
        """Give each source its turn, deciding again after each.

        Returns:
            How they ended: all taken, or cut short by a cancel or by a read that needs a worker.
        """
        ctx, path = self.ctx, self.path
        # Season step for chapters: an intro chapter far longer than the season's others needs a second source.
        # Siblings are compared before any detector can hand this file to a worker.
        self.intro_limit = None
        if MarkerType.INTRO in self.types and ctx.settings.source_enabled(Source.CHAPTERS.value):
            self.phase("Comparing the season's intro chapters…")
            self.intro_limit = season_intro_chapter_limit(ctx, path)
        # A normal run stops asking once stored answers decide everything beyond chapters alone (answers from an older
        # parser, reader or detector version are still asked again; ``_detector_pending`` says when a detector runs); a
        # forced run asks every source and runs every detector once, so no stale answer is left behind. A server never
        # asked for this file is still read once everything is decided: its own markers can shorten decided credits.
        # Once we publish to a server its markers are never read again, but for Jellyfin's when the file is redone.
        self.decisions = _decide(ctx, self.rec, self.types, self.intro_limit)

        for source in self._sources_in_order():
            refresh = _refreshing(ctx, path, source)
            ran, read_deferred = False, False
            if self._not_needed(source):
                self.notes.not_asked[source] = ALREADY_DECIDED
                self.skipped_decided[source] = self.types
                if source is not Source.CHAPTERS:  # logged by ``_identify``
                    self._log_source_line(source, self.decisions, self.types)
                continue
            if self._cancelled():
                return _Turns.CANCELLED
            if source in _ONLINE_LABELS:
                if self._kept_for_undecided_files(source):
                    continue
                self._ask_online(source, refresh)
            elif source is Source.SERVER_MARKERS:
                self._read_servers()
            else:
                if source is Source.CREDITS_TEXT and ctx.settings.source_enabled(Source.SERVER_MARKERS.value):
                    self._read_servers()
                pending = self._pending_detectors(source, refresh)
                if not self.local and any(_needs_worker(ctx, self.rec, spec) for spec in pending):
                    if ctx.force or not _only_readers_of_decided(pending, self.decisions, self.types):
                        self._note_title()  # the worker's pickup line names the file
                        return _Turns.NEEDS_WORKER  # sources already refreshed stay marked; the worker does the rest
                    # Nothing waits on the read: the decided answer is published after the remaining sources, and the
                    # worker's read corrects it only if it finds something else.
                    read_deferred = True
                    self.deferred_types |= frozenset(t for spec in pending for t in spec.types & self.types)
                    pending = []
                for spec in pending:
                    self._run_local_detector(source, spec)
                ran = bool(pending)
                if ran:
                    ctx.run_memo(path).clear()  # what the detectors' hooks read before they ran is out of date now
                    # Its Reading/result lines already said this: a later stage's "already decided" render of the
                    # same source (``_log_source`` below) doesn't repeat it.
                    self.notes.logged_sources.add((source, ""))
            _mark_refreshed(ctx, path, source)
            if not ctx.force:
                self.decisions = _decide(ctx, self.rec, self.types, self.intro_limit)
            self._log_turn(source, ran=ran, read_deferred=read_deferred)
        return _Turns.TAKEN

    def _not_needed(self, source: Source) -> bool:
        """Whether a source's turn passes unasked because stored answers already decide everything."""
        return (
            not self.ctx.force
            and source is not Source.SERVER_MARKERS
            and _all_decided(self.decisions, self.types)
            and not _stale_evidence(self.ctx, self.rec, source)
            and not _decided_with_a_due_answer(self.ctx, self.rec, source, self.decisions, self.types)
        )

    def _kept_for_undecided_files(self, source: Source) -> bool:
        """Whether the only daily-budgeted source is kept for files it could still decide (said in the job log)."""
        if not (
            source is Source.THEINTRODB
            and not self.ctx.force
            and self.ctx.priority() >= PRIORITY_LOW
            and _only_confirming_chapters(self.decisions, self.types)
        ):
            return False
        self.notes.not_asked[source] = "not asked (daily lookups kept for files it could still decide)"
        self._log_source_line(source, self.decisions, self.types)
        return True

    def _ask_online(self, source: Source, refresh: bool) -> None:
        ctx, notes = self.ctx, self.notes
        client = ctx.clients.get(source.value)
        if not self.lookups_allowed:
            notes.not_asked[source] = "not asked (no server confirmed whether it's a movie or an episode)"
        elif client is None:
            notes.not_asked[source] = "not asked (not set up)"
        elif self.local and source in notes.unanswered:
            # An earlier stage or attempt of this file's run asked it and got no answer to store (unavailable,
            # blocked, paused for the show): asked again, it would hold this worker for the same answer. Its note
            # stays, and the next job that runs the file asks.
            pass
        elif _needs_lookup(ctx, self.rec, source, refresh):
            self.lookup_ids = lookup_ids = self.lookup_ids or _lookup_ids(self.ids, self.servers)
            paused_until = _series_lookups_paused_until(ctx, source, lookup_ids, self.path)
            if paused_until is not None:
                # Shown in place of any older saved answer: this run didn't ask.
                notes.unanswered[source] = f"skipped (no data for this show; asked again after {paused_until:%Y-%m-%d})"
                return
            self.phase(f"Looking up {_ONLINE_LABELS[source]}…")
            if source is Source.THEINTRODB and lookup_ids.is_episode:
                self.servers.server_ids()  # one cached request; the order rule needs the server's answer
            result = _lookup(
                client,
                source,
                lookup_ids,
                self.rec,
                ctx,
                self.cancel_check,
                max_wait_s=WORKER_LOOKUP_WAIT_S if self.local else None,
                identity=self.servers.answered_identity(),
            )
            _note_series_answer(ctx, source, lookup_ids, self.path, result)
            refusal = _job_wide_refusal(result)
            if refusal is not None:
                self.skipped[source] = refusal
            elif result is not None and result.status in _STORED_LOOKUPS:
                self.skipped.pop(source, None)  # an earlier stage's refusal no longer holds (the budget reset)
                notes.answered(source)
            else:
                notes.unanswered[source] = _unstored_lookup(source, result)

    def _read_servers(self) -> None:
        """Read the owning servers' own markers, once per run."""
        if self.servers_read:
            return
        self.servers_read = True
        self.phase("Reading markers already on servers…")
        first_read_only = not self.ctx.force and _all_decided(self.decisions, self.types)
        servers_refresh = _refreshing(self.ctx, self.path, Source.SERVER_MARKERS)
        asked, dropped = _read_server_markers(
            self.ctx, self.rec, self.servers, servers_refresh, first_read_only=first_read_only, notes=self.notes
        )
        for server_id in asked:
            self.notes.answered(Source.SERVER_MARKERS, server_id)
        for server_id in dropped:
            self.notes.dropped_evidence(Source.SERVER_MARKERS, server_id)

    def _pending_detectors(self, source: Source, refresh: bool) -> list:
        """The source's detectors that have to read the file, noting why when none does."""
        ctx, rec, notes, types = self.ctx, self.rec, self.notes, self.types
        here = [spec for spec in ctx.local_detectors if spec.source is source]
        pending = [spec for spec in here if _detector_pending(ctx, rec, spec, self.decisions, types, refresh=refresh)]
        # Shown only when the file has no saved answer from this source.
        if not here:
            notes.not_asked[source] = "not available here"
        elif not any(spec.types & types for spec in here):
            notes.not_asked[source] = "doesn't apply to this file"
        elif not pending:
            notes.not_asked[source] = ALREADY_DECIDED
            if not ctx.force:
                answerable = frozenset(t for spec in here for t in spec.types & types)
                self.skipped_decided[source] = frozenset(
                    t for t in answerable if _decided_beyond_chapters(self.decisions[t])
                )
        if pending and self.kept_everywhere is None:
            self.kept_everywhere = _kept_by_every_destination(ctx, rec, self.servers, self.owners, types)
        kept_everywhere = self.kept_everywhere
        if pending and kept_everywhere:
            reading = [
                spec
                for spec in pending
                if _detector_pending(ctx, rec, spec, self.decisions, types - kept_everywhere, refresh=refresh)
            ]
            if len(reading) < len(pending):
                kept_names = " and ".join(t.value for t in MarkerType if t in kept_everywhere)
                logger.debug(
                    "Not reading {} at {}: every server keeps its own {}",
                    os.path.basename(self.path),
                    source.value,
                    kept_names,
                )
                notes.not_asked[source] = f"not read (every server keeps its own {kept_names})"
            pending = reading
        return pending

    def _run_local_detector(self, source: Source, spec: LocalDetectorSpec) -> None:
        ctx, rec, notes, title = self.ctx, self.rec, self.notes, self.title
        fell_back: list[str] = []
        phases: list[str] = []
        on_gpu = self.gpu is not None
        device = worker_device(notes.worker) if on_gpu else ""
        node = _node_label(self.gpu, self.gpu_device_path)
        # A detector is about to read the file, which can take a while: log from here on, live.
        _flush_held(notes)
        _log_live(
            lambda: titled(title, reading_line(source, on_gpu=on_gpu, device=device, node=node)),
            notes=notes,
        )
        read_started = ctx.monotonic()
        try:
            unanswered = _run_detector(
                ctx,
                rec,
                spec,
                gpu=self.gpu,
                gpu_device_path=self.gpu_device_path,
                phase=cast(Callable[[str], None], _noting(phases, self.phase)),
                cancel_check=self.cancel_check,
                pause_check=self.pause_check,
                ffmpeg_threads=self.ffmpeg_threads,
                fallback_callback=_noting(fell_back, self.fallback_callback),
                gpu_worker=self.gpu_worker,
                progress_callback=self.progress_callback,
            )
        except Exception as exc:
            # The worker reruns the file on the CPU and names the reason; what ffmpeg itself said on the GPU
            # is lost with this run unless it is logged here.
            said = gpu_failure_lines(exc)
            if said:
                _log_live(
                    lambda e=exc: titled(title, gpu_failure_line(source, str(e), said)),
                    "WARNING",
                    notes=notes,
                )
            raise
        if unanswered is not None and unanswered.timed_out and spec.check_gave_up is not None:
            if _only_checks(spec, self.decisions, self.types):
                ctx.store.set_detector_failure(rec.id, spec.source, spec.check_gave_up(rec, ctx))
        if unanswered is None:
            notes.read_failed.pop(spec.source, None)
            for stored in spec.stored_sources:
                notes.answered(stored)
        else:
            reason = str(unanswered) or type(unanswered).__name__
            notes.unanswered[spec.source] = _detector_unanswered(reason)
            if unanswered.this_file:
                notes.read_failed[spec.source] = reason
        seconds = ctx.monotonic() - read_started

        def _result_line() -> str:
            evidence_now = ctx.store.evidence_rows(rec.id)
            own_rows = [r for r in evidence_now if r.source is source and r.origin == ""]
            return titled(
                title,
                read_result_line(
                    source,
                    notes.unanswered.get(source),
                    own_rows,
                    chapter_names(evidence_now),
                    seconds=seconds,
                    fallback=fell_back[0] if fell_back else "",
                    gpu_read_nothing=CPU_RECHECK_PHASE in phases,
                ),
            )

        _log_live(_result_line, notes=notes)

    def _log_turn(self, source: Source, *, ran: bool, read_deferred: bool) -> None:
        """The job log's line for a source that just had its turn (``ran``: a detector's own lines already said it)."""
        notes, title = self.notes, self.title
        if source is Source.SERVER_MARKERS:
            for owner in self.owning:
                cfg = owner.config
                _log_source(
                    notes,
                    (Source.SERVER_MARKERS, cfg.id),
                    lambda i=cfg.id, n=cfg.name: titled(
                        title,
                        server_source_line(i, n, self._source_view(self.decisions, self.types), _UNUSED_SERVER_MARKERS),
                    ),
                )
        elif source is not Source.CHAPTERS and not ran and not read_deferred:
            self._log_source_line(source, self.decisions, self.types)
        elif source is Source.SEASON_AUDIO and ran and notes.is_episode:
            extra = _built_line(lambda: last_seasons_audio_line(self._source_view(self.decisions, self.types)) or None)
            if extra:
                _emit(notes, titled(title, extra))

    def _settle(self) -> tuple[dict[MarkerType, TypeDecision], list[dict], str] | ItemOutcome:
        """Decide the file from what is stored now, store the decisions and publish them to every owner.

        Returns:
            The decisions, each owner's row and the failure of a read of the file itself ("" when none); the
            cancelled outcome when the job was cancelled before a write.
        """
        ctx, path, rec, notes, title = self.ctx, self.path, self.rec, self.notes, self.title
        servers, owners, types = self.servers, self.owners, self.types
        decisions = _decide(ctx, rec, types, self.intro_limit)
        # A type that ends undecided while every server keeps its own and shows one is nothing for the user to review:
        # the servers' own markers stay whatever it would decide. That holds whether the file was skipped for it or an
        # answer stored earlier left it undecided. A decided type stays decided (the publisher's own kept note names
        # it). Plex's marker made for an earlier file counts as the server's own here, though not before detection: the
        # file was read for its type, and with nothing of ours decided for it, Plex's marker is still the closest there
        # is.
        undecided = frozenset(t for t in types if decisions[t].status is not DecisionStatus.DECIDED)
        kept_own = (
            undecided & _kept_by_every_destination(ctx, rec, servers, owners, undecided, stale_counts=True)
            if undecided
            else frozenset()
        )
        if kept_own:
            reason = kept_own_reason(owner.config.type.value.capitalize() for owner in owners)
            decisions = {
                **decisions,
                **{t: TypeDecision(t, DecisionStatus.DISABLED, (), None, reason) for t in kept_own},
            }
        decisions = _keep_published_before_rule_change(ctx, rec, decisions)
        decisions = _carry_over(ctx, rec, servers, owners, decisions)
        _log_live(lambda: titled(title, decided_line(decisions, types, ctx.store.evidence_rows(rec.id))), notes=notes)
        fingerprint = ctx.settings.detection_fingerprint()
        stored = ctx.store.get_decisions(rec.id)
        changed = _decisions_changed(ctx.store, rec.id, stored, decisions, fingerprint)
        if changed:
            ctx.store.save_decisions(rec.id, decisions, settings_fingerprint=fingerprint)
        answers = _answer_outcomes(ctx, rec, types, decisions, self.intro_limit)
        ctx.store.save_answers(rec.id, answers, stored={} if changed else stored)
        if ctx.store.version_rerun(rec.id, DECIDE_RULES) != DECIDE_RULES_VERSION:
            # Decided under today's rules: only a start after they change lists it to be decided again
            # (``markers.versions``).
            ctx.store.record_version_reruns([(rec.canonical_path, DECIDE_RULES, DECIDE_RULES_VERSION)])
        if ctx.store.get_intro_chapter_limit(rec.id) != (True, self.intro_limit):
            ctx.store.set_intro_chapter_limit(rec.id, self.intro_limit)
        markers = ctx.store.get_markers(rec.id)
        _queue_shares(ctx, rec, markers, servers, title)
        read_failure = _read_failure(notes)
        if identity_changed(rec):
            raise _FileChangedError(path)
        replaced = ctx._replaced_at_start.get(path, self.existing is not None and not self.unchanged)
        rows = []
        # A worker holds a GPU or CPU worker previews need: when this job retries a write Plex's busy database refused,
        # it waits for that database only briefly (the checking stage, holding no worker, waits as long as a job may).
        brief_db_wait = self.local and ctx.may_promise_busy_retry(path)
        for owner in owners:
            # Per-server publish state already tolerates a partial fan-out; a busy Plex DB can hold a write for 120 s
            # (``plex_db.locks.WORKER_BUSY_TIMEOUT_S`` with brief_db_wait).
            if self._cancelled():
                return self._cancelled_outcome()
            with cancellable_waits(self.cancel_check):  # a cancelled job stops waiting for a busy database
                row = _publish_to(
                    owner,
                    rec,
                    markers,
                    servers,
                    ctx,
                    self.phase,
                    kept_own=kept_own,
                    brief_db_wait=brief_db_wait,
                    notes=notes,
                    cancellable=self.cancel_check is not None,
                )
            if replaced and row["status"] in (ServerStatus.WRITTEN.value, ServerStatus.UP_TO_DATE.value):
                row[VERIFY_LATER] = True
            if read_failure and row["status"] == ServerStatus.NONE.value:
                # Nothing to send because a read of the file itself failed: that is the row's result, not "no markers".
                row["status"], row["message"] = ServerStatus.FAILED.value, read_failure
            rows.append(row)
            # A bug describing what a server got mustn't stop the next owner's write: each row is already stored above.
            _log_live(
                lambda r=row: titled(title, server_result_line(_server_result(ctx, rec, r, decisions, notes))),
                notes=notes,
            )
        return decisions, rows, read_failure

    def _finish(self, decisions: dict[MarkerType, TypeDecision], rows: list[dict], read_failure: str) -> ItemOutcome:
        """The file's outcome from what was published, with its last job log lines."""
        ctx, notes, title, types = self.ctx, self.notes, self.title, self.types
        if (
            notes.published_first
            and (Source.CREDITS_TEXT, "") in notes.asked
            and Source.CREDITS_TEXT not in notes.unanswered
        ):
            # The read's own result line is above; this one says what it did to what was sent before it.
            updated = any(
                r["status"] == ServerStatus.WRITTEN.value and r["server_id"] in notes.sent_early for r in rows
            )
            sections = len(decisions[MarkerType.CREDITS].markers) if MarkerType.CREDITS in decisions else 0
            _log_live(lambda: titled(title, read_corrected_line(updated=updated, sections=sections)), notes=notes)
        rows = _keep_early_sends(notes, rows, decisions)
        outcome = file_outcome({r["status"] for r in rows})
        if outcome is not FileOutcome.FAILED:
            ctx.decided_by.add(decided_groups(decisions))
        try:
            _log_file(ctx, rows, notes, outcome=outcome, title=title)
        except Exception as exc:
            # The file is done: a problem describing it mustn't fail it.
            log_swallowed("WARNING", "Couldn't write the job log lines for {}: {!r}", self.path, exc, exc=exc)
        labels = tuple(
            sorted(_ONLINE_LABELS[source] for source, answer in self.skipped.items() if answer.reason is Refusal.BUDGET)
        )
        summary = _summary(decisions, types, labels)
        if read_failure:
            # A failed file leads with why; a file whose other type was written keeps its result and adds the failure.
            summary = f"{read_failure}; {summary}" if outcome is FileOutcome.FAILED else f"{summary}; {read_failure}"
        return ItemOutcome(outcome.value, summary, rows)


# Plain words for a server's stored markers answer that says they weren't used.
_UNUSED_SERVER_MARKERS = {
    UNUSABLE_SERVER_MARKERS_DETAIL: "couldn't be used (unreadable, another cut, or its library hides a type in Plex)",
    PLUGINS_UNKNOWN_DETAIL: "not used (couldn't read its plugins)",
    OURS_SHOWN_DETAIL: "not used (read by an older version; it shows this app's markers now)",
    OURS_ON_ITEM_DETAIL: "not used (read by an older version; its item may show this app's markers now)",
}


# A limiter refusal's ``detail`` carries the limiter's own term; the job log says it in words.
_LIMITER_REFUSAL_WORDS = {
    Refusal.BLOCKED: "no request allowed yet",
    Refusal.CANCELLED: "the job was cancelled",
}


def _unstored_lookup(source: Source, result: LookupResult | None) -> str:
    """What the job log says about an online lookup whose answer wasn't stored (the next run asks again)."""
    if result is None:
        return "lookup failed"
    words = _LIMITER_REFUSAL_WORDS.get(result.reason) if result.reason else None
    detail = words or result.detail.removeprefix(f"{_ONLINE_LABELS[source]} ")
    if result.status == "not_applicable":
        return f"not asked ({detail})" if detail else "not asked"
    return f"unavailable ({detail})" if detail else "unavailable"


def _prior_markers(notes: RunNotes | None, evidence: list, server_id: str) -> tuple[tuple[Marker, ...] | None, bool]:
    """What a server held before this run's write, and whether that's ours to call a removal if a type is missing.

    Returns:
        ``(markers, is_ours)``: our own last-published record (``notes.sent_before``) when we've published there
        before -- ``is_ours`` True, so a type missing from it now really was removed; else the server's own markers
        as its evidence (read this run or saved) says -- ``is_ours`` False, since a type only there was never ours
        to send in the first place, so never ours to call removed either; else ``(None, False)`` when neither is
        known.
    """
    sent_before = notes.sent_before.get(server_id) if notes is not None else None
    if sent_before is not None:
        return sent_before, True
    own = [r for r in evidence if r.source in SERVER_SOURCES and r.origin == server_id]
    if not own:
        return None, False
    markers = tuple(
        Marker(r.type, r.start_ms, r.end_ms, ()) for r in own if r.type is not None and r.start_ms is not None
    )
    return markers, False


def _server_result(
    ctx: PipelineContext,
    rec: FileRecord,
    row: dict,
    decisions: dict[MarkerType, TypeDecision],
    notes: RunNotes | None = None,
) -> ServerResult:
    """A server's row with our markers it has now, the types it keeps as its own, and what it held before this run's
    write (``notes``: None when nothing logs this run)."""
    ours: tuple[Marker, ...] = ()
    shown = (ServerStatus.WRITTEN.value, ServerStatus.UP_TO_DATE.value, ServerStatus.WAITING.value)
    state = ctx.store.get_publish_state(rec.id, row["server_id"]) if row["status"] in shown else None
    if state is not None:
        ours = tuple(state.markers)
    # From _publish_to's own result, read under the same lock its write already took (see _ITEM_LOCKS there) --
    # never taken again here just to log, which would otherwise queue behind another version's write to the same
    # item with no bound.
    item_kept: frozenset[MarkerType] = row.get("kept_types") or frozenset()
    kept = kept_types(decisions, item_kept)
    withheld = frozenset(t for t in kept if decisions[t].status is DecisionStatus.DECIDED)
    had, had_is_ours = (
        _prior_markers(notes, ctx.store.evidence_rows(rec.id), row["server_id"])
        if row["status"] == (ServerStatus.WRITTEN.value)
        else (None, False)
    )
    return ServerResult(row, ours, kept, withheld, had, had_is_ours)


def _listed_title(item: ProcessableItem) -> str:
    """The title a server's library listing gave the item; "" for a file a sender or the store named (its title is its
    file name) or a listing that had no title (its path, or "<unknown>"). A file several servers list has no single
    server, but its listing still named a library."""
    title = (item.title or "").strip()
    if not (item.server_id or item.library_id) or not title or title.startswith("<") or "/" in title or "\\" in title:
        return ""
    return "" if title == os.path.basename(item.canonical_path) else title


def _claim_title(ctx: PipelineContext, title: str, path: str) -> str:
    """``title``, with a short tell-apart appended once another file of this job already has it (two copies of the
    same film, say): the file's own resolution or cut tag when its name gives one -- data already at hand, never a
    lookup -- else the plain title, same as the file it collides with.
    """
    with ctx._titles_guard:
        seen = ctx._titles_seen.get(title, 0)
        ctx._titles_seen[title] = seen + 1
    if seen == 0:
        return title
    tag = version_tag(path)
    return f"{title} ({tag})" if tag else title


def _note_title(
    ctx: PipelineContext,
    notes: RunNotes,
    item: ProcessableItem,
    ids: MediaIds,
    servers: _ItemServers,
    owners: list[_Owning],
) -> str:
    """The file's title for its job log lines, found once per job (``job_log.file_title``). Never raises.

    An episode is named from its path, with no lookup; anything else by its server's title: from the answer this
    run already has, then the title this process kept (``titles.TITLE_CACHE``), then the title its library listing
    gave (the year from its file name); only when the file's server was never asked this process, one ask of a
    publishing owner whose item id this run already knows (``title_asks``: never a search for one). Without a
    title, its file name. A second file of this job that resolves to the same title -- two copies of one film, or
    two versions of one episode (``SxxEyy`` alone doesn't tell them apart) -- gets a short tell-apart
    (``_claim_title``). Called once the run's decisions are made (its log lines, or its hand-off to a worker),
    outside any publisher's or Plex database's lock.
    """
    if notes.title:
        return notes.title
    path = item.canonical_path
    if ids.is_episode or ids_from_path(path).is_episode:
        notes.title = _claim_title(ctx, display_name(path), path)
        return notes.title
    try:
        answer = servers.answered_title()
        if answer is not None:
            TITLE_CACHE.put(path, answer)  # the run's own ask counts as the file's one lookup
        found = answer if answer is not None and answer[0] else TITLE_CACHE.get(path)
        if found is not None and found[0]:
            title = file_title(path, *found)
        elif listed := _listed_title(item):
            title = file_title(path, listed, path_year(path))
        elif found is None:
            title = file_title(path, *look_up_title(path, servers.title_asks(owners)))
        else:
            title = display_name(path)
    except Exception as exc:
        log_swallowed("DEBUG", "Couldn't name {} for the job log: {!r}", path, exc, exc=exc)
        title = display_name(path)
    notes.title = _claim_title(ctx, title, path)
    return notes.title


def _noting(noted: list[str], callback: Callable[[str], None] | None) -> Callable[[str], None] | None:
    """A detector's ``fallback_callback`` or ``phase_callback`` that also keeps what it was told (why a step fell back
    to the CPU, the steps it went through), for the detector's job log line."""
    if callback is None:
        return None

    def told(text: str) -> None:
        noted.append(text)
        callback(text)

    return told


# How a file's result names a local read that failed (``RunNotes.read_failed``).
_READ_FAILURE_LABELS = {
    Source.CREDITS_TEXT: "Couldn't read the credits",
    Source.SEASON_AUDIO: "Couldn't read the intro's audio",
}


def _read_failure(notes: RunNotes) -> str:
    """Why this run's reads of the file itself failed, one sentence per detector in source order; "" when none did.

    Only a read of the file itself the detector gave up on after its own fallbacks counts
    (``DetectorUnavailableError`` with ``this_file``): a GPU error is the worker's CPU rerun, not a failed read, and a
    detector stopped by something else (no chromaprint ffmpeg, a sibling's folder unreadable) leaves the file at
    nothing found. The next run reads the file again as it would anyway (``_detector_due``), so no retry is queued.
    """
    parts = []
    for source in Source:
        why = notes.read_failed.get(source)
        if why:
            label = _READ_FAILURE_LABELS.get(source, f"Couldn't read the file for {source.value}")
            parts.append(f"{label}: {why}")
    return "; ".join(parts)


def _keep_early_sends(notes: RunNotes, rows: list[dict], decisions: dict[MarkerType, TypeDecision]) -> list[dict]:
    """The rows of a file the checking stage already sent: what it sent stays sent. The read's own "up to date" doesn't
    undo it, and neither does a failed re-check of a server when the read changed nothing it sent."""
    if not notes.sent_early:
        return rows
    unchanged = _times_of(decisions) == notes.early_decided
    kept = [ServerStatus.UP_TO_DATE.value]
    if unchanged:
        kept += [ServerStatus.FAILED.value, ServerStatus.WAITING.value]
    early = {r["server_id"]: r for r in notes.early_rows}
    return [early[r["server_id"]] if r["server_id"] in notes.sent_early and r["status"] in kept else r for r in rows]


def _times_of(decisions: dict[MarkerType, TypeDecision]) -> dict[MarkerType, tuple[tuple[int, int | None], ...]]:
    """What a server would show of the decisions: each type's spans, not who decided them."""
    return {t: tuple((m.start_ms, m.end_ms) for m in d.markers) for t, d in decisions.items()}


def _early_outcome(notes: RunNotes | None) -> ItemOutcome | None:
    """The outcome of a file the checking stage already sent when its worker stage ends without reading it (the job was
    cancelled, or another job holds the file): published, with the rows of what it sent. None when nothing was sent."""
    if notes is None or not notes.sent_early:
        return None
    return ItemOutcome(FileOutcome.PUBLISHED.value, notes.early_summary, list(notes.early_rows))


def _publish_before_reading(
    settle: Callable[[], tuple[dict[MarkerType, TypeDecision], list[dict], str] | ItemOutcome],
    ctx: PipelineContext,
    notes: RunNotes,
    title: str,
    types: frozenset[MarkerType],
) -> ItemOutcome | None:
    """Decide and publish a file the other sources decided, then hand it to a worker for the read that may correct it.

    Args:
        settle: The attempt's decide-and-publish step.
        ctx: The job's context.
        notes: The run's notes; its lines so far are written now, so the publish shows live and in order.
        title: How the log names the file.
        types: The types the file is checked for.

    Returns:
        None (the worker's read follows), or the cancelled outcome.
    """
    _flush_held(notes)
    settled = settle()
    if isinstance(settled, ItemOutcome):
        return settled
    decisions, rows, _ = settled
    ctx._note_finished(rows)
    notes.early_rows = [r for r in rows if r["status"] == ServerStatus.WRITTEN.value]
    notes.sent_early = {r["server_id"] for r in notes.early_rows}
    notes.early_decided = _times_of(decisions)
    notes.early_summary = _summary(decisions, types, ())
    notes.published_first = True
    _log_live(lambda: titled(title, published_first_line()), notes=notes)
    return None


def _detector_unanswered(reason: str) -> str:
    """How a detector's line says it had no answer: a file found cut short says so plainly (it isn't read again until it
    changes); anything else had no answer this time."""
    return reason if reason.startswith(CUT_SHORT) else f"no answer this time ({reason})"


def _start_stage(notes: RunNotes, started: float, *, worker: str, cpu_rerun: bool) -> None:
    """Note which stage runs the file and when it started; a stage run again on the same worker (its CPU rerun, a retry
    after the file changed) keeps its first start."""
    if notes.started is None or notes.worker != worker:
        notes.started = started
    notes.worker = worker
    notes.cpu_rerun = cpu_rerun


def _stage_seconds(ctx: PipelineContext, notes: RunNotes) -> float | None:
    return None if notes.started is None else max(0.0, ctx.monotonic() - notes.started)


def _outcome_status(outcome: FileOutcome) -> str:
    if outcome in (FileOutcome.FAILED, FileOutcome.PARTLY_FAILED):
        return "failed"
    if outcome is FileOutcome.SKIPPED:
        return "skipped"
    return "success"


def _outcome_reason(rows: list[dict], status: str) -> str:
    """Why a worker's "completed" line ends "failed" or "skipped": the matching server row's own message, if one."""
    if status == "success":
        return ""
    matching = ServerStatus.FAILED.value if status == "failed" else ServerStatus.SKIPPED.value
    for row in rows:
        if row.get("status") == matching and row.get("message"):
            return str(row["message"])
    return ""


def _is_unchanged(notes: RunNotes, rows: list[dict], *, failed: bool) -> bool:
    """Whether a checking stage ended with nothing read and nothing to send, so the file logs what an unchanged
    preview does (debug only): a detector's read, a worker's stage and a failure are all work worth the log.
    """
    return not failed and not notes.worker and not notes.live and nothing_was_sent(rows)


def _log_file(
    ctx: PipelineContext,
    rows: list[dict],
    notes: RunNotes,
    *,
    outcome: FileOutcome,
    title: str,
) -> None:
    """Log the file's last line: the worker's "completed" line or the checking thread's "done" line. Every other line
    -- each source's, "Decided" and each server's -- was logged live as that work happened, or held until now and
    written here (dropped for an unchanged file).

    Every file gets its "completed"/"done" line, whatever it did; an unchanged one only at DEBUG, like an unchanged
    preview. A failed file is always logged, at WARNING.
    """
    ctx._note_finished(rows, counted=notes.sent_early)
    failed = outcome in (FileOutcome.FAILED, FileOutcome.PARTLY_FAILED)
    seconds = _stage_seconds(ctx, notes)
    if _is_unchanged(notes, rows, failed=failed):
        logger.debug("{}", titled(title, done_line(seconds, nothing_sent=True)))
        notes.held = []
        notes.logged = True
        return
    _flush_held(notes, go_live=False)
    level = "WARNING" if failed else "INFO"
    if notes.worker:
        status = _outcome_status(outcome)
        reason = _outcome_reason(rows, status)
        write_line(
            worker_completed_line(
                notes.worker, title, seconds, status=status, reason=reason, cpu_rerun=notes.cpu_rerun
            ),
            level,
        )
    else:
        write_line(titled(title, done_line(seconds, failed=failed, nothing_sent=nothing_was_sent(rows))), level)
    notes.logged = True


def _log_failure(ctx: PipelineContext, path: str, notes: RunNotes, message: str) -> None:
    """Log a file that failed before its "Decided" line and its "completed"/"done" line were written (it couldn't be
    read, or kept changing while it was analysed): its start line too, if nothing logged it yet. Never raises: the
    file already has its outcome."""
    try:
        _flush_held(notes)
        title = notes.title or display_name(path)
        path_ids = ids_from_path(path)
        types = notes.types if notes.types is not None else _enabled_types(ctx.settings, path_ids)
        is_episode = notes.is_episode if notes.is_episode is not None else path_ids.is_episode
        if not notes.start_logged:
            notes.start_logged = True
            write_line(file_start_line(title, types, is_episode=is_episode, worker=notes.worker))
        write_line(titled(title, f"Failed: {message}"), "WARNING")
        seconds = _stage_seconds(ctx, notes)
        if notes.worker:
            write_line(
                worker_completed_line(
                    notes.worker, title, seconds, status="failed", reason=message, cpu_rerun=notes.cpu_rerun
                ),
                "WARNING",
            )
        else:
            write_line(titled(title, done_line(seconds, failed=True)), "WARNING")
        notes.logged = True
    except Exception as exc:
        log_swallowed("WARNING", "Couldn't write the job log lines for {}: {!r}", path, exc, exc=exc)


def _log_closing(ctx: PipelineContext, path: str, notes: RunNotes, message: str) -> None:
    """Log the line that ends a file nothing was checked for (not on disk, no server has it, an extra), after whatever
    the run held: the worker's "completed" line when a worker ran the stage. Never raises."""
    try:
        _flush_held(notes)
        title = notes.title or display_name(path)
        if notes.worker:
            write_line(
                worker_completed_line(
                    notes.worker,
                    title,
                    _stage_seconds(ctx, notes),
                    status="skipped",
                    reason=message,
                    cpu_rerun=notes.cpu_rerun,
                )
            )
        else:
            write_line(f"{title}: {message}")
        notes.logged = True
    except Exception as exc:
        log_swallowed("WARNING", "Couldn't write the job log line for {}: {!r}", path, exc, exc=exc)


def log_pickup(item: ProcessableItem, worker: str, *, ctx: PipelineContext) -> None:
    """Log that a worker started a file (``KindHandlers.pickup_fn``): its title and what it's checked for, as the
    checking stage that ran before it found them (from its path, checking nothing yet known, when no checking stage
    ran it first).

    Args:
        item: The file.
        worker: The worker's display name.
        ctx: The job's context.
    """
    path = item.canonical_path
    notes = ctx._run_notes.get(path)
    title = (notes.title if notes is not None else "") or display_name(path)
    path_ids = ids_from_path(path)
    is_episode = notes.is_episode if notes is not None and notes.is_episode is not None else path_ids.is_episode
    # No checking stage ran first to work out the file's real ids (a server's own kind, an online id lookup): its
    # settings alone still say what it's checked for, rather than wrongly saying every type it could have is off.
    types = notes.types if notes is not None and notes.types is not None else _enabled_types(ctx.settings, path_ids)
    if notes is not None:
        notes.start_logged = True
        _flush_held(notes)  # a file a worker works on shows what the checking stage found, before the worker's line
    write_line(file_start_line(title, types, is_episode=is_episode, worker=worker))


def _run(
    item: ProcessableItem,
    ctx: PipelineContext,
    *,
    local: bool,
    gpu: str | None = None,
    gpu_device_path: str | None = None,
    phase_callback: Callable[[str], None] | None = None,
    progress_callback: Callable[..., None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    pause_check: Callable[[], bool] | None = None,
    job_paused: Callable[[], bool] | None = None,
    ffmpeg_threads: int | None = None,
    fallback_callback: Callable[[str], None] | None = None,
    gpu_worker: bool = False,
    worker_name: str | None = None,
) -> ItemOutcome | None:
    """Run one stage of a file under its run lock (``check_item``, ``process_item``).

    ``pause_check`` goes to the detectors (a worker's ``ctx.freeze_check``); ``job_paused`` is the dispatcher's pause
    for the job, which only decides whether a worker waiting for another job's run of the file gives it back.
    ``worker_name`` names the worker in the file's job log lines.
    """
    started = ctx.monotonic()
    if cancel_check and cancel_check():
        early = _early_outcome(ctx._run_notes.get(item.canonical_path))
        if early is not None:
            _forget_run(ctx, item.canonical_path)
        return early or ItemOutcome(FileOutcome.FAILED.value, _CANCELLED)
    if is_extra(item.canonical_path):
        # No source describes a trailer or featurette and no server lists one as an item, so checking it would only
        # wait (and queue retries) for an item that never comes. Folder jobs and library listings both contain them.
        _log_closing(ctx, item.canonical_path, RunNotes(), EXTRAS_NOT_CHECKED)
        return ItemOutcome(FileOutcome.SKIPPED.value, EXTRAS_NOT_CHECKED)
    path = item.canonical_path
    # A worker waiting for another job's run of the file gives it back with a retry (taken as it gives it back) after
    # WORKER_FILE_WAIT_S, or at once while its own job is paused or frozen or the holder is frozen; with no retry left
    # it waits on, for the next run, until the holder is frozen or WORKER_FILE_WAIT_NO_RETRY_S. A cancel ends any wait.
    retried = False
    freeze_check_errors: set[str] = set()

    def stop_waiting(waited_s: float) -> bool:
        nonlocal retried
        if cancel_check and cancel_check():
            return True
        if not local:
            return False  # the check stage never waits (its ``wait_s`` is 0) and never takes a retry promise
        holder_frozen = _holder_frozen(path, freeze_check_errors)
        paused = bool(job_paused and job_paused()) or bool(pause_check and pause_check())
        if (waited_s >= WORKER_FILE_WAIT_S or paused or holder_frozen) and ctx.promise_busy_retry(path):
            retried = True
            return True
        return holder_frozen or waited_s >= WORKER_FILE_WAIT_NO_RETRY_S

    notes: RunNotes | None = None
    for _ in range(MAX_ATTEMPTS):
        try:
            wait_s = None if local else 0.0
            # The check stage is never frozen (``check_item``), so only a worker's run can hold a file frozen.
            frozen = ctx.freeze_check if local else None
            with _file_run_lock(path, wait_s=wait_s, stop=stop_waiting, frozen=frozen) as held:
                if not held:
                    if not local:
                        logger.debug("{} is being run by another job; its worker stage runs it", path)
                        return None
                    early = _early_outcome(ctx._run_notes.get(path))
                    _forget_run(ctx, path)
                    if early is not None:
                        # What the checking stage sent stays the file's result; the other job's run reads it.
                        if retried:
                            ctx.release_busy_retry(path)
                        return early
                    if cancel_check and cancel_check():
                        if retried:
                            ctx.release_busy_retry(path)
                        return ItemOutcome(FileOutcome.FAILED.value, _CANCELLED)
                    given_back = _run_by_another_job(item, ctx, retried=retried)
                    if retried and given_back.outcome_key == FileOutcome.NO_OWNERS.value:
                        ctx.release_busy_retry(path)  # nothing to publish for this job: no retry follows it
                    return given_back
                with ctx._running(path):
                    skipped = ctx._pending_skips.pop(path, {})
                    notes = ctx._run_notes.pop(path, None) or RunNotes()
                    _start_stage(
                        notes,
                        started,
                        worker=(worker_name or "a worker") if local else "",
                        cpu_rerun=local and gpu_worker and gpu is None,
                    )
                    try:
                        outcome = _FileRun(
                            item,
                            ctx,
                            local=local,
                            gpu=gpu,
                            gpu_device_path=gpu_device_path,
                            phase=phase_callback or _no_phase,
                            cancel_check=cancel_check,
                            pause_check=pause_check,
                            skipped=skipped,
                            notes=notes,
                            ffmpeg_threads=ffmpeg_threads,
                            fallback_callback=fallback_callback,
                            gpu_worker=gpu_worker,
                            progress_callback=progress_callback,
                        ).run()
                    except BaseException:
                        # A rerun goes on from here: the retry below after the file changed, or the worker's CPU rerun
                        # after a GPU error; a forced run doesn't ask the sources it already asked again.
                        if skipped:
                            ctx._pending_skips[path] = skipped
                        ctx._run_notes[path] = notes
                        raise
                    if outcome is None:  # handed to a worker
                        if skipped:
                            ctx._pending_skips[path] = skipped
                        ctx._run_notes[path] = notes
                        return None
                    if outcome.outcome_key == FileOutcome.FAILED.value and outcome.message == _CANCELLED:
                        outcome = _early_outcome(notes) or outcome
                    _forget_run(ctx, path)
                    _count_skipped(ctx, skipped)
                    if (
                        not notes.logged
                        and outcome.outcome_key == FileOutcome.FAILED.value
                        and outcome.message != _CANCELLED
                    ):
                        _log_failure(ctx, path, notes, outcome.message)
                    elif not notes.logged and outcome.outcome_key in _NOTHING_CHECKED:
                        _log_closing(ctx, path, notes, outcome.message)
                    elif not notes.logged:
                        _flush_held(notes)  # e.g. a cancelled file: its lines so far are still the job's record
                    return outcome
        except _FileChangedError:
            logger.info("{} changed while its markers were detected; detecting again", path)
            ctx._answers_before.pop(path, None)  # what the new file had stored is read again
            ctx._replaced_at_start.pop(path, None)
    _forget_run(ctx, path)
    message = "The file kept changing while it was analysed; it will be tried again on the next job"
    _log_failure(ctx, path, notes or RunNotes(), message)
    return ItemOutcome(FileOutcome.FAILED.value, message)


def check_item(
    item: ProcessableItem, *, ctx: PipelineContext, cancel_check: Callable[[], bool] | None = None
) -> ItemOutcome | None:
    """Check stage: decide from cheap sources and publish.

    Args:
        item: The file.
        ctx: The job's context.
        cancel_check: True once the job is cancelled.

    Returns:
        The item's outcome, or None when a local detector that needs a worker has to run, or another job is running the
        file (send it to a worker, which waits for that run). A detector that doesn't need one runs here, unless
        another detector that has to run at the same source needs a worker.
    """
    # Never frozen here: the detectors that run on a checking thread are the cheap ones (a season step from cached
    # fingerprints), and a job frozen by its schedule's stop time would otherwise keep checking threads other jobs need.
    return _told_library_health(item.canonical_path, _run(item, ctx, local=False, cancel_check=cancel_check))


def process_item(
    item: ProcessableItem,
    *,
    ctx: PipelineContext,
    gpu: str | None = None,
    gpu_device_path: str | None = None,
    progress_callback: Callable[..., None] | None = None,
    phase_callback: Callable[[str], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    pause_check: Callable[[], bool] | None = None,
    ffmpeg_threads: int | None = None,
    fallback_callback: Callable[[str], None] | None = None,
    gpu_worker: bool = False,
    worker_name: str | None = None,
) -> ItemOutcome:
    """Worker stage: the same steps plus local detectors on the worker's GPU/CPU.

    A job paused on its own doesn't block here: the running file finishes (holding a worker for it would keep previews
    from it). Everything paused, or the job's schedule's stop time, freezes the detectors' running ffmpeg where it is,
    as it freezes previews' (``ctx.freeze_check``). A file another job is running is waited for in slices a cancel
    ends. It is given back for the job's retry (``FILE_BUSY``, the promise taken then) after ``WORKER_FILE_WAIT_S``, or
    at once while this job is paused or frozen or the holder is frozen. With no retry to promise it is given back for
    the next run at once when the holder is frozen, else after ``WORKER_FILE_WAIT_NO_RETRY_S``.

    Args:
        item: The file.
        ctx: The job's context.
        gpu: The worker's GPU type, None on a CPU worker.
        gpu_device_path: The worker's device.
        progress_callback: The worker row's progress ``(percent, done_s, total_s, speed, remaining_s)``; handed to the
            detectors, each FFmpeg run of which reports its own step through it.
        phase_callback: Shows the current step on the worker row.
        cancel_check: True once the job is cancelled.
        pause_check: The dispatcher's pause for the job (its own pause included). Only a wait for another job's run of
            the file uses it (``WORKER_FILE_WAIT_S``); the detectors get ``ctx.freeze_check`` instead.
        ffmpeg_threads: The GPU worker's own ``ffmpeg_threads`` (its GPU's ``gpu_config`` entry); None on a CPU worker
            and for a GPU worker's CPU rerun, which leave ffmpeg its own thread count, as previews do.
        fallback_callback: Shows on the worker's row that a step fell back from the GPU to the CPU inside a detector.
        gpu_worker: Whether a GPU worker runs the file, its CPU rerun included (``gpu`` None): CPU text detection it
            asks for then is its own, not one of the CPU workers' (``TextDetectorPool.detect_boxes``).
        worker_name: The worker's display name, for the file's job log lines.

    Returns:
        The item's outcome.
    """
    outcome = cast(
        ItemOutcome,
        _run(
            item,
            ctx,
            local=True,
            gpu=gpu,
            gpu_device_path=gpu_device_path,
            phase_callback=phase_callback,
            progress_callback=progress_callback,
            cancel_check=cancel_check,
            pause_check=ctx.freeze_check,
            job_paused=pause_check,
            ffmpeg_threads=ffmpeg_threads,
            fallback_callback=fallback_callback,
            gpu_worker=gpu_worker,
            worker_name=worker_name,
        ),
    )
    _told_library_health(item.canonical_path, outcome)
    return outcome


# Outcomes that prove intro & credits ran on the file, so its length was read; the others (skipped, waiting, no owners,
# file gone) never got that far.
_RAN_OUTCOMES = frozenset({FileOutcome.PUBLISHED.value, FileOutcome.UP_TO_DATE.value, FileOutcome.NO_MARKERS.value})


def _told_library_health(path: str, outcome: ItemOutcome | None) -> ItemOutcome | None:
    """Tell Library Health when intro and credits can't be done for a file (no readable length), or now can be.

    Both stages decide files: a file the check stage settles never reaches a worker.

    Args:
        path: The file.
        outcome: The stage's outcome; None (handed to a worker) says nothing yet.

    Returns:
        ``outcome``, unchanged.
    """
    if outcome is None:
        return None
    if outcome.failed and outcome.message == NO_DURATION_MESSAGE:
        record_failure((Feature.INTRO, Feature.CREDITS), path, NO_DURATION_MESSAGE)
    elif outcome.outcome_key in _RAN_OUTCOMES:
        clear_failure((Feature.INTRO, Feature.CREDITS), path)
    return outcome


def kind_handlers(ctx: PipelineContext) -> KindHandlers:
    """Dispatcher handlers bound to one job's context.

    Args:
        ctx: The job's context.

    Returns:
        Handlers for ``submit_items(kind=intro_credits)``.
    """
    return KindHandlers(
        check_fn=lambda item, *, cancel_check=None: check_item(item, ctx=ctx, cancel_check=cancel_check),
        process_fn=lambda item, **kwargs: process_item(item, ctx=ctx, **kwargs),
        pickup_fn=lambda item, worker: log_pickup(item, worker, ctx=ctx),
        outcome_keys=OUTCOME_KEYS,
        check_label="Looking up markers…",
        check_worker_label="Intro & Credits",
        # Half the checking threads, like loudness: a done file's check is mostly waiting on the share and Plex, so
        # more threads finish a scan sooner. The dispatcher keeps a quarter free for preview checks when both run.
        check_share=0.5,
    )
