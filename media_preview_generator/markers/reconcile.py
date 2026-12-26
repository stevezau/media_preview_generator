"""Check servers (reconcile): the job that makes sure servers still show what this app published.

A normal job already reads a file's markers back before calling it up to date, and replaced files get a delayed verify
job. Check servers covers every other file, daily at 04:30 (``web.scheduler.run_markers_check_servers_daily``) or when
asked (``POST /api/markers/reconcile``). It reads back each published server item
(Plex item by item under its database lock proof, Jellyfin and Emby one request per item) and runs the pipeline only
for the files of items that drifted (Plex's own forced detection, a Jellyfin rescan, an Emby refresh the plugin couldn't
heal, a Plex version added since, an item the server replaced), which publishes them again under the normal rules
(Keep Plex's / Keep Emby's, versions, consent). A drifted Plex item's current version files run too, so a file that
replaced a version this app ran gets its own decision there. It also runs decided files whose server had no markers of
its own, with a backoff, so that server's detection since can still shorten their credits (rule 7), and the files of
items whose last publish failed, on the same backoff. A marker the user locked that a server never received (it was
down or not ready when the editor saved) is different: no backoff, every run publishes it again until it lands.
"""

from __future__ import annotations

import functools
import os
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, NamedTuple

from loguru import logger

from ..filesystem import disk_identity
from ..job_kinds import JOB_KIND_INTRO_CREDITS, PRIORITY_LOW
from ..marker_types import MarkerType
from ..plex_db.errors import CapabilityReport
from ..plex_db.plan import Shown
from ..processing.types import ProcessableItem
from ..servers.base import ServerConfig
from ..utils import log_swallowed
from ..utils import utcnow as _utcnow
from ..web.job_models import Job, is_live_retry_chain
from ..web.jobs import get_job_manager
from .outcomes import NOT_IN_LIBRARY, ServerStatus
from .ownership import marker_matches
from .pipeline_facts import RECHECK_AFTER, item_record_for
from .publishers.base import UNREADABLE_IN_A_ROW, MarkerPublisher, stopped_unreadable
from .publishers.factory import publisher_for
from .settings import load_server
from .store import MarkerStore
from .store_rows import ItemPublishStateRow

RECONCILE_SOURCE = "reconcile"
RECONCILE_JOB_NAME = "Intro & Credits · Check servers"
# Job config key holding a run's listing (``CheckServersListing.to_config``): a run revived after a restart checks these
# files instead of reading every server back and listing again.
LISTING_CONFIG_KEY = "check_servers_listing"
# Items per read-back call, so the job's progress moves and a cancel stops between calls.
READ_BACK_BATCH = 500
# Places of a run kept for each list beside the drifted files, so that no long list leaves another without a turn:
# decided files to ask servers again about, files of a user's locked edit, files of failed items. Places a list doesn't
# need go to the others (``_share_out``).
RECHECK_SHARE = 100
UNDELIVERED_LOCKS_SHARE = 100
FAILED_ITEMS_SHARE = 100
# Drift whose item still exists: its current files run along with the files this app published there.
_RUN_LIVE_FILES = frozenset({Shown.VERSIONS_CHANGED, Shown.REPLACED, Shown.MISSING})

# Serialises "is a Check servers job already queued?" with its creation (a schedule tick and a click at once).
_queue_lock = threading.Lock()


def _runnable(path: str, configs: list[ServerConfig]) -> bool:
    """Whether the pipeline can run a file for these servers: it is on disk and a library Intro & Credits goes to on one
    of them holds it.

    A file deleted since it was published, or no longer in a selected library, would only end in a "not found" or
    "skipped" row on every run, ahead of files the job can fix.
    """
    return os.path.isfile(path) and bool(marker_matches(path, configs))


@dataclass(frozen=True)
class Drift:
    """A published server item that no longer shows what this app left there."""

    server_id: str
    item_id: str
    shown: Shown
    files: tuple[str, ...]


def _checked_servers(registry: Any) -> dict[str, ServerConfig]:
    """The servers Check servers reads and writes (enabled, with Intro & Credits on), by id."""
    return {
        cfg.id: cfg for cfg in registry.configs() if cfg.enabled and load_server(cfg.markers, cfg.type.value).enabled
    }


def _items_to_read_back(store: MarkerStore, server_id: str) -> list[ItemPublishStateRow]:
    """The server's published items that still have something to read back, with their ``own_types``.

    A file gone or replaced since its run says nothing about the item now: a deleted version's kept status would list
    the item as missing on every run.
    """
    rows = []
    for row in store.published_items(server_id):
        own = frozenset(k.type for k in row.kept_own if disk_identity(k.path) == (k.size, k.mtime_ns))
        own -= {m.type for m in row.markers} | row.kept_types
        if row.markers or row.kept_types or own:
            rows.append(replace(row, own_types=own))
    return rows


def find_drift(
    *,
    registry: Any,
    store: MarkerStore,
    capability: Callable[[ServerConfig, MarkerPublisher], CapabilityReport] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    progress_callback: Callable[[int, int, str], None] | None = None,
) -> tuple[list[Drift], list[str]]:
    """Read back every published item on every enabled server with Intro & Credits on.

    An item the server no longer has is drift while a file of it can still run (the pipeline finds its new item);
    otherwise it is marked gone quietly (``MarkerStore.mark_item_gone``).

    Args:
        registry: The job's ``ServerRegistry``.
        store: The markers store.
        capability: The job's cached capability check (``pipeline_facts.cached_capability``); None asks the publisher.
        cancel_check: True once the job is cancelled; items not read by then are left out.
        progress_callback: ``(items read, items on this server, message)`` after each batch.

    Returns:
        The drifted items with their local files, and job warnings (servers skipped or that failed, items that
        couldn't be read).
    """
    drifts: list[Drift] = []
    warnings: list[str] = []
    for cfg in _checked_servers(registry).values():
        if cancel_check and cancel_check():
            break
        settings = load_server(cfg.markers, cfg.type.value)
        rows = _items_to_read_back(store, cfg.id)
        if not rows:
            continue
        name = cfg.name or cfg.id
        server = registry.get(cfg.id)
        if server is None:
            warnings.append(f"Couldn't check {name}: no connection to it")
            continue
        publisher = publisher_for(
            server,
            cfg,
            item_record=functools.partial(item_record_for, store, cfg.id),
            ui_details=False,
        )
        answers: dict[str, Shown | None] = {}
        live: dict[str, tuple[str, ...]] = {}
        sibling_kept: dict[str, frozenset[MarkerType]] = {}
        stopped = failed = False
        try:
            report = capability(cfg, publisher) if capability is not None else publisher.capability()
            if not report.ready:
                warnings.append(f"Skipped {name}: {report.message or report.state.value}")
                continue
            for first in range(0, len(rows), READ_BACK_BATCH):
                if cancel_check and cancel_check():
                    break
                # A type a file left to the server's own marker is read back like a kept one: gone from the server,
                # or the server set to use ours, and the file runs again.
                # An item with nothing of ours and nothing kept has no versions to agree on: its recorded version files
                # may be from before (a write with nothing to send doesn't read the item), so they aren't compared.
                batch = [
                    (
                        r.item_id,
                        list(r.markers),
                        r.kept_types | r.own_types,
                        r.item_files if r.markers or r.kept_types else None,
                    )
                    for r in rows[first : first + READ_BACK_BATCH]
                ]
                read = publisher.shows_many(batch, cancel_check=cancel_check)
                answers.update(read)
                live.update({item_id: tuple(publisher.live_files(item_id)) for item_id in read})
                sibling_kept.update({item_id: publisher.sibling_kept_types(item_id) for item_id in read})
                if stopped_unreadable(batch, read):
                    stopped = True
                    break
                if progress_callback is not None:
                    progress_callback(first + len(batch), len(rows), f"Checking {name}…")
        except Exception as exc:
            log_swallowed("WARNING", "Check servers couldn't check {}: {!r}", name, exc, exc=exc)
            failed = True  # what was read before this batch is still looked at
        found, unreadable = _drifted(
            store, cfg, rows, answers, live, sibling_kept, release_kept=not settings.keeps_server_markers
        )
        drifts.extend(found)
        if stopped:
            logger.warning("Check servers stopped reading {}: {} reads in a row failed", name, UNREADABLE_IN_A_ROW)
        if stopped or failed:
            warnings.append(f"Couldn't check {name}")
        elif unreadable:
            warnings.append(f"Couldn't read what {unreadable} item(s) show on {name}")
    return drifts, warnings


def _drifted(
    store: MarkerStore,
    cfg: ServerConfig,
    rows: list,
    answers: dict[str, Shown | None],
    live: dict[str, tuple[str, ...]],
    sibling_kept: dict[str, frozenset[MarkerType]],
    *,
    release_kept: bool,
) -> tuple[list[Drift], int]:
    """One server's drifted items from its read-back answers (``find_drift``), and how many items couldn't be read.

    ``live`` holds each read item's current files (``MarkerPublisher.live_files``), ``sibling_kept`` the types kept on
    the other items holding them (``MarkerPublisher.sibling_kept_types``).
    """
    name = cfg.name or cfg.id
    drifts: list[Drift] = []
    unreadable = 0
    for row in rows:
        if row.item_id not in answers:
            continue  # cancelled before this item was read
        shown = answers[row.item_id]
        if shown is None:
            unreadable += 1
            continue
        # A type kept as the server's own (or left to it undecided) goes back to ours once the server is set to use
        # ours: the pipeline reads and writes it.
        kept = row.kept_types or row.own_types or sibling_kept.get(row.item_id)
        if shown is Shown.OURS and kept and release_kept:
            shown = Shown.REPLACED
        if shown is Shown.OURS:
            continue
        files = tuple(path for path in store.files_for_item(cfg.id, row.item_id) if _runnable(path, [cfg]))
        if shown in _RUN_LIVE_FILES:
            # A version replaced by a file this app never ran (an upgrade that deleted the old file) would keep the
            # markers decided for the old file: the new file's publish replaces or removes them.
            files += tuple(path for path in live.get(row.item_id, ()) if path not in files and _runnable(path, [cfg]))
        if files:
            drifts.append(Drift(cfg.id, row.item_id, shown, files))
        elif shown is Shown.GONE:
            logger.debug("{} no longer has item {}, and no file here runs for it", name, row.item_id)
            store.mark_item_gone(cfg.id, row.item_id)
        else:
            logger.debug("{} item {}: {}, but no file here that Intro & Credits goes to runs for it", name, row.item_id,
                         shown.value)  # fmt: skip
    return drifts, unreadable


def files_to_ask_servers_again(
    *, registry: Any, store: MarkerStore, limit: int, now: datetime | None = None
) -> dict[str, frozenset[str]]:
    """Decided files whose server had no markers of its own, on the ``RECHECK_AFTER`` backoff
    (``MarkerStore.server_rechecks_due``), with the servers to ask again.

    Every enabled server counts, with Intro & Credits on or not: its markers are evidence either way. Listing a file
    uses nothing: its turn is used once it ran (``CheckServersListing.count_checked``), so a run cancelled or ended by
    a restart first leaves it due. A file the pipeline couldn't run (gone from disk, no longer in a library Intro &
    Credits goes to) is left out and taken at once, so it waits for its turn behind the rest.

    Args:
        registry: The job's ``ServerRegistry``.
        store: The markers store.
        limit: Most (file, server) pairs.
        now: The current time (default: now).

    Returns:
        Per file to run, the ids of the servers it is asked again for.
    """
    if limit <= 0:
        return {}
    configs = [cfg for cfg in registry.configs() if cfg.enabled]
    due = store.server_rechecks_due([cfg.id for cfg in configs], now=now or _utcnow(), after=RECHECK_AFTER, limit=limit)
    runnable: dict[str, bool] = {}
    servers: dict[str, set[str]] = {}
    cant_run: list[tuple[str, str]] = []
    for path, server_id in due:
        if path not in runnable:
            runnable[path] = _runnable(path, configs)
        if runnable[path]:
            servers.setdefault(path, set()).add(server_id)
        else:
            cant_run.append((path, server_id))
    store.mark_server_rechecks_taken(cant_run)
    return {path: frozenset(ids) for path, ids in servers.items()}


def files_of_failed_items(
    *, registry: Any, store: MarkerStore, limit: int, now: datetime | None = None
) -> dict[str, frozenset[tuple[str, str]]]:
    """Server items whose last publish failed, on the ``RECHECK_AFTER`` backoff (``MarkerStore.failed_items_due``), and
    their files.

    A failed write queues no retry and leaves the item out of the read-back, so its markers would stay unchecked and
    the new decision unpublished until another job ran the file. Only servers Check servers reads back count. Items are
    listed while their files fit in ``limit``; a listed item's retry is counted once one of its files ran
    (``CheckServersListing.count_checked``). One none of whose files can run is counted at once, so it stops after the
    last step like the rest. A failed publish from a file whose part moved to another item (a merge or split) marks the
    new item failed while the file's record still points at the old item, so the new item lists no file here: the file
    runs again through the old item's drift instead.

    Args:
        registry: The job's ``ServerRegistry``.
        store: The markers store.
        limit: Most files to list.
        now: The current time (default: now).

    Returns:
        Per file, the ``(server_id, item_id)`` failed items it is listed for.
    """
    if limit <= 0:
        return {}
    configs = _checked_servers(registry)
    items_by_path: dict[str, set[tuple[str, str]]] = {}
    no_file_runs: list[tuple[str, str]] = []
    for server_id, item_id in store.failed_items_due(list(configs), now=now or _utcnow(), after=RECHECK_AFTER):
        files = [path for path in store.files_for_item(server_id, item_id) if _runnable(path, [configs[server_id]])]
        if len(items_by_path.keys() | set(files)) > limit:
            break
        if not files:
            no_file_runs.append((server_id, item_id))
        for path in files:
            items_by_path.setdefault(path, set()).add((server_id, item_id))
    store.record_failed_item_retries(no_file_runs)
    return {path: frozenset(items) for path, items in items_by_path.items()}


def files_of_undelivered_locks(*, registry: Any, store: MarkerStore, limit: int) -> list[str]:
    """Files whose locked marker a server that Intro & Credits goes to never received.

    The editor saves and locks first and publishes inside the request; a server that was down or not
    ready then is left for "the next Check servers run", as the editor tells the user. Nothing else lists such a file:
    the server shows what this app last left there, so it hasn't drifted, and a skipped publish isn't a failed item, so
    the retry backoff never reaches it. A user's own edit isn't left waiting a day, so each run lists the file again
    until a server has it. A server that stays not ready (plugin missing) keeps its files listed: each costs a cached
    capability check and no write, and takes its turn behind the files tried longer ago.

    Args:
        registry: The job's ``ServerRegistry``.
        store: The markers store.
        limit: Most files to list.

    Returns:
        The files that the pipeline can run for a server they were missed on, the longest untried first.
    """
    if limit <= 0:
        return []
    configs = _checked_servers(registry)
    runnable = (
        path
        for path, server_id in store.files_with_undelivered_locks(list(configs))
        if _runnable(path, [configs[server_id]])
    )
    return list(dict.fromkeys(runnable))[:limit]


@dataclass(frozen=True)
class CheckServersListing:
    """The files one Check servers run checks.

    Attributes:
        items: The files, a season's episodes together, without item id hints (a drifted item may be gone or merged,
            so each file's item is looked up again).
        warnings: Job warnings.
        drifted: Per listed file, the ``(server_id, item_id)`` drifted items it was listed for.
        rechecks: Per listed file, the ids of the servers asked again for their own markers (``count_checked``).
        retries: Per listed file, the ``(server_id, item_id)`` failed items it is retried for (``count_checked``).
        listed_at: When the run listed its files (ISO time), or None for a listing with no retries to count.
    """

    items: list[ProcessableItem]
    warnings: list[str]
    drifted: dict[str, frozenset[tuple[str, str]]] = field(default_factory=dict)
    rechecks: dict[str, frozenset[str]] = field(default_factory=dict)
    retries: dict[str, frozenset[tuple[str, str]]] = field(default_factory=dict)
    listed_at: str | None = None

    def to_config(self) -> dict[str, Any]:
        """The listing as JSON for the job's config (``LISTING_CONFIG_KEY``).

        Returns:
            ``files`` (in order), ``warnings``, ``drifted`` and ``retries`` (per file, its sorted
            ``[server_id, item_id]`` pairs), ``rechecks`` (per file, its sorted server ids) and ``listed_at``.
        """
        return {
            "files": [item.canonical_path for item in self.items],
            "warnings": list(self.warnings),
            "drifted": _pairs_to_config(self.drifted),
            "rechecks": {path: sorted(server_ids) for path, server_ids in self.rechecks.items()},
            "retries": _pairs_to_config(self.retries),
            "listed_at": self.listed_at,
        }

    @classmethod
    def from_config(cls, stored: object) -> CheckServersListing | None:
        """The listing a run kept on its job (:meth:`to_config`).

        A listing kept by a build that used the rechecks and retries up when it listed them has neither: nothing is
        counted again.

        Args:
            stored: The job config's ``LISTING_CONFIG_KEY`` value.

        Returns:
            The listing, or None when nothing usable is stored (the run lists its files again).
        """
        if not isinstance(stored, dict):
            return None
        files, warnings = stored.get("files"), stored.get("warnings", [])
        rechecks, listed_at = stored.get("rechecks", {}), stored.get("listed_at")
        if not isinstance(files, list) or not all(isinstance(path, str) for path in files):
            return None
        if not isinstance(warnings, list) or not all(isinstance(text, str) for text in warnings):
            return None
        drifted, retries = _pairs_from_config(stored.get("drifted", {})), _pairs_from_config(stored.get("retries", {}))
        if drifted is None or retries is None:
            return None
        if not isinstance(rechecks, dict) or not all(
            isinstance(ids, list) and all(isinstance(server_id, str) for server_id in ids) for ids in rechecks.values()
        ):
            return None
        if listed_at is not None and not isinstance(listed_at, str):
            return None
        return cls(
            _listed_items(files),
            list(warnings),
            drifted,
            {path: frozenset(ids) for path, ids in rechecks.items()},
            retries,
            listed_at,
        )

    def count_checked(self, store: MarkerStore, path: str) -> None:
        """After a listed file ran: use the server rechecks and failed-item retries it was listed for. Never raises.

        Its servers are marked taken (``MarkerStore.mark_server_rechecks_taken``), and each failed item counts one
        retry, once per listing (``MarkerStore.record_failed_item_retries``), however many of its files run. A file
        that didn't run (a cancel, a restart before it) uses nothing, so its checks stay due for the next run.

        Args:
            store: The markers store.
            path: The file.
        """
        servers, items = self.rechecks.get(path), self.retries.get(path)
        # Each on its own: a failed mark mustn't keep a retry uncounted, or the other way round.
        counts: list[Callable[[], None]] = []
        if servers:
            counts.append(lambda: store.mark_server_rechecks_taken([(path, sid) for sid in sorted(servers)]))
        if items:
            counts.append(lambda: store.record_failed_item_retries(sorted(items), listed_at=self.listed_at))
        for count in counts:
            try:
                count()
            except Exception as exc:
                log_swallowed(
                    "WARNING",
                    "Check servers couldn't count the checks of {}: {!r}",
                    os.path.basename(path),
                    exc,
                    exc=exc,
                )

    def confirmed_gone_items(self, registry: Any, path: str, rows: Iterable[object]) -> set[tuple[str, str]]:
        """After a listed file ran: the drifted items it was listed for that the server confirms no longer exist, where
        the file's row for that server says "not in this server's library". Nothing is written here: the job marks them
        gone (``MarkerStore.mark_item_gone``) only once it has queued the file's retry, so a run that ends before that
        leaves them to be read back and confirmed again next run. An item the server doesn't confirm gone stays and is
        read back on the next run.

        Args:
            registry: The job's ``ServerRegistry``.
            path: The file.
            rows: The file's per-server rows.

        Returns:
            The ``(server_id, item_id)`` items confirmed gone.
        """
        gone: set[tuple[str, str]] = set()
        for row in rows:
            if not isinstance(row, dict) or row.get("status") != ServerStatus.WAITING.value:
                continue
            if row.get("reason_code") != NOT_IN_LIBRARY:
                continue
            for server_id, item_id in self.drifted.get(path, ()):
                if server_id != row.get("server_id"):
                    continue
                name = _server_name(registry, server_id)
                if _confirmed_missing(registry, server_id, item_id):
                    logger.info("{} no longer has item {}", name, item_id)
                    gone.add((server_id, item_id))
                else:
                    logger.info("{} didn't confirm item {} is gone; Check servers reads it back again", name, item_id)
        return gone


def _pairs_to_config(pairs_by_path: dict[str, frozenset[tuple[str, str]]]) -> dict[str, list[list[str]]]:
    return {path: sorted([list(pair) for pair in pairs]) for path, pairs in pairs_by_path.items()}


def _pairs_from_config(stored: object) -> dict[str, frozenset[tuple[str, str]]] | None:
    """:func:`_pairs_to_config`'s value read back; None when it isn't one."""
    if not isinstance(stored, dict):
        return None
    pairs: dict[str, frozenset[tuple[str, str]]] = {}
    for path, items in stored.items():
        if not isinstance(items, list) or not all(
            isinstance(pair, list) and len(pair) == 2 and all(isinstance(part, str) for part in pair) for pair in items
        ):
            return None
        pairs[path] = frozenset((first, second) for first, second in items)
    return pairs


def _server_name(registry: Any, server_id: str) -> str:
    """The server's name for a log line; its id when the server is gone or has no name."""
    cfg = registry.get_config(server_id)
    return (cfg.name if cfg is not None else "") or server_id


def _confirmed_missing(registry: Any, server_id: str, item_id: str) -> bool:
    """Whether the server itself says the item doesn't exist (a failed lookup isn't that)."""
    cfg, server = registry.get_config(server_id), registry.get(server_id)
    if cfg is None or server is None:
        return False
    try:
        return publisher_for(server, cfg, ui_details=False).item_missing(item_id) is True
    except Exception as exc:
        log_swallowed(
            "DEBUG", "Couldn't ask {} whether item {} exists: {!r}", cfg.name or server_id, item_id, exc, exc=exc
        )
        return False


def check_servers_listing(
    *,
    registry: Any,
    store: MarkerStore,
    max_files: int,
    capability: Callable[[ServerConfig, MarkerPublisher], CapabilityReport] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    progress_callback: Callable[[int, int, str], None] | None = None,
) -> CheckServersListing:
    """Check servers' files: those of drifted published items, of locked edits a server never received, of items whose
    last publish failed (on their backoff), then decided files to ask servers again about.

    At most ``max_files``. Each list but the drifted one has places kept for it, and the places left are handed on in
    the order above (``_share_out``). Every list takes turns across runs: drifted items never listed first, then the
    least recently listed; locked edits the longest untried first; the others on their backoff. A recheck or a failed
    item's retry is used once a file listed for it ran (``CheckServersListing.count_checked``), not here.

    Args:
        registry: The job's ``ServerRegistry``.
        store: The markers store.
        max_files: Most files in the run.
        capability: The job's cached capability check.
        cancel_check: True once the job is cancelled; asked between items, it is also where the job waits out a
            pause (``job_runner._cancel_check_waiting_out_pause``).
        progress_callback: ``(current, total, message)`` for the job banner.

    Returns:
        The listing.
    """
    check = cancel_check or (lambda: False)
    drifts, warnings = find_drift(
        registry=registry, store=store, capability=capability, cancel_check=check, progress_callback=progress_callback
    )
    now = _utcnow()
    in_turn = _drifts_in_turn(store, drifts)
    locked: list[str] = []
    failed: dict[str, frozenset[tuple[str, str]]] = {}
    recheck: dict[str, frozenset[str]] = {}
    if not check():
        # Each list could fill the run by itself; ``_share_out`` decides what each gets.
        locked = files_of_undelivered_locks(registry=registry, store=store, limit=max_files)
        failed = files_of_failed_items(registry=registry, store=store, limit=max_files, now=now)
        recheck = files_to_ask_servers_again(registry=registry, store=store, limit=max_files, now=now)
    took_drifts, took_locked, took_failed, took_recheck = _share_out(
        [[d.files for d in in_turn], [(p,) for p in locked], [(p,) for p in failed], [(p,) for p in recheck]],
        (0, UNDELIVERED_LOCKS_SHARE, FAILED_ITEMS_SHARE, RECHECK_SHARE),
        max_files,
    )
    chosen = [drift for index, drift in enumerate(in_turn) if index in took_drifts]
    undelivered = [path for index, path in enumerate(locked) if index in took_locked]
    retried = {path: items for index, (path, items) in enumerate(failed.items()) if index in took_failed}
    asked_again = {path: ids for index, (path, ids) in enumerate(recheck.items()) if index in took_recheck}
    drifted: dict[str, set[tuple[str, str]]] = {}
    for drift in chosen:
        for path in drift.files:
            drifted.setdefault(path, set()).add((drift.server_id, drift.item_id))
    left = len({path for drift in drifts for path in drift.files} - set(drifted))
    if left:
        warnings.append(f"{left} more changed file(s) are checked on a later run")
    store.record_drift_listed((drift.server_id, drift.item_id) for drift in chosen)
    logger.info(
        "Check servers: {} published item(s) changed on servers ({} file(s) this job); {} file(s) with a locked marker "
        "a server never received; {} file(s) of items whose last publish failed; {} decided file(s) to ask servers "
        "again for their own markers",
        len(drifts),
        len(drifted),
        len(undelivered),
        len(retried),
        len(asked_again),
    )
    paths = sorted(
        set(drifted) | set(undelivered) | set(retried) | set(asked_again), key=lambda p: (os.path.dirname(p), p)
    )
    return CheckServersListing(
        _listed_items(paths),
        warnings,
        {path: frozenset(pairs) for path, pairs in drifted.items()},
        rechecks=asked_again,
        retries=retried,
        listed_at=now.isoformat(),
    )


def _listed_items(paths: Iterable[str]) -> list[ProcessableItem]:
    # No item id hints: a drifted item may be gone or merged, so each file's item is looked up again.
    return [
        ProcessableItem(canonical_path=p, server_id="", item_id_by_server={}, title=os.path.basename(p)) for p in paths
    ]


def _drifts_in_turn(store: MarkerStore, drifts: list[Drift]) -> list[Drift]:
    """The drifted items in the order they take their turn: never listed first, then the least recently listed."""
    listed: dict[tuple[str, str], str] = {}
    for server_id in {drift.server_id for drift in drifts}:
        ids = [drift.item_id for drift in drifts if drift.server_id == server_id]
        listed.update({(server_id, item): at for item, at in store.drift_listed_at(server_id, ids).items()})
    return sorted(
        drifts, key=lambda d: ((d.server_id, d.item_id) in listed, listed.get((d.server_id, d.item_id), ""), d.files)
    )


def _share_out(lists: list[list[tuple[str, ...]]], shares: tuple[int, ...], max_files: int) -> list[set[int]]:
    """Which entries of each list a run takes, at most ``max_files`` files in all.

    First every list takes entries up to its share, then the places left are handed on list by list in the order given.
    A file on several lists takes one place. The first list's first entry is always taken, so an item with more files
    than a run takes still gets its turn.

    Args:
        lists: The lists in the order they are handed places, each entry's files in the order they take their turn.
        shares: The places kept for each list. A share is at most an equal part of the run, so a small run has one for
            every list too.
        max_files: Most files in the run.

    Returns:
        Per list, the indexes of the entries taken.
    """
    held: set[str] = set()
    taken: list[set[int]] = [set() for _ in lists]
    for index, share in enumerate(shares):
        places = min(share, max_files // len(lists))
        for position, files in enumerate(lists[index]):
            new = set(files) - held
            if len(new) <= places:
                places -= len(new)
                held |= new
                taken[index].add(position)
    for index, entries in enumerate(lists):
        for position, files in enumerate(entries):
            if position in taken[index]:
                continue
            if (index == 0 and not taken[0]) or len(held.union(files)) <= max_files:
                held.update(files)
                taken[index].add(position)
    return taken


def unfinished_reconcile_job() -> Job | None:
    """The Check servers job that is queued or running, if any.

    A run whose own work is done and only its retry chain is left (``is_live_retry_chain``) doesn't count: its retry
    lists only the files it retries.
    """
    jm = get_job_manager()
    for job in [*jm.get_pending_jobs(), *jm.get_running_jobs()]:
        cfg = job.config or {}
        if job.kind == JOB_KIND_INTRO_CREDITS and cfg.get("reconcile") and not is_live_retry_chain(cfg):
            return job
    return None


class ReconcileQueued(NamedTuple):
    """What ``run_markers_reconcile`` did: the Check servers job's id (None when Intro & Credits is off everywhere) and
    whether this call created it (False: one was already queued or running)."""

    job_id: str | None
    created: bool


def run_markers_reconcile(*, priority: int = PRIORITY_LOW, parent_schedule_id: str = "") -> ReconcileQueued:
    """Queue Intro & Credits · Check servers (a schedule tick, ``POST /api/markers/reconcile``).

    Args:
        priority: The new job's priority (LOW unless the schedule or the request sets one).
        parent_schedule_id: The schedule that queued it.

    Returns:
        The job's id and whether it was created now; a Check servers job already queued or running is reused.
    """
    from .triggers import create_intro_credits_job, markers_enabled_anywhere

    if not markers_enabled_anywhere():
        logger.info("Check servers: Intro & Credits is off on every server; nothing to check")
        return ReconcileQueued(None, False)
    with _queue_lock:
        existing = unfinished_reconcile_job()
        if existing is not None:
            logger.info("Check servers is already pending as job {}", existing.id[:8])
            return ReconcileQueued(existing.id, False)
        job = create_intro_credits_job(
            library_name=RECONCILE_JOB_NAME,
            priority=priority,
            source=RECONCILE_SOURCE,
            reconcile=True,
            parent_schedule_id=parent_schedule_id,
        )
    return ReconcileQueued(job.id, True)
