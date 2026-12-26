"""Plex publisher: direct writes into Plex's library database.

Plex has no API for intro/credits markers. It serves markers from ``taggings`` rows on its single
``tags(tag_type=12, tag='')`` row, and rebuilds those rows from ``media_parts.extra_data`` when it re-detects, so
both places are written in one short transaction. Proven on PMS 1.43.4 (1.43.5 and 1.43.6: same schema,
see ``MIN_PMS_VERSION``); anything unexpected stops writes.

``capability()``, every write and every read-back first prove that Plex holds the database open (``plex_db.database``).
Markers read as evidence come over Plex's HTTP API (``sources.server_markers``); only the read-back of what this app
left on an item (``shows``) reads the database.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from typing import TYPE_CHECKING

from loguru import logger

from ...filesystem import PROC_MOUNTINFO
from ...marker_types import FileLimits, Marker, MarkerType
from ...plex_db import locks
from ...plex_db.codec import numeric_rating_key, shown_by_plex
from ...plex_db.database import LOCAL_CHECK_TRUST_S, LocalPlexDb, PlexDatabase, trust_guard
from ...plex_db.errors import (
    Capability,
    CapabilityReport,
    ItemNotFoundError,
    PublishError,
    beside_another_plex,
    node_wording,
    raise_unless_ready,
)
from ...plex_db.locks import plex_db_path
from ...plex_db.plan import (
    ItemRead,
    ItemRecord,
    Part,
    RemoveOwnRequest,
    Shown,
    ShownAsk,
    SiblingState,
    WriteRequest,
    files_of_versions,
)
from ...plex_versions import is_optimized_copy
from ...utils import log_swallowed
from .base import (
    SERVER_MARKERS_OFF,
    UNREADABLE_IN_A_ROW,
    MarkerPublisher,
    PublishResult,
    ReadBackItem,
    agreed_across_versions,
)

if TYPE_CHECKING:
    from ...servers.base import ServerConfig
    from ...servers.plex import PlexServer
    from ..settings import ServerMarkersSettings

SAME_HOST_PATH_ADVICE = (
    "Mount the exact folder Plex uses, on the same machine "
    "(on unRAID, the same /mnt/cache or /mnt/user path Plex uses)."
)
# How long the read before detection (``types_not_made_for_file``) waits for the database locks. Asked for every file
# Plex keeps its own markers of, so a busy database means "can't tell" (asked again next run), never a writer's wait.
STALE_READ_WAIT_S = 5.0
# When a READY file check was made. Per database (``PlexDatabase.trust_key``), not per publisher: a publisher is built
# for every file, so a cache on it never hit.
_ready_file_checks: dict[object, tuple[float, CapabilityReport]] = {}


@contextmanager
def _nothing_written_yet() -> Iterator[None]:
    """What fails in here fails before the write is sent, so the item still holds what it held."""
    try:
        yield
    except PublishError as exc:
        exc.nothing_written = True
        raise


class PlexMarkerPublisher(MarkerPublisher):
    """Writes markers into one Plex server's database."""

    supported_types = frozenset({MarkerType.INTRO, MarkerType.CREDITS})
    name = "plex_db"
    # One SQLite transaction per write — but __init__ takes this from the database half: a write through the
    # Plex database node can lose its answer after that transaction committed.
    atomic_writes = True

    def __init__(
        self,
        server: PlexServer,
        config: ServerConfig,
        settings: ServerMarkersSettings,
        *,
        sibling_markers: Callable[[str], dict[MarkerType, tuple[Marker, ...]] | None] | None = None,
        item_record: Callable[[str], ItemRecord | None] | None = None,
        settings_provider: Callable[[], ServerMarkersSettings] | None = None,
        mountinfo_path: str = PROC_MOUNTINFO,
        ui_details: bool = True,
        db_timeout_s: float | None = None,
        db: PlexDatabase | None = None,
    ) -> None:
        """Create the publisher.

        Args:
            server: Live ``PlexServer`` client.
            config: That server's ``ServerConfig``.
            settings: That server's ``ServerMarkersSettings``.
            sibling_markers: Looks up decided markers for another local file (multi-version items).
            item_record: Looks up markers.db's record of another Plex item (None when there is none), for the items
                sharing a written item's files: the other episodes of a multi-episode file. Without it they are
                written as having no record, and the read-back doesn't look at them.
            settings_provider: Returns the saved settings right now; when given, every check (and so every write)
                reads the switch and the database-write confirmation from it instead of ``settings``.
            mountinfo_path: For tests.
            ui_details: Ask Plex for its own detection settings in ``capability()`` (the Edit dialog shows them); a job
                doesn't need them.
            db_timeout_s: The longest a single check or write waits for the database locks; None uses
                ``BUSY_TIMEOUT_S``. The Inspector's publish-now path shortens it, since a job's wait alone outlasts the
                deadline a web request may take.
            db: Where the database work runs. The default opens the file this process can see; a server with a Plex
                Plex database node gets ``plex_db.remote.RemotePlexDb`` instead (``publishers.factory``).
        """
        self._server = server
        self._config = config
        self._settings = settings
        self._settings_provider = settings_provider
        self._sibling_markers = sibling_markers or (lambda _path: None)
        self._item_record = item_record
        self._sibling_kept: dict[str, frozenset[MarkerType]] = {}
        self._ui_details = ui_details
        self._db_timeout_s = db_timeout_s
        self._db = db or LocalPlexDb(self.db_path, label=config.name, mountinfo_path=mountinfo_path)
        # A write through the Plex database node can fail with its answer lost after the transaction committed, so
        # that publisher is not atomic and its record of what is ours is unknown after a failure.
        self.atomic_writes = self._db.atomic_writes
        self._live_files: dict[str, tuple[str, ...]] = {}

    def _db_timeout(self) -> float:
        """The longest one check or write waits for the database locks."""
        return locks.BUSY_TIMEOUT_S if self._db_timeout_s is None else self._db_timeout_s

    def _db_deadline(self) -> float:
        """When one check or write stops waiting for the database locks (``time.monotonic()``)."""
        return locks.monotonic() + self._db_timeout()

    @staticmethod
    def db_path_for(config: ServerConfig) -> str | None:
        """DB path from a server's config, or None when its Plex config folder isn't set.

        Args:
            config: The server's ``ServerConfig``.

        Returns:
            The library database's path as this app sees it.
        """
        folder = str((config.output or {}).get("plex_config_folder") or "").strip()
        return plex_db_path(folder) if folder else None

    def db_path(self) -> str | None:
        """DB path as this app sees it, or None when the Plex config folder isn't set.

        With a Plex database node the file is on Plex's machine and this path is not opened: the node reports its own
        (``capability().details["db_path"]``).
        """
        return self.db_path_for(self._config)

    def project(self, markers: Iterable[Marker]) -> list[Marker]:
        """Keep the types Plex shows, at the times it can show them (:func:`shown_by_plex`), ordered by start."""
        return super().project(shown_by_plex(markers))

    def _live_settings(self) -> ServerMarkersSettings:
        return self._settings_provider() if self._settings_provider is not None else self._settings

    def _local_checks(self, *, deadline: float, trust_recent: bool = False) -> CapabilityReport:
        """Settings (read live when a ``settings_provider`` was given), then the database's own file checks.

        The file checks run where the database is: in this process, or on the Plex database node (``PlexDatabase``).
        Neither needs a Plex connection.

        Args:
            deadline: When to stop waiting for the lock on the database.
            trust_recent: A read-only caller reuses a READY file check made in the last ``LOCAL_CHECK_TRUST_S``
                (the settings are still read live). Writes and ``capability()`` always check again.

        Returns:
            READY when all pass. A missing lock holder is reported as UNREACHABLE with ``details["lock_holder"]``
            False, so ``capability()`` can tell "Plex stopped" from "different file".
        """
        settings = self._live_settings()
        if not settings.enabled:
            return CapabilityReport(Capability.DISABLED, SERVER_MARKERS_OFF)
        if not settings.db_write_confirmed_at:
            return CapabilityReport(Capability.NEEDS_CONFIRMATION, "Confirm the Plex database write to turn this on")
        key = self._db.trust_key()
        with trust_guard:
            proven = _ready_file_checks.get(key) if key is not None else None
        if trust_recent and proven is not None and locks.monotonic() - proven[0] < LOCAL_CHECK_TRUST_S:
            report = proven[1]
        else:
            report = self._db.file_checks(deadline=deadline)
            if key is not None:
                with trust_guard:
                    if report.ready:
                        _ready_file_checks[key] = (locks.monotonic(), report)
                    else:
                        _ready_file_checks.pop(key, None)
        return self._another_plexs_node(report) or report

    def _another_plexs_node(self, report: CapabilityReport) -> CapabilityReport | None:
        """Refuse a node that is next to a different Plex than this server (a mistyped address).

        Both sides name Plex's own machine identifier — this app from the server it is connected to, the node from
        the preferences of the Plex whose database it would write (``plex_machine_identifier``: Preferences.xml, the
        registry on Windows, a property list on macOS). Anything else would write one Plex's markers into
        another Plex's database. Silence isn't proof: when either side doesn't say, the write goes ahead.

        Args:
            report: What the database half answered.

        Returns:
            The refusal, with ``details["agent"]["wrong_plex"]`` set, or None when the two identifiers match or one
            of them is unknown. The flag is what the Setup Health row reads: a node that answered and was refused
            anyway is otherwise indistinguishable from one whose answer simply couldn't be decoded, and telling the
            user to check a correct address would send them after the wrong thing.
        """
        agent = report.details.get("agent") or {}
        theirs, ours = str(agent.get("machine_identifier") or ""), str(self._config.server_identity or "")
        if not theirs or not ours or theirs == ours:
            return None
        return CapabilityReport(
            Capability.AGENT_UNAVAILABLE,
            beside_another_plex(
                str(agent.get("url") or ""), self._config.name, "markers", str(agent.get("name") or "")
            ),
            {**report.details, "agent": {**agent, "wrong_plex": True}},
        )

    def _through_the_node(self, local: CapabilityReport) -> CapabilityReport | None:
        """The database half's refusal, said about the node's container instead of about this app (``node_wording``).

        Args:
            local: What the database half answered.

        Returns:
            The same state and details with the node's wording, or None when no node ran the check, or its answer
            says nothing about where the app runs. Plex not holding the file open is left to :meth:`capability`,
            which tells "Plex stopped" from "a different file" by asking Plex.
        """
        if not local.details.get("agent") or local.details.get("lock_holder") is False:
            return None
        reworded = node_wording(local)
        return None if reworded is local else reworded

    def capability(self) -> CapabilityReport:
        """Check settings, DB location and lock sharing, Plex Pass, schema and the marker tag row."""
        local = self._local_checks(deadline=self._db_deadline())
        # The node's own problems (unreachable, wrong key, wrong version, the wrong Plex) are about the node, not
        # about where a database file sits, so they are never reworded as the same-host advice below.
        if local.state is Capability.AGENT_UNAVAILABLE:
            return local
        through_node = self._through_the_node(local)
        if through_node is not None:
            return through_node
        if local.details.get("lock_holder") is False:
            status = self._server.get_server_status()
            if status is None:
                return local
            # With a node the path is the one IT sees; this app sees no database at all.
            whose = "the Plex database node sees" if local.details.get("agent") else "this app sees"
            return CapabilityReport(
                Capability.NEEDS_LOCAL_DB,
                f"Plex is running, but not with the database file {whose} at {local.details['db_path']}. "
                f"{SAME_HOST_PATH_ADVICE}",
                {**local.details, "plex_pass": status.get("plex_pass"), "plex_version": status.get("version")},
            )
        if not local.ready:
            return local
        details = dict(local.details)
        status = self._server.get_server_status()
        plex_pass = None if status is None else status.get("plex_pass")
        details["plex_pass"] = plex_pass
        details["plex_version"] = None if status is None else status.get("version")
        if plex_pass is False:
            return CapabilityReport(
                Capability.NEEDS_PASS, "This Plex server has no Plex Pass, so Plex won't show any markers.", details
            )
        details["detection"] = {"intro": None, "credits": None}
        if plex_pass is not None and self._ui_details:  # unreachable: don't wait on a second connection for UI details
            try:
                details["detection"] = self._server.get_marker_detection_prefs()
            except Exception as exc:
                log_swallowed("DEBUG", "Plex {}: detection prefs unavailable: {!r}", self._config.name, exc, exc=exc)
        # A fresh deadline: the Plex calls above don't eat into the time allowed for the database lock.
        inside = self._db.db_checks(deadline=self._db_deadline())
        details.update(inside.details)
        if not inside.ready:
            return CapabilityReport(inside.state, inside.message, details)
        return CapabilityReport(Capability.READY, "Written into this Plex server's database", details)

    def _local_candidates(self, plex_path: str) -> list[str]:
        # Imported here, not at module level: the server layer pulls in the whole app, and the database half of
        # this module (``LocalPlexDb``) runs in the Plex database node's small image, which has none of it.
        from ...path_mapping import apply_path_mappings

        return apply_path_mappings(plex_path, list(self._config.path_mappings or [])) or [plex_path]

    def _sibling_decision(self, plex_file: str) -> dict[MarkerType, tuple[Marker, ...]] | None:
        # A multi-disk mapping yields several local candidates; only the one that exists has a decision.
        for local in self._local_candidates(plex_file):
            try:
                decided = self._sibling_markers(local)
            except Exception as exc:
                # markers.db's errors are ours, not Plex's: no capability state, so Plex's status isn't touched.
                raise PublishError(
                    f"Couldn't look up the markers decided for another version of this item: {exc}"
                ) from exc
            if decided is not None:
                return decided
        return None

    def _desired(
        self, parts: list[Part], markers: list[Marker], canonical_path: str, prior: list[Marker]
    ) -> list[Marker]:
        """The item's marker set: per type, the decision of the first version in Plex's order that has one.

        Plex serves one marker set per item, across all its versions. Which version's times are written -- the first
        holder's in ``(media_item_id, part id)`` order, a locked one's first, or what this app already left on the
        item -- is :func:`~.base.agreed_across_versions`'s rule; it isn't restated here. A version never decided
        (never checked, or its file gone from disk: ``markers_for_path`` has nothing for either) takes no part, so no
        write waits on it.

        Raises:
            PublishError: Stacked multi-part files.
            ItemNotFoundError: None of the item's versions is our file.
        """
        media_items = [p.media_item_id for p in parts]
        if len(set(media_items)) != len(media_items):
            raise PublishError("Plex item uses stacked multi-part files; markers for those are not supported")
        # Plex's optimized copies are transcodes we never decide: they share the item's markers but take no part in
        # choosing them.
        versions = [p for p in parts if not is_optimized_copy(p.proxy_type, p.file)]
        mine = [p for p in versions if canonical_path in self._local_candidates(p.file)]
        if not mine:
            # The markers were decided for a file this item doesn't hold: never write them onto another file.
            raise ItemNotFoundError(
                "This Plex item has no file matching this path (yet); check the server's path mappings"
            )
        key = min((p.media_item_id, p.id) for p in mine)
        # None = never decided. {} = decided with no markers.
        others = [((p.media_item_id, p.id), self._sibling_decision(p.file)) for p in versions if p not in mine]
        return self.project(agreed_across_versions(markers, key, others, prior, (MarkerType.INTRO, MarkerType.CREDITS)))

    def _local_files(self, version_files: tuple[str, ...]) -> tuple[str, ...]:
        """Every local candidate of every version file, sorted (see ``live_files``)."""
        return tuple(sorted({local for remote in version_files for local in self._local_candidates(remote)}))

    def write(
        self,
        item_id: str,
        markers: list[Marker],
        *,
        previous: list[Marker] | None,
        duration_ms: int | None,
        canonical_path: str,
        own_previous: list[Marker] | None = None,
        kept_types: frozenset[MarkerType] = frozenset(),
        limits: FileLimits | None = None,
    ) -> PublishResult:
        """Make this item show its desired marker set (``_desired``) in ``taggings`` and every part's ``extra_data``.

        What to write is decided here; the database work runs where the file is (``PlexDatabase``).

        Types of ours that are no longer desired are removed only where they still serve exactly ``previous``; Plex's
        own rows of those types stay. A desired type replaces whatever rows the item has of that type, except a type
        kept as Plex's own while the server is set to "Keep Plex's" (see ``types_to_keep``; never one whose every row of
        Plex's can't be right for the file's ``limits``) — a type the user locked is written even then, and reported in
        ``PublishResult.replaced_own``. Rows and keys that already serve the desired times stay, unless only their
        credits ``final`` flag is stale (see ``refresh_final_types``).

        Returns:
            What the write did; ours are the desired set now on the item, kept types left out.

        Raises:
            PublishError: Nothing was written (one transaction; see ``MarkerPublisher.write``).
        """
        keep_plex = self._live_settings().on_plex_redetect == "keep_plex"
        kept_before = frozenset(kept_types)
        # Until the item's rows are read, what was kept stays kept (or is released by the setting).
        unread = PublishResult(kept_types=kept_before if keep_plex else frozenset())
        wanted = self.project(markers)
        # previous=None: nothing on the item is provably ours, so nothing is removed.
        prior = self.project(previous) if previous is not None else []
        own_prior = self.project(own_previous or [])
        # A kept type is read again even with nothing to write: it is released once Plex has no rows of it.
        if not wanted and not prior and not own_prior and not unread.kept_types:
            return unread
        rating_key = numeric_rating_key(item_id)
        deadline = self._db_deadline()
        with _nothing_written_yet():
            # capability() is cached per job; these checks (lock probe included) guard every write on their own.
            raise_unless_ready(self._local_checks(deadline=deadline))
            item = self._db.read_item(rating_key, deadline=deadline)
            if not item.exists:
                raise ItemNotFoundError(f"Plex item {rating_key} not found in the database")
            if not item.parts:
                # Every version is deleted or in Plex's trash: nothing to show markers on until Plex finds a file again.
                raise ItemNotFoundError(
                    f"Plex has no live files for this item ({rating_key}): they're deleted or in Plex's trash"
                )
            item_files = files_of_versions(item.parts)
            # With no Plex connection or lock held: the sibling lookups take markers.db's lock.
            desired = self._desired(item.parts, wanted, canonical_path, prior)
        if not desired and not prior and not own_prior and not unread.kept_types:
            return replace(unread, item_files=item_files)
        calling = tuple(sorted(p.id for p in item.parts if canonical_path in self._local_candidates(p.file)))
        result = self._db.write_item(
            WriteRequest(
                rating_key=rating_key,
                parts=item.parts,
                wanted=desired,
                prior=prior,
                duration_ms=duration_ms,
                own_prior=own_prior,
                calling_part_ids=calling,
                kept_types=kept_before,
                keep_plex=keep_plex,
                limits=limits,
                siblings=self._sibling_states(item.siblings),
            ),
            deadline=deadline,
        )
        if result.replaced_stale:
            logger.info(
                "Plex {}: item {} showed Plex's own {}, detected for an earlier file at its path; replaced with this "
                "app's",
                self._config.name,
                rating_key,
                " and ".join(t.value for t in MarkerType if t in result.replaced_stale),
            )
        newly_kept = result.kept_types - kept_before
        if newly_kept:
            # The file's "Sent to" job log line says so.
            logger.debug(
                "Plex {}: item {} shows Plex's own {} instead of this app's; keeping them (Keep Plex's)",
                self._config.name,
                rating_key,
                " and ".join(t.value for t in MarkerType if t in newly_kept),
            )
        if result.replaced_own:
            logger.info(
                "Plex {}: item {} showed Plex's own {}; this server keeps Plex's, but they were locked or this file "
                "is set to use this app's markers, so they were replaced",
                self._config.name,
                rating_key,
                " and ".join(t.value for t in MarkerType if t in result.replaced_own),
            )
        if result.changed:
            # The file's "Sent to" job log line says so.
            logger.debug(
                "Plex {}: item {} now shows {} marker(s) of ours", self._config.name, rating_key, len(result.ours)
            )
        return PublishResult(
            ours=result.ours,
            changed=result.changed,
            kept_types=result.kept_types,
            replaced_own=result.replaced_own,
            replaced_stale=result.replaced_stale,
            item_files=item_files,
            siblings={str(s.rating_key): (s.ours, s.kept_types) for s in result.siblings},
        )

    def remove_server_markers(
        self, item_id: str, types: Iterable[MarkerType], *, previous: list[Marker]
    ) -> frozenset[MarkerType]:
        """Delete Plex's own rows of ``types`` from one item. Ours (rows serving ``previous``) and a type we hold a
        locked marker of are never touched; "Keep Plex's" doesn't stop it, since the user asked.

        Args:
            item_id: The Plex item's rating key.
            types: The marker types to remove Plex's own rows of.
            previous: What this app last left on that item; an empty list when it sent nothing.

        Returns:
            The types that had rows removed (empty when Plex had none that weren't ours).

        Raises:
            PublishError: Plex's database writes aren't confirmed (``NEEDS_CONFIRMATION``), the database isn't ready,
                or nothing was removed.
            ItemNotFoundError: Plex has no such item, or none of its files are live.
        """
        if not self._live_settings().db_write_confirmed_at:
            raise PublishError(
                "Plex's database writes aren't confirmed. Confirm them on the Servers page first.",
                state=Capability.NEEDS_CONFIRMATION,
            )
        rating_key = numeric_rating_key(item_id)
        deadline = self._db_deadline()
        report = self._db.file_checks(deadline=deadline)
        raise_unless_ready(self._another_plexs_node(report) or report)
        item = self._db.read_item(rating_key, deadline=deadline)
        if not item.exists:
            raise ItemNotFoundError(f"Plex item {rating_key} not found in the database")
        if not item.parts:
            raise ItemNotFoundError(
                f"Plex has no live files for this item ({rating_key}): they're deleted or in Plex's trash"
            )
        prior = self.project(previous)
        removed = self._db.remove_own_rows(
            RemoveOwnRequest(rating_key, item.parts, frozenset(types), prior), deadline=deadline
        )
        if removed:
            logger.info(
                "Plex {}: item {}: removed Plex's own {}",
                self._config.name,
                rating_key,
                " and ".join(t.value for t in MarkerType if t in removed),
            )
        return removed

    def _sibling_states(self, keys: tuple[int, ...]) -> tuple[SiblingState, ...]:
        """markers.db's records of the items sharing the written item's files (none for an item without one).

        Raises:
            PublishError: markers.db couldn't be read.
        """
        if self._item_record is None:
            return ()
        states = []
        for key in keys:
            try:
                record = self._item_record(str(key))
            except Exception as exc:
                # markers.db's errors are ours, not Plex's: no capability state, so Plex's status isn't touched.
                raise PublishError(f"Couldn't look up what this app left on Plex item {key}: {exc}") from exc
            if record is not None:
                states.append(SiblingState(key, self.project(record.markers), frozenset(record.kept_types)))
        return tuple(states)

    def types_not_made_for_file(self, item_id: str) -> frozenset[MarkerType] | None:
        """The types whose markers on this item were made for an earlier file at its path.

        See ``types_not_made_for_file`` for the rule.

        Read from Plex's database with the same lock proof and read-only connection as a write, locally or through the
        Plex database node, waiting at most :data:`STALE_READ_WAIT_S` for its locks, or this publisher's
        ``db_timeout_s`` when that is shorter (the Inspector's), and less once the job is cancelled
        (``cancellable_waits``).

        Args:
            item_id: Plex rating key.

        Returns:
            Those types; None when the database can't be read here.
        """
        item = self._glance(item_id, "which of its markers are stale")
        return item.stale_types if item is not None else None

    def items_sharing_files(self, item_id: str) -> tuple[str, ...]:
        """The other items holding exactly this item's files (``LocalPlexDb._sibling_items``): one write covers them.

        Args:
            item_id: Plex rating key.

        Returns:
            Their rating keys; empty when the database can't be read now (the write itself then reports what is wrong).
        """
        item = self._glance(item_id, "which other items hold its files")
        return tuple(str(key) for key in item.siblings) if item is not None else ()

    def _glance(self, item_id: str, asking: str) -> ItemRead | None:
        """One item for a question asked ahead of the work: the same lock proof and read-only connection as a write,
        waiting at most :data:`STALE_READ_WAIT_S` (or this publisher's shorter ``db_timeout_s``). None when the
        database can't be read in that time (logged with ``asking``)."""
        try:
            rating_key = numeric_rating_key(item_id)
            deadline = locks.monotonic() + min(STALE_READ_WAIT_S, self._db_timeout())
            if not self._local_checks(deadline=deadline, trust_recent=True).ready:
                return None
            return self._db.read_item(rating_key, deadline=deadline)
        except PublishError as exc:
            logger.debug("Plex {}: couldn't tell {} for item {}: {}", self._config.name, asking, item_id, exc)
            return None

    def shows(
        self,
        item_id: str,
        ours: list[Marker],
        *,
        kept_types: frozenset[MarkerType] = frozenset(),
        item_files: tuple[str, ...] | None = None,
    ) -> Shown | None:
        """Read the item's marker rows from Plex's database (the same lock proof and read-only connection as a write).

        Args:
            item_id: Plex rating key.
            ours: What this app last left on the item.
            kept_types: Types kept as Plex's own; one without any rows left is MISSING (ours may go back).
            item_files: The item's version files at the last write (``PublishResult.item_files``); a different set now
            is
                VERSIONS_CHANGED, whatever the rows show. None: not compared.

        Returns:
            How Plex's rows of our types compare with ``ours``: GONE when the database has no item with that rating
            key (deleted, or merged into another item); None when the database couldn't be read.
        """
        return self.shows_many([(item_id, list(ours), frozenset(kept_types), item_files)]).get(item_id)

    def item_missing(self, item_id: str) -> bool | None:
        """Whether Plex's database has no item with this rating key, read like ``shows`` (lock proof, read-only).

        Args:
            item_id: Plex rating key.

        Returns:
            True when there is no such item, False when there is, None when the database couldn't be read (or the id
            isn't a rating key).
        """
        try:
            rating_key = numeric_rating_key(item_id)
        except ItemNotFoundError:
            return None
        if not self._local_checks(deadline=self._db_deadline(), trust_recent=True).ready:
            return None
        try:
            return not self._db.item_exists(rating_key, deadline=self._db_deadline())
        except Exception as exc:
            log_swallowed("DEBUG", "Plex {}: couldn't look item {} up: {!r}", self._config.name, item_id, exc, exc=exc)
            return None

    def sibling_kept_types(self, item_id: str) -> frozenset[MarkerType]:
        """The kept types recorded for the other episodes of the item's file, at its last ``shows_many`` read.

        Args:
            item_id: Plex rating key.

        Returns:
            Their union; empty when the item wasn't read, showed less than ours, or shares its file with no item.
        """
        return self._sibling_kept.get(item_id, frozenset())

    def live_files(self, item_id: str) -> tuple[str, ...]:
        """The item's versions (optimized copies left out) at its last ``shows_many`` read, mapped to local paths.

        Args:
            item_id: Plex rating key.

        Returns:
            Every local candidate of every version's part file, sorted; empty when the item wasn't read or is gone.
        """
        return self._live_files.get(item_id, ())

    def shows_many(
        self, items: list[ReadBackItem], *, cancel_check: Callable[[], bool] | None = None
    ) -> dict[str, Shown | None]:
        """``shows`` for many items with a single read-back's lock footprint.

        The settings, database files and lock are checked once, then each item has its own read-only connection (the
        schema checked on the first), the lock free for a moment between them.

        Args:
            items: ``(item_id, ours, kept_types, item_files)`` per item.
            cancel_check: True once the job is cancelled; checked before each item.

        Returns:
            Per item id read: how its rows compare. None for an id that isn't a Plex rating key and for an item whose
            read failed (a row this code can't read, SQLite busy). Once the database can't be shared or read at all
            (not local, Plex stopped, schema changed, the lock busy past its deadline) the next
            ``UNREADABLE_IN_A_ROW`` items are None and the rest are left out, so ``stopped_unreadable`` tells the
            caller. An id that isn't a rating key is answered before the read starts, so a cancelled call still
            reports it.
        """
        out: dict[str, Shown | None] = {}
        self._live_files = {}
        self._sibling_kept = {}
        if not items:
            return out
        local = self._local_checks(deadline=self._db_deadline(), trust_recent=True)
        if not local.ready:
            logger.debug("Plex {}: couldn't read {} item(s) back: {}", self._config.name, len(items), local.state.value)
            return {item_id: None for item_id, *_ in items[:UNREADABLE_IN_A_ROW]}
        asked: list[str] = []
        asks: list[ShownAsk] = []
        for item_id, ours, kept_types, item_files in items:
            try:
                rating_key = numeric_rating_key(item_id)
            except ItemNotFoundError:
                out[item_id] = None
                continue
            asked.append(item_id)
            asks.append(ShownAsk(rating_key, self.project(ours), frozenset(kept_types), item_files))
        batch = self._db.shown_many(asks, timeout_s=self._db_timeout(), cancel_check=cancel_check)
        for item_id, answer in zip(asked, batch.answers, strict=False):
            out[item_id] = answer.shown
            if answer.shown is not None:
                # Only a read that happened records the item's files: an id asked twice, whose second read failed,
                # keeps what the first one found (``live_files``).
                self._live_files[item_id] = self._local_files(answer.version_files)
        if batch.unreadable:
            unread = asked[len(batch.answers) :]
            out.update({item_id: None for item_id in unread[:UNREADABLE_IN_A_ROW]})
        siblings = {
            item_id: answer.siblings
            for item_id, answer in zip(asked, batch.answers, strict=False)
            if answer.shown is Shown.OURS and answer.siblings
        }
        if siblings and self._item_record is not None:
            out.update(self._shown_by_siblings(siblings, self._item_record, cancel_check))
        return out

    def _shown_by_siblings(
        self,
        siblings: dict[str, tuple[int, ...]],
        item_record: Callable[[str], ItemRecord | None],
        cancel_check: Callable[[], bool] | None,
    ) -> dict[str, Shown]:
        """For items showing ours: the first item sharing their files that doesn't show its own record.

        A write gives every one of them the file's markers, so one of them showing less is the item needing a write,
        and one this app has no record of has never been written (an episode a write from before siblings left out).
        A sibling whose record or read fails says nothing. Their kept types are kept for ``sibling_kept_types``.
        """
        out: dict[str, Shown] = {}
        asks: list[ShownAsk] = []
        owners: list[str] = []
        for item_id, keys in siblings.items():
            for key in keys:
                try:
                    record = item_record(str(key))
                except Exception as exc:
                    log_swallowed(
                        "DEBUG", "Plex {}: couldn't look item {} up: {!r}", self._config.name, key, exc, exc=exc
                    )
                    continue
                if record is None:
                    out.setdefault(item_id, Shown.MISSING)
                    continue
                if record.kept_types:
                    self._sibling_kept[item_id] = self._sibling_kept.get(item_id, frozenset()) | record.kept_types
                asks.append(
                    ShownAsk(key, self.project(record.markers), frozenset(record.kept_types), record.item_files)
                )
                owners.append(item_id)
        if asks:
            batch = self._db.shown_many(asks, timeout_s=self._db_timeout(), cancel_check=cancel_check)
            for item_id, answer in zip(owners, batch.answers, strict=False):
                if answer.shown is not None and answer.shown is not Shown.OURS:
                    out.setdefault(item_id, answer.shown)
        return out
