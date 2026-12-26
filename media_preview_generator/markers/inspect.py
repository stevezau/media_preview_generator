"""Payloads for the server Edit tab (Intro & Credits status) and the Inspector's Intro & Credits tab (one file, or the
Season view of its season). No Flask here."""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import os
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from typing import Any, cast

from loguru import logger

from ..filesystem import is_network_filesystem
from ..marker_types import (
    EOF_CLAMP_MS,
    MAX_CREDITS_SPANS,
    SEASON_AUDIO_SOURCES,
    SERVER_SOURCES,
    STALE_SERVER_MARKERS_DETAIL,
    Candidate,
    Marker,
    MarkerType,
    resolve_end_ms,
)
from ..plex_db.codec import shown_by_plex
from ..plex_db.errors import Capability
from ..servers.base import PHOTO_LIBRARY_KIND, ServerConfig, ServerType
from ..servers.ownership import OwnershipMatch
from ..servers.path_mapping import apply_path_mappings
from ..utils import log_swallowed
from . import share
from .audio.season_files import season_group, season_size, season_videos
from .decide import SAME_EDGE_MS
from .decide_agreement import marker_agreement
from .decide_model import DecisionStatus
from .decide_refine import shortened_by
from .decide_sources import CHAPTER_OVER_STORY_DETAIL
from .decision_rules import Rule
from .external_ids import ids_from_path, season_label
from .job_log import show_name
from .outcomes import is_kept_own, kept_note, kept_own_reason, lock_overrides_note, with_kept_note, with_sentence
from .ownership import allowed_matches, owning_servers
from .publishers.base import SERVER_MARKERS_OFF, versions_agree
from .publishers.emby import credits_note, native_credits_supported
from .publishers.factory import publisher_for
from .settings import ServerMarkersSettings, get_global_settings, is_sports_library, load_server
from .sources.server_markers import SAME_CUT_MS, read_server_markers
from .store import MarkerStore
from .store_rows import DecisionRow, EvidenceRow, FileRecord, PublishStateRow
from .versions import AnswerVersion, answer_versions

# The marker types each server can show at all. The editor refuses a type no enabled owner is in this table for
# (Plex and Emby take no recap or preview); an Emby credits *end* is not covered here -- it is accepted and
# published start-only with ``publishers.emby.CREDITS_BEFORE_END_NOTE``, which is a per-field note, not a type.
CAN_SHOW: dict[ServerType, tuple[str, ...]] = {
    ServerType.PLEX: ("intro", "credits"),
    ServerType.JELLYFIN: ("intro", "credits", "recap", "preview"),
    ServerType.EMBY: ("intro", "credits"),
}
# A ready Plex whose Plex Pass check didn't answer: jobs wait (and retry) instead of writing.
PLEX_PASS_UNCHECKED_WARNING = "Can't reach Plex to confirm Plex Pass, so markers wait until Plex answers"
VERSIONS_DISAGREE_REASON = "versions don't agree yet"
LIBRARY_OFF_REASON = "This library isn't selected for Intro & Credits on this server"
# Servers report "credits to the end" differently (Plex leaves out the end of final credits, Emby has no end at all),
# and a file's runtime can differ slightly between servers, so shown times are compared within a second and an end
# within ``EOF_CLAMP_MS`` of the file's end counts as the end.
_SAME_TOLERANCE_MS = 1_000
CAPABILITY_TTL_S = 60.0
# Problems (plugin missing, server restarting after a plugin install) usually clear up soon.
NOT_READY_TTL_S = 5.0
# The longest a UI capability check waits for Plex's SQLite locks, per check. ``plex_db.locks.BUSY_TIMEOUT_S`` (120 s)
# is a job's budget and ``capability()`` spends it twice, so an unhealthy Plex would cost a Servers-page load minutes,
# and through a Plex database node that accepts but never answers the same again. A job keeps the full wait; a page
# must answer.
UI_DB_WAIT_S = 5.0
# How long a page load waits for Plex's database to say which of its markers were made for an earlier file. Only a
# label hangs on the answer, so a busy database or a slow Plex database node costs the page this much at most and the
# markers are shown without it.
UI_STALE_WAIT_S = 2.0
# Where that read runs. Its own deadline bounds only the database's lock waits; through the Plex database node each of
# its two requests also gets a connect and an answer allowance, so the page waits on the future instead, and a read
# that outlives the page finishes (or gives up) here. Two threads: at most two slow reads are ever in hand.
_STALE_CHECKS = ThreadPoolExecutor(max_workers=2, thread_name_prefix="inspector-stale")
# How long a caller waits for a check already in flight before it is served the answer that check is refreshing.
# Without it the readiness probes of 8 gunicorn threads queue behind one slow server.
CACHE_LOCK_WAIT_S = 1.0
# Not a publisher Capability: the check itself failed, so nothing is known about the server.
CAPABILITY_UNKNOWN = "unknown"
_MISSING = object()


class CapabilityCache:
    """Capability answers per server: ready ones reused for ``ttl_s``, any other state (or a ready one with a warning)
    for ``not_ready_ttl_s``.

    The Edit tab, the Servers page's readiness card and the Inspector all ask on every load, so a check here is
    bounded twice over: ``_checked_as_if_on`` gives Plex ``UI_DB_WAIT_S`` rather than a job's lock budget, and a
    caller that finds a check already running waits only ``lock_wait_s`` for it before being served the answer that
    check is refreshing. Only a server never checked at all has to wait for the check itself. An entry
    only counts while the server's config is unchanged, so a saved server (switch, libraries, database folder, URL,
    credentials) is checked again at once; there is no settings-saved hook to clear it. A plugin install or uninstall
    isn't a config change, so those routes call ``forget``.
    """

    def __init__(
        self,
        ttl_s: float = CAPABILITY_TTL_S,
        clock: Callable[[], float] = time.monotonic,
        not_ready_ttl_s: float = NOT_READY_TTL_S,
        lock_wait_s: float = CACHE_LOCK_WAIT_S,
    ) -> None:
        """Create an empty cache.

        Args:
            ttl_s: How long a ready answer is reused.
            clock: Monotonic seconds (tests inject a fake clock).
            not_ready_ttl_s: How long any other answer is reused.
            lock_wait_s: How long to wait for a check already running for the same server before serving the
                answer it is refreshing instead.
        """
        self.ttl_s = ttl_s
        self.not_ready_ttl_s = not_ready_ttl_s
        self.lock_wait_s = lock_wait_s
        self._clock = clock
        self._guard = threading.Lock()
        self._entries: dict[tuple[str, str], tuple[float, str, Any]] = {}
        self._locks: dict[tuple[str, str], threading.Lock] = {}
        # How often each server's answers were forgotten, and every answer cleared: a check that began before one of
        # those (against a node's old address, say) answers for what was forgotten, so it isn't stored.
        self._forgets: dict[str, int] = {}
        self._clears = 0

    def get(self, config: ServerConfig, variant: str, compute: Callable[[], Any]) -> Any:
        """The cached answer for ``config``'s server, computing it at most once at a time per server.

        Args:
            config: The server's config (its id is the key; the whole config must match).
            variant: ``status`` (checked as if on) or ``inspector`` (stored settings): different answers.
            compute: Produces the answer on a miss.

        Returns:
            A copy of the answer — the stored one, even when it is past its TTL, rather than queueing behind a
            check another thread is already running for this server.
        """
        key = (config.id, variant)
        fingerprint = _config_fingerprint(config)
        with self._guard:
            lock = self._locks.setdefault(key, threading.Lock())
        if not lock.acquire(timeout=self.lock_wait_s):
            stale = self._stored(key, fingerprint)
            if stale is not _MISSING:
                return stale
            lock.acquire()  # never checked, so there is nothing to serve: this caller has to wait for the check
        try:
            with self._guard:
                entry = self._entries.get(key)
                saved_since = entry is not None and entry[1] != fingerprint
                if saved_since:
                    del self._entries[key]
            if entry is not None and not saved_since and self._clock() - entry[0] < self._ttl_for(entry[2]):
                return copy.deepcopy(entry[2])
            try:
                with self._guard:
                    began = (self._clears, self._forgets.get(config.id, 0))
                value = compute()
                with self._guard:
                    if began == (self._clears, self._forgets.get(config.id, 0)):
                        self._entries[key] = (self._clock(), fingerprint, value)
            finally:
                if saved_since:
                    # The lock goes with the evicted answer; a thread already waiting on it still finds the new one.
                    with self._guard:
                        if self._locks.get(key) is lock:
                            del self._locks[key]
            return copy.deepcopy(value)
        finally:
            lock.release()

    def _stored(self, key: tuple[str, str], fingerprint: str) -> Any:
        """This server's stored answer whatever its age, or ``_MISSING``.

        A saved server is deliberately not served from here: its answer describes settings the user has since
        changed, which is exactly the case the fingerprint exists to catch.
        """
        with self._guard:
            entry = self._entries.get(key)
        if entry is None or entry[1] != fingerprint:
            return _MISSING
        return copy.deepcopy(entry[2])

    def _ttl_for(self, answer: Any) -> float:
        # The status tab caches a capability dict, the Inspector just the state.
        if isinstance(answer, dict):
            ready = answer.get("state") == Capability.READY.value and not answer.get("warning")
        else:
            ready = answer == Capability.READY.value
        return self.ttl_s if ready else self.not_ready_ttl_s

    def forget(self, server_id: str) -> None:
        """Forget one server's answers (both variants), and what a check of it still running finds, so its next load
        checks it again.

        Args:
            server_id: The server's id.
        """
        with self._guard:
            for key in [k for k in self._entries if k[0] == server_id]:
                del self._entries[key]
            self._forgets[server_id] = self._forgets.get(server_id, 0) + 1

    def clear(self) -> None:
        """Forget every answer and its lock."""
        with self._guard:
            self._entries.clear()
            self._locks.clear()
            self._forgets.clear()
            self._clears += 1


def _config_fingerprint(config: ServerConfig) -> str:
    raw = json.dumps(dataclasses.asdict(config), sort_keys=True, default=str)
    return hashlib.sha1(raw.encode(), usedforsecurity=False).hexdigest()


_CAPABILITY_CACHE = CapabilityCache()


def clear_capability_cache() -> None:
    """Forget cached capability answers (tests, or after a change the config doesn't show)."""
    _CAPABILITY_CACHE.clear()


def forget_capability(server_id: str) -> None:
    """Forget one server's cached capability answers, after a change its config doesn't show (plugin install).

    Args:
        server_id: The server's id.
    """
    _CAPABILITY_CACHE.forget(server_id)


def forget_node_capability(node_id: str) -> None:
    """Forget the cached answers of every Plex server whose Plex database node is ``node_id``.

    A server's config names only the node; the node's address, key and switch live in the nodes list, so a change
    there doesn't change the server's fingerprint and its old node's answer would be served for up to a minute.

    Args:
        node_id: The node whose address, key or switch changed.
    """
    from ..nodes.settings import server_agent
    from ..web.settings_manager import get_settings_manager

    for entry in get_settings_manager().get("media_servers") or []:
        agent = server_agent(entry)
        if agent is not None and agent.get("node_id") == node_id and entry.get("id"):
            _CAPABILITY_CACHE.forget(str(entry["id"]))


def _marker_dict(marker: Any) -> dict:
    return {"type": marker.type.value, "start_ms": marker.start_ms, "end_ms": marker.end_ms}


def _settings_block(config: ServerConfig, settings: ServerMarkersSettings) -> dict:
    block: dict[str, Any] = {
        "enabled": settings.enabled,
        "library_ids": list(settings.library_ids) if settings.library_ids is not None else None,
    }
    if config.type is ServerType.PLEX:
        block["plex"] = {
            "db_write_confirmed_at": settings.db_write_confirmed_at,
            "on_plex_redetect": settings.on_plex_redetect,
            # The node's key is never in a response: only whether its node has one (``has_token``).
            "agent": {
                "enabled": settings.agent_enabled,
                "node_id": settings.agent_node_id,
                "node_name": settings.agent_node_name,
                "url": settings.agent_url,
                "has_token": bool(settings.agent_token),
            },
        }
    if config.type is ServerType.EMBY:
        block["emby"] = {"on_emby_redetect": settings.on_emby_redetect}
    return block


def _capability(state: Capability | str, message: str, details: dict | None = None, warning: str = "") -> dict:
    return {
        "state": state.value if isinstance(state, Capability) else state,
        "message": message,
        "details": details or {},
        "warning": warning,
    }


def _plex_status(server: Any) -> dict:
    try:
        status = server.get_server_status()
    except Exception as exc:
        log_swallowed("DEBUG", "Plex status for the Intro & Credits tab failed: {!r}", exc, exc=exc)
        status = None
    status = status or {}
    return {"plex_pass": status.get("plex_pass"), "plex_version": status.get("version")}


def _preview_capability(server: Any, config: ServerConfig, settings: ServerMarkersSettings) -> dict:
    if not config.enabled:
        # A server turned off on the Servers page is never contacted.
        return _capability(Capability.DISABLED, "This server is turned off on the Servers page")
    if server is None:
        return _capability(Capability.MISCONFIGURED, "Couldn't set up a connection to this server; check its settings")
    try:
        return _CAPABILITY_CACHE.get(config, "status", lambda: _checked_as_if_on(server, config, settings))
    except Exception as exc:
        # Not cached: the next load checks again.
        log_swallowed("WARNING", "Couldn't check whether {} can receive markers: {!r}", config.name, exc, exc=exc)
        return _capability(CAPABILITY_UNKNOWN, f"Couldn't check this server ({type(exc).__name__})")


def _checked_as_if_on(server: Any, config: ServerConfig, settings: ServerMarkersSettings) -> dict:
    # Checked as if on, so the tab can show Plex Pass, the database or the plugin before the switch is turned on.
    preview = dataclasses.replace(
        settings, enabled=True, db_write_confirmed_at=settings.db_write_confirmed_at or "preview"
    )
    # A page load, not a job: Plex's locks get ``UI_DB_WAIT_S``, not a job's budget spent twice over. ``ui_details``
    # stays on — Plex's own detection settings are one HTTP request, and both this tab and the Setup Health card's
    # "Plex's own detection can replace your markers" row are built from them.
    publisher = publisher_for(server, config, settings=preview, db_timeout_s=UI_DB_WAIT_S)
    report = publisher.capability()
    details = dict(report.details)
    warning = ""
    if config.type is ServerType.PLEX:
        if "plex_version" not in details:
            details.update(_plex_status(server))
        if report.state is Capability.NEEDS_LOCAL_DB:
            # Tells the tab a network share from a disk this app doesn't recognise as local.
            details["network_filesystem"] = is_network_filesystem(details.get("fs_type"))
        if report.ready and details.get("plex_pass") is None:
            warning = PLEX_PASS_UNCHECKED_WARNING
    # Not asked of an Emby that can't be reached or rejects the credentials: the read would only fail, and slowly.
    emby_answers = report.state is not Capability.UNREACHABLE and not details.get("credentials_rejected")
    if config.type is ServerType.EMBY and emby_answers:
        registered = _emby_intro_skip_registered(server, config)
        if registered is not None:
            details["intro_skip_registered"] = registered
    return _capability(report.state, report.message, details, warning)


def _emby_intro_skip_registered(server: Any, config: ServerConfig) -> bool | None:
    # Only a note on the tab: a failed read shows nothing and never fails the status.
    try:
        registered = server.intro_skip_registered()
    except Exception as exc:
        log_swallowed("DEBUG", "Couldn't read {}'s Emby Premiere registration: {!r}", config.name, exc, exc=exc)
        return None
    return registered if isinstance(registered, bool) else None


def server_status_payload(server: Any, config: ServerConfig) -> dict:
    """Status block for one server's Intro & Credits tab.

    Args:
        server: Live client for ``config`` (None when the registry couldn't build one).
        config: The server's config.

    Returns:
        ``server_id``, ``server_type``, ``enabled``, ``settings`` (as the app reads them), ``capability`` (checked as
        if Intro & Credits were on; state ``unknown`` when the check itself failed; ``warning`` set when a ready server
        still won't be written, i.e. Plex Pass couldn't be checked), ``can_show`` and every library with its default
        selection.

    Raises:
        Exception: Only when the stored settings or libraries can't be read; a failing capability check doesn't.
    """
    settings = load_server(config.markers, config.type.value)
    return {
        "server_id": config.id,
        "server_type": config.type.value,
        "enabled": settings.enabled,
        "settings": _settings_block(config, settings),
        "capability": _preview_capability(server, config, settings),
        "can_show": list(CAN_SHOW.get(config.type, ())),
        "libraries": [
            {
                "id": lib.id,
                "name": lib.name,
                "kind": lib.kind,
                "default_selected": lib.kind != PHOTO_LIBRARY_KIND and not is_sports_library(lib.name, lib.kind),
            }
            for lib in config.libraries
        ],
    }


VERSION_NOT_HERE = "This version's file isn't on this disk"
VERSION_GONE = "This version isn't on the server any more"


class VersionNotHereError(LookupError):
    """The version asked for can't be opened: the server no longer has it, or its file isn't on this app's disk."""


def _same_item(version_id: str, item_id: str) -> bool:
    # Jellyfin's primary source id is the item's id, sometimes written with dashes.
    def plain(value: str) -> str:
        return str(value).replace("-", "").lower()

    return plain(version_id) == plain(item_id)


def resolve_local_path(server: Any, config: ServerConfig, item_id: str, version_file: str | None = None) -> str | None:
    """Local path of a server item's version: the first path-mapped candidate of its file that is a file on disk.

    The version is the one whose file ``version_file`` names (the Preview Inspector's search row, needed for Plex,
    where every version shares the item's id), else the one whose own id is ``item_id`` (a Jellyfin version, or an Emby
    item, whose media sources list its other versions too), else the item's only version. Another version is never
    opened in its place. Only a Plex item with several versions asked for without ``version_file`` opens the first
    version that is on this disk.

    Args:
        server: Live client for ``config``.
        config: The server's config (its ``path_mappings``).
        item_id: The server's item id.
        version_file: The version's file as the search row gave it (the server's path, or its first mapped local
            path). When it names none of the item's versions, the id decides; if the id can't (a Plex item's versions
            share it), the version clicked is gone.

    Returns:
        The local file path, or None when the server doesn't know the item, or no version was asked for and none of
        the item's files is here.

    Raises:
        VersionNotHereError: The version asked for (or the item's only version) has no file on this disk
            (``VERSION_NOT_HERE``), or neither ``version_file`` nor ``item_id`` names one of an item's several versions
            (``VERSION_GONE``).
    """
    try:
        versions = [(vid, remote) for vid, remote in server.resolve_item_to_remote_paths(item_id) or [] if remote]
    except Exception as exc:
        log_swallowed("DEBUG", "Item {} lookup on {} failed: {!r}", item_id, config.name, exc, exc=exc)
        return None
    mappings = list(config.path_mappings or [])

    def local_files(remote: str) -> list[str]:
        # apply_path_mappings reads both the current remote_prefix and the legacy plex_prefix mapping keys.
        return apply_path_mappings(remote, mappings)

    asked = [v for v in versions if version_file and version_file in (v[1], *local_files(v[1]))]
    if not asked:
        own = [v for v in versions if _same_item(v[0], item_id)]
        if own and len(own) < len(versions):
            asked = own
        elif len(versions) == 1:
            asked = versions
        elif versions and (version_file or not own):
            raise VersionNotHereError(VERSION_GONE)
    for _version_id, remote in asked or versions:
        for candidate in local_files(remote):
            if os.path.isfile(candidate):
                return candidate
    if asked:
        raise VersionNotHereError(VERSION_NOT_HERE)
    return None


def _owners(canonical_path: str, registry: Any) -> Iterator[tuple[ServerConfig, Any, list[OwnershipMatch]]]:
    # The pipeline's owners: every covering library whatever its preview opt-in, excluded paths left out.
    yield from owning_servers(canonical_path, registry)


def _off_reason(cfg: ServerConfig, settings: ServerMarkersSettings, matches: list[OwnershipMatch]) -> str:
    if not settings.enabled:
        return SERVER_MARKERS_OFF
    # The library rule marker_matches applies, on the matches already found.
    return "" if allowed_matches(cfg, matches) else LIBRARY_OFF_REASON


def _capability_state(server: Any, cfg: ServerConfig) -> str:
    try:
        return _CAPABILITY_CACHE.get(cfg, "inspector", lambda: _checked_state(server, cfg))
    except Exception as exc:
        log_swallowed("WARNING", "Couldn't check whether {} can receive markers: {!r}", cfg.name, exc, exc=exc)
        return CAPABILITY_UNKNOWN


def _checked_state(server: Any, cfg: ServerConfig) -> str:
    # Only the state is shown: Plex's own detection settings (one more Plex request) are the Edit tab's. Bounded like
    # the Edit tab's check — this too is a page load, not a job.
    return publisher_for(server, cfg, ui_details=False, db_timeout_s=UI_DB_WAIT_S).capability().state.value


def _item_id(
    server: Any, cfg: ServerConfig, canonical_path: str, known: str | None, matches: list[OwnershipMatch]
) -> str | None:
    if known:
        return known
    try:
        # The libraries holding the file, as the pipeline looks it up (Plex otherwise searches preview libraries only).
        return server.resolve_remote_path_to_item_id(canonical_path, library_ids=[m.library_id for m in matches])
    except Exception as exc:
        log_swallowed("DEBUG", "Item id lookup on {} failed for {}: {!r}", cfg.name, canonical_path, exc, exc=exc)
        return None


def _current(server: Any, cfg: ServerConfig, item_id: str | None, can_show: tuple[str, ...]) -> list[dict] | None:
    if not item_id:
        return None
    try:
        # What clients see now, ours included (for Jellyfin too): the Inspector shows the server's real state.
        found = read_server_markers(server, cfg, item_id, include_ours=True)
    except Exception as exc:
        log_swallowed("DEBUG", "Reading markers on {} failed for item {}: {!r}", cfg.name, item_id, exc, exc=exc)
        return None
    if found is None:
        return None
    return [_marker_dict(c) for c in found if c.type.value in can_show]


def _server_duration(server: Any, cfg: ServerConfig, item_id: str | None) -> int | None:
    """The item's length as the server has it: the timeline's scale for a file whose own length isn't stored yet.

    Plex lists every part of every version of an item; one whose parts are different cuts (more than ``SAME_CUT_MS``
    apart) can't say which is this file's, so it gives None. Emby and Jellyfin keep each version as its own item.
    """
    if not item_id:
        return None
    try:
        if cfg.type is ServerType.PLEX:
            known = [d for d in server.get_part_durations(item_id) or [] if isinstance(d, int) and d > 0]
            if not known or max(known) - min(known) > SAME_CUT_MS:
                return None
            return max(known)
        runtime = server.get_runtime_ms(item_id)
    except Exception as exc:
        log_swallowed("DEBUG", "Reading the length of item {} on {} failed: {!r}", item_id, cfg.name, exc, exc=exc)
        return None
    return runtime if isinstance(runtime, int) and runtime > 0 else None


def _stale_types(server: Any, cfg: ServerConfig, item_id: str) -> frozenset[MarkerType]:
    """The types whose Plex markers were made for an earlier file at this path, by the pipeline's rule
    (``types_not_made_for_file``): read-only from Plex's database, and the page waits at most ``UI_STALE_WAIT_S``.

    Empty whenever Plex can't tell in time or the check fails: the markers are then shown without the label.
    """
    future = _STALE_CHECKS.submit(_read_stale_types, server, cfg, item_id)
    try:
        return future.result(timeout=UI_STALE_WAIT_S)
    except FutureTimeoutError:
        # Still queued behind slower reads: it never starts.
        future.cancel()
        logger.debug("{} didn't say in time which markers were made for an earlier file", cfg.name)
        return frozenset()


def _read_stale_types(server: Any, cfg: ServerConfig, item_id: str) -> frozenset[MarkerType]:
    try:
        # Its lock waits end with the page's wait, so a busy database frees this thread as soon as the page gives up.
        publisher = publisher_for(server, cfg, ui_details=False, db_timeout_s=UI_STALE_WAIT_S)
        stale = publisher.types_not_made_for_file(item_id)
    except Exception as exc:
        log_swallowed(
            "DEBUG", "Couldn't ask {} which markers were made for an earlier file: {!r}", cfg.name, exc, exc=exc
        )
        return frozenset()
    return stale if isinstance(stale, frozenset) else frozenset()


def _labelled(
    current: list[dict] | None, ours: tuple[Marker, ...], duration_ms: int, server_type: ServerType
) -> list[dict] | None:
    """``current`` with ``ours`` on each marker (one this app sent there, by its record of the item, within the plan's
    second) and ``stale`` False until the Plex check says otherwise."""
    if current is None:
        return None
    mine = [_marker_dict(m) for m in ours]
    return [
        {**shown, "ours": any(_same([shown], [m], duration_ms, server_type) for m in mine), "stale": False}
        for shown in current
    ]


def _version_count(server: Any, cfg: ServerConfig, item_id: str | None) -> int | None:
    """How many versions a Plex item has (Plex shows one marker set for all of them); None when not known."""
    if cfg.type is not ServerType.PLEX or not item_id:
        return None
    try:
        return server.get_version_count(item_id)
    except Exception as exc:
        log_swallowed("DEBUG", "Reading the versions of item {} on {} failed: {!r}", item_id, cfg.name, exc, exc=exc)
        return None


def _same_end(shown_end: int | None, wanted_end: int, duration_ms: int, server_type: ServerType) -> bool:
    """Whether a shown end is the wanted one. ``duration_ms`` is 0 when the file's length isn't known."""
    end_of_file_from = duration_ms - EOF_CLAMP_MS
    if shown_end is None:
        # Plex leaves out the end of credits that run to the end, so without the file's length the wanted end is taken
        # as that; Emby's markers never have an end to compare.
        return server_type is ServerType.EMBY or wanted_end >= end_of_file_from
    if duration_ms > 0 and min(shown_end, wanted_end) >= end_of_file_from:
        return True
    return abs(shown_end - wanted_end) <= _SAME_TOLERANCE_MS


def _same(current: list[dict], wanted: list[dict], duration_ms: int, server_type: ServerType) -> bool:
    if len(current) != len(wanted):
        return False

    def order(x: dict) -> tuple[str, int]:
        return x["type"], x["start_ms"]

    for c, w in zip(sorted(current, key=order), sorted(wanted, key=order), strict=True):
        if c["type"] != w["type"] or abs(c["start_ms"] - w["start_ms"]) > _SAME_TOLERANCE_MS:
            return False
        if not _same_end(c["end_ms"], w["end_ms"], duration_ms, server_type):
            return False
    return True


def _matching(shown: list[dict], expected: list[dict], duration_ms: int, server_type: ServerType) -> list[dict] | None:
    """The shown markers that match ``expected`` one for one; None when one of ``expected`` isn't shown."""
    pool = list(shown)
    matched = []
    for want in expected:
        found = next((c for c in pool if _same([c], [want], duration_ms, server_type)), None)
        if found is None:
            return None
        pool.remove(found)
        matched.append(found)
    return matched


def _kept_on_server(
    current: list[dict],
    wanted: list[Marker],
    ours: tuple[Marker, ...],
    recorded: frozenset[MarkerType],
    duration_ms: int,
    server_type: ServerType,
) -> frozenset[MarkerType]:
    """The types a server set to keep its own markers ("Keep Plex's", "Keep Emby's") leaves as its own on the next run.

    Kept on an earlier run, or a decided (or recorded) type the server shows markers of that are neither what we'd
    write nor what we left there, while the server still shows markers of the type (``plex_db.plan.types_to_keep``;
    Emby's plugin leaves such a type alone). A recorded type no longer decided whose markers aren't ours is left
    alone by the job, so it is left out here too.

    Locks are not read here, as in ``plex_db.plan.types_to_keep``: this answers only what the **setting** would keep,
    and ``_plan`` takes the locked types back out and says so instead.
    """
    kept = set()
    for mtype in MarkerType:
        now = [c for c in current if c["type"] == mtype.value]
        if not now:
            continue
        want = [_marker_dict(m) for m in wanted if m.type is mtype]
        mine = [_marker_dict(m) for m in ours if m.type is mtype]
        # _same never matches an empty list against shown markers.
        shows_decision = _same(now, want, duration_ms, server_type)
        provably_ours = shows_decision or _same(now, mine, duration_ms, server_type)
        # Plex keeps a kept type whatever it shows. Emby's plugin writes ours back for a kept type once a refresh has
        # deleted Emby's rows: rows showing the decision are ours again, and the job records them so.
        recorded_kept = mtype in recorded and not (server_type is ServerType.EMBY and shows_decision)
        if recorded_kept or ((want or mine) and not provably_ours):
            kept.add(mtype)
    return frozenset(kept)


def _expected(
    server_type: ServerType,
    wanted: list[Marker],
    ours: tuple[Marker, ...],
    duration_ms: int,
    *,
    other_versions: bool = False,
) -> list[dict]:
    """What the server should show once published, per type.

    Mirrors :func:`~.publishers.base.agreed_across_versions`, which is the rule that decides it: per type, the version
    with the lowest ``media_item_id`` that holds a marker of it decides the item, except that a version whose marker
    the user locked wins over an unlocked one. The Plex publisher keeps (and writes back) what is already ours on an
    item with ``other_versions`` when it agrees with the winner within its version tolerance, **except for a locked
    type**, whose own times are written however close they are. A one-version item shows what was decided. An item
    whose versions couldn't be counted is read as one version: "will replace" where the publisher may keep is the
    safe way round.

    This never reads sibling versions, so every part of the publisher's rule that depends on them can differ. It
    reads this file as the winner; where an earlier or locked sibling wins instead, the publisher writes that
    sibling's times and this reads "will replace" or "up to date" for this file's own. The locked exception ending
    when the item shows a locked version's exact times reads as "will replace" where the publisher keeps what the
    item shows: the safe way round.
    """
    expected: list[dict[str, Any]] = []
    for mtype in dict.fromkeys(m.type for m in wanted):
        want = [m for m in wanted if m.type is mtype]
        if server_type is ServerType.EMBY and mtype is MarkerType.CREDITS:
            # Emby keeps one credits span per item: the first.
            want = sorted(want, key=lambda m: m.start_ms)[:1]
        kept = [m for m in ours if m.type is mtype]
        locked = any(m.locked for m in want)
        if server_type is ServerType.PLEX and other_versions and not locked and kept and versions_agree(kept, want):
            expected.extend(_marker_dict(m) for m in kept)
        else:
            expected.extend(_marker_dict(m) for m in want)
    return expected


def _plan(
    *,
    server_type: ServerType,
    off_reason: str,
    wanted: list[Marker],
    ours: tuple[Marker, ...],
    current: list[dict] | None,
    waiting_on_versions: bool,
    duration_ms: int,
    keep_own: bool = False,
    recorded_kept: frozenset[MarkerType] = frozenset(),
    kept_own: frozenset[MarkerType] = frozenset(),
    other_versions: bool = False,
    native_credits: bool = False,
) -> tuple[str, str]:
    if off_reason:
        return "not_enabled", off_reason
    vendor = server_type.value.capitalize()
    # Types the file's last run left to the server's own marker (the kept status), while the server still keeps its
    # own and shows one: the next job leaves them as that run did. Otherwise the next job reads the file for them.
    shown_types = {c["type"] for c in current or []}
    left_to_server = frozenset(t for t in kept_own if keep_own and t.value in shown_types)
    if not wanted:
        if ours:
            return "will_remove", ""
        if left_to_server:
            return f"keeps_{server_type.value}", with_kept_note(
                "", kept_note((), (), vendor, not_decided=left_to_server)
            )
        return "nothing_to_publish", ""
    would_keep = (
        _kept_on_server(current, wanted, ours, recorded_kept, duration_ms, server_type)
        if keep_own and current is not None
        else frozenset()
    )
    # A marker the user adjusted or locked wins over "Keep Plex's" / "Keep Emby's",
    # so the next publish replaces this server's own markers of a locked type instead of leaving them.
    locked = {m.type for m in wanted if m.locked}
    kept = would_keep - locked
    note = kept_note(kept, wanted, vendor, not_decided=left_to_server)
    override = lock_overrides_note(would_keep & locked, vendor)
    # Legacy Emby skips to the end of the file, past a scene after credits that end earlier.
    shown_note = (
        credits_note([m for m in wanted if m.type not in kept], duration_ms, native=native_credits)
        if server_type is ServerType.EMBY
        else ""
    )
    if waiting_on_versions:
        return "waiting", with_sentence(with_kept_note(VERSIONS_DISAGREE_REASON, note), override)
    if current is None:
        return "unknown", shown_note
    # Plex's own markers of a kept type stay whatever this file decided: compare only the other types.
    wanted = [m for m in wanted if m.type not in kept]
    ours = tuple(m for m in ours if m.type not in kept)
    # Only the types we manage here: Plex keeps its own marker of a type we didn't decide.
    managed = {m.type.value for m in wanted} | {m.type.value for m in ours}
    shown = [c for c in current if c["type"] in managed]
    expected = _expected(server_type, wanted, ours, duration_ms, other_versions=other_versions)
    if server_type is ServerType.JELLYFIN:
        # Jellyfin serves every provider's segments side by side: another provider's beside ours changes nothing
        # (the job reads ours as shown and sends nothing).
        matched = _matching(shown, expected, duration_ms, server_type)
        if matched is not None:
            shown = matched
    # Compared within _SAME_TOLERANCE_MS where a job compares Plex's rows exactly: a Plex marker within a second of
    # ours reads "Up to date" here while the job counts it as Plex's. Plex's own detection doesn't land that close.
    reason = with_sentence(with_kept_note(with_kept_note("", note), shown_note), override)
    missing_native_end = native_credits and any(c["type"] == "credits" and c["end_ms"] is None for c in shown)
    if not missing_native_end and _same(shown, expected, duration_ms, server_type):
        return (f"keeps_{server_type.value}" if note else "up_to_date"), reason
    return ("will_replace" if shown else "will_add"), reason


def _older_answer(store: MarkerStore, rec: FileRecord, marker: Marker, answer: AnswerVersion) -> bool:
    """Whether a marker rests on an answer this detector stored at an older version than its version now."""
    for source in answer.sources:
        stored = store.evidence_version(rec.id, source) if source.value in marker.decided_by else None
        if stored is not None and answer.is_older(stored):
            return True
    return False


def _left_to_servers(
    rec: FileRecord | None,
    markers: dict[MarkerType, tuple[Marker, ...]],
    owners: list[tuple[ServerConfig, Any, list[OwnershipMatch]]],
    store: MarkerStore,
    unreadable: set[str] | None = None,
) -> dict[MarkerType, str]:
    """The decided types to read as left to the servers' own markers, each with the kept status's reason.

    A type qualifies when its unlocked marker rests on a file detector's answer from an older version of that
    detector, and every server the file's markers go to is set to keep its own markers, kept that type at the
    item's last publish and shows markers of it now. No run reads the file again for such a type, so the answer is
    never made again and nothing of it is on a server; a file with no such answer is stored with the kept status in the
    same situation (``outcomes.kept_own_reason``), and this one reads as that. From markers.db and the saved settings;
    a server is asked what it shows only for a file that qualifies that far. It changes how the page reads the file,
    never the stored decision or what a job publishes.

    Args:
        rec: The file's record, None for a file not in markers.db.
        markers: Its stored markers.
        owners: The servers owning the file (``_owners``).
        store: The markers store.
        unreadable: The ids of servers whose markers couldn't be read, kept across the files of one page (the Season
            view): such a server isn't asked again, so one that is down holds the page for one read, not one per
            episode. None asks every time.

    Returns:
        ``{type: reason}``; empty when nothing qualifies, or a server's saved settings or markers can't be read.
    """
    if rec is None or store.is_use_ours(rec.id):
        return {}
    # A run asks none of the detectors that read the file itself while every server its markers go to keeps its own
    # markers of the type (``pipeline_server_markers.kept_by_every_destination``).
    left = {
        mtype
        for answer in answer_versions()
        for mtype, spans in markers.items()
        if mtype in answer.types and any(not m.locked and _older_answer(store, rec, m, answer) for m in spans)
    }
    vendors = []
    for cfg, server, matches in owners:
        if not left:
            break
        try:
            settings = load_server(cfg.markers, cfg.type.value)
        except Exception as exc:
            log_swallowed(
                "WARNING", "Couldn't read the saved Intro & Credits settings of {}: {!r}", cfg.name, exc, exc=exc
            )
            return {}
        if _off_reason(cfg, settings, matches):
            continue  # nothing of this file goes there
        state = store.get_publish_state(rec.id, cfg.id)
        item = store.get_item_publish_state(cfg.id, state.item_id) if state is not None and state.item_id else None
        left &= item.kept_types if item is not None and settings.keeps_server_markers else frozenset()
        if left:
            # Kept at the last publish isn't kept now: a server that lost its own marker since gets ours from the next
            # job (``pipeline_server_markers.kept_by_every_destination`` reads the server too), so the decision reads as
            # stored.
            asked = unreadable is None or cfg.id not in unreadable
            shown = (
                _current(server, cfg, cast(PublishStateRow, state).item_id, CAN_SHOW.get(cfg.type, ()))
                if asked
                else None
            )
            if shown is None and unreadable is not None:
                unreadable.add(cfg.id)
            left &= {MarkerType(c["type"]) for c in shown or []}
        vendors.append(cfg.type.value.capitalize())
    return dict.fromkeys(left, kept_own_reason(vendors)) if vendors else {}


def _read_as_left(
    decisions: dict[MarkerType, DecisionRow],
    markers: dict[MarkerType, tuple[Marker, ...]],
    left: dict[MarkerType, str],
) -> tuple[dict[MarkerType, DecisionRow], dict[MarkerType, tuple[Marker, ...]]]:
    """Stored decisions and markers as the page reads them: the types of ``_left_to_servers`` with the kept status."""
    if not left:
        return decisions, markers
    read = {
        mtype: dataclasses.replace(
            d,
            status=DecisionStatus.DISABLED,
            reason=left[mtype],
            proposed_start_ms=None,
            proposed_end_ms=None,
            rule=Rule.KEPT_OWN,
            notes=frozenset(),
            shortening_servers=(),
        )
        if mtype in left
        else d
        for mtype, d in decisions.items()
    }
    return read, {mtype: m for mtype, m in markers.items() if mtype not in left}


def _server_row(
    cfg: ServerConfig,
    server: Any,
    matches: list[OwnershipMatch],
    *,
    canonical_path: str,
    rec: FileRecord | None,
    markers: dict[MarkerType, tuple[Marker, ...]],
    store: MarkerStore,
    left_to_servers: frozenset[MarkerType] = frozenset(),
) -> dict:
    settings = load_server(cfg.markers, cfg.type.value)
    off_reason = _off_reason(cfg, settings, matches)
    can_show = CAN_SHOW.get(cfg.type, ())
    use_ours = rec is not None and store.is_use_ours(rec.id)
    # ``markers`` are the stored ones: the publish basis below was recorded for all of them. The types read as left to
    # the servers' own markers (``_left_to_servers``) are taken out after it.
    decided = [m for spans in markers.values() for m in spans]
    if cfg.type is ServerType.PLEX:
        decided = shown_by_plex(decided)  # as ``PlexMarkerPublisher.project`` makes them for the job
    stored = sorted(
        (m for m in decided if m.type.value in can_show),
        key=lambda m: (m.start_ms, m.type.value),
    )
    wanted = [m for m in stored if m.type not in left_to_servers]
    file_state = store.get_publish_state(rec.id, cfg.id) if rec else None
    item_id = _item_id(server, cfg, canonical_path, file_state.item_id if file_state else None, matches)
    item_state = store.get_item_publish_state(cfg.id, item_id) if item_id else None
    if item_state is not None:
        ours = item_state.markers
    elif file_state is not None:
        ours = file_state.markers
    else:
        ours = ()
    # Nothing changed since this file last published there (the pipeline's "unchanged" test).
    published_unchanged = bool(
        rec is not None
        and item_state is not None
        and store.get_publish_basis(rec.id, cfg.id) == (MarkerStore.markers_hash(stored), item_state.version)
    )
    # Plex shows one set per item: a type this file decided but the item doesn't show after this file's last publish
    # waits for the item's other versions to agree.
    # Kept types are Plex's own, not missing from ours.
    waiting_on_versions = bool(
        cfg.type is ServerType.PLEX
        and published_unchanged
        and item_state is not None
        and {m.type for m in wanted} - {m.type for m in item_state.markers} - item_state.kept_types
    )
    current = _current(server, cfg, item_id, can_show)
    version_count = _version_count(server, cfg, item_id)
    native_credits = cfg.type is ServerType.EMBY and native_credits_supported(server)
    plan, reason = _plan(
        server_type=cfg.type,
        off_reason=off_reason,
        wanted=wanted,
        ours=ours,
        current=current,
        waiting_on_versions=waiting_on_versions,
        duration_ms=(rec.duration_ms or 0) if rec else 0,
        # Every job leaves the server's own markers alone, type by type ("Keep Plex's", "Keep Emby's").
        keep_own=settings.keeps_server_markers and not use_ours,
        recorded_kept=item_state.kept_types if item_state is not None else frozenset(),
        kept_own=left_to_servers
        | frozenset(
            mtype for mtype, d in (store.get_decisions(rec.id) if rec else {}).items() if is_kept_own(d.status, d.rule)
        ),
        other_versions=(version_count or 0) > 1,
        native_credits=native_credits,
    )
    capability_state = _capability_state(server, cfg)
    stored_duration = (rec.duration_ms or 0) if rec else 0
    # Only a file with no stored length needs the server's, and only to draw markers the server shows.
    server_duration = _server_duration(server, cfg, item_id) if current and not stored_duration else None
    shown = _labelled(current, ours, stored_duration or server_duration or 0, cfg.type)
    # Only Plex's database can tell a marker made for an earlier file, and only markers that aren't ours are asked
    # about. A Plex that isn't ready would only fail, and slowly; a file Intro & Credits is off for there is never
    # read from its database by a job either.
    if cfg.type is ServerType.PLEX and capability_state == Capability.READY.value and item_id and not off_reason:
        own = [m for m in shown or [] if not m["ours"]]
        stale = _stale_types(server, cfg, item_id) if own else frozenset()
        for marker in own:
            marker["stale"] = MarkerType(marker["type"]) in stale
    return {
        "server_id": cfg.id,
        "server_name": cfg.name,
        "server_type": cfg.type.value,
        "markers_enabled": not off_reason,
        "capability_state": capability_state,
        "can_show": list(can_show),
        "current": shown,
        "duration_ms": server_duration,
        "keeps_server_markers": settings.keeps_server_markers,
        "published": [_marker_dict(m) for m in ours],
        # This file's last attempt; the item row can also reflect another version's attempt on a shared Plex item.
        "publish_status": file_state.status if file_state else None,
        "publish_message": file_state.message if file_state else "",
        "item_status": item_state.status if item_state else None,
        "plan": plan,
        "plan_reason": reason,
        "version_count": version_count,
        "error": None,
    }


def _degraded_row(cfg: ServerConfig, exc: Exception) -> dict:
    """A row for a server whose state couldn't be read, so one server never breaks the whole Inspector."""
    # Exception text can carry paths: the row names the exception type only (the log masks credentials).
    logger.warning("Inspector row for {} failed: {!r}", cfg.name, exc)
    return {
        "server_id": cfg.id,
        "server_name": cfg.name,
        "server_type": cfg.type.value,
        "markers_enabled": False,
        "capability_state": CAPABILITY_UNKNOWN,
        "can_show": list(CAN_SHOW.get(cfg.type, ())),
        "current": None,
        "duration_ms": None,
        "keeps_server_markers": False,
        "published": [],
        "publish_status": None,
        "publish_message": "",
        "item_status": None,
        "plan": "unknown",
        "plan_reason": "",
        "version_count": None,
        "error": f"Couldn't read this server's Intro & Credits state ({type(exc).__name__})",
    }


def _shortened_by(decision: Any, registry: Any) -> dict | None:
    """The servers whose own markers shortened a decided credits/preview start, by name."""
    server_ids = shortened_by(decision) if decision.status is DecisionStatus.DECIDED else None
    if server_ids is None:
        return None
    names = []
    for server_id in server_ids:
        cfg = registry.get_config(server_id)
        names.append(cfg.name if cfg is not None and cfg.name else server_id)
    return {"servers": names}


def _decision_dict(decision: Any, markers: tuple[Marker, ...], locked_at: str | None = None) -> dict:
    """One type's stored decision in the Inspector's shape (``status`` None when nothing is stored).

    ``markers`` lists the type's spans in start order. A locked marker carries ``locked_at`` (None for a lock made
    before the column existed), and a proposal carries the sources it was based on, so the editor can say what it is
    about to override.
    """
    return {
        "status": decision.status.value if decision else None,
        "reason": decision.reason if decision else "",
        "markers": [
            {
                **_marker_dict(marker),
                "decided_by": list(marker.decided_by),
                "locked": marker.locked,
                "locked_at": locked_at if marker.locked else None,
            }
            for marker in markers
        ],
        "proposed": (
            {
                "start_ms": decision.proposed_start_ms,
                "end_ms": decision.proposed_end_ms,
                "decided_by": list(decision.decided_by),
            }
            if decision and decision.proposed_start_ms is not None
            else None
        ),
    }


@dataclasses.dataclass(frozen=True)
class OwnMarkerTarget:
    """A Plex server whose item for a file shows markers this app didn't send.

    Attributes:
        cfg: The server's config.
        server: Its live client.
        item_id: The Plex item's rating key.
        types: The marker types the server shows of its own.
        previous: What this app last left on that item (its record, else this file's last publish there).
        has_record: markers.db holds a record of what this app sent that item; without one nothing can be told apart.
    """

    cfg: ServerConfig
    server: Any
    item_id: str
    types: frozenset[MarkerType]
    previous: list[Marker]
    has_record: bool = True


def own_marker_targets(
    canonical_path: str, *, registry: Any, store: MarkerStore, server_id: str | None = None
) -> list[OwnMarkerTarget]:
    """The owning Plex servers (or just ``server_id``) whose item for this file shows markers of their own.

    Args:
        canonical_path: Local path of the file (already validated by the caller).
        registry: The ``ServerRegistry``.
        store: The markers store.
        server_id: Look at this server only.

    Returns:
        One target per server with at least one marker this app didn't send; servers whose markers couldn't be read
        are left out.
    """
    rec = store.get_file(canonical_path)
    targets = []
    for cfg, server, matches in _owners(canonical_path, registry):
        if cfg.type is not ServerType.PLEX or (server_id is not None and cfg.id != server_id):
            continue
        file_state = store.get_publish_state(rec.id, cfg.id) if rec else None
        item_id = _item_id(server, cfg, canonical_path, file_state.item_id if file_state else None, matches)
        if not item_id:
            continue
        item_state = store.get_item_publish_state(cfg.id, item_id)
        ours = item_state.markers if item_state is not None else (file_state.markers if file_state else ())
        current = _current(server, cfg, item_id, CAN_SHOW.get(cfg.type, ()))
        shown = _labelled(current, tuple(ours), (rec.duration_ms or 0) if rec else 0, cfg.type) or []
        types = frozenset(MarkerType(m["type"]) for m in shown if not m["ours"])
        if types:
            has_record = item_state is not None or file_state is not None
            targets.append(OwnMarkerTarget(cfg, server, item_id, types, list(ours), has_record))
    return targets


def item_payload(canonical_path: str, *, registry: Any, store: MarkerStore) -> dict:
    """Decisions, evidence and per-server state for one file (the Inspector's Intro & Credits tab).

    Args:
        canonical_path: Local path of the file (already validated by the caller).
        registry: The ``ServerRegistry``.
        store: The markers store.

    Returns:
        ``known``, ``canonical_path``, ``duration_ms``, ``is_movie``, ``sharing`` (per type, what sharing with
        TheIntroDB did or will do: ``{status, at, detail}``; None when sharing is off), ``max_credits_sections`` and
        ``share_max_ms`` (the limits the page enforces and names: how many credits sections a file may hold, and the
        longest span of each type TheIntroDB takes), ``use_ours`` (the file is set to
        send this app's markers to servers that keep their own: a type left to the servers reads as decided and plans
        replace, not keep), ``decisions`` by type (a type of ``_left_to_servers`` reads with the kept status, not as
        decided; ``marker.locked_at`` when the user locked it, ``proposed.decided_by`` = the sources behind a proposal
        the editor would override, and ``shortened_by``: ``{"servers": [names]}`` when the servers' own markers
        shortened a decided credits/preview start, else None), ``evidence`` rows (empty lookups have ``type`` None;
        ``stale``: a server's own marker made for an earlier file; ``verdict``: :func:`_verdict`) and one row per owning
        server with what it shows now (``current``, read live; None when that failed; each marker with ``ours``: this
        app sent it there, and ``stale``: a Plex marker made for an earlier file at this path, which only a ready Plex's
        database can tell; the page waits at most ``UI_STALE_WAIT_S`` for it), the item's length as that server has it
        (``duration_ms``: read only for a file with no stored length whose server shows markers, else None), whether it
        keeps its own markers (``keeps_server_markers``: "Keep Plex's" / "Keep Emby's"), what is ours there, this file's
        last publish (``publish_status``, ``publish_message``), the server item's last publish (``item_status``; another
        version of a shared Plex item may have written or failed since), and the ``plan``: ``will_add``,
        ``will_replace``, ``will_remove``, ``up_to_date``, ``waiting`` (Plex versions disagree), ``keeps_plex`` /
        ``keeps_emby`` (the server shows its own markers of a decided type and is set to keep them; ``plan_reason``
        names the kept types, also on other plans, and on Emby says when decided credits end before the file does),
        ``not_enabled``, ``nothing_to_publish``, or ``unknown`` (the server's markers couldn't be read, or its row
        failed: then ``error`` says why), with ``plan_reason``, and ``version_count`` (a Plex item's versions, which
        share one marker set; None for other servers or when it couldn't be read).
    """
    rec = store.get_file(canonical_path)
    decisions = store.get_decisions(rec.id) if rec else {}
    markers = store.get_markers(rec.id) if rec else {}
    lock_dates = store.locked_at(rec.id) if rec else {}
    owners = list(_owners(canonical_path, registry))
    left = _left_to_servers(rec, markers, owners, store)
    stored_markers = markers
    decisions, markers = _read_as_left(decisions, markers, left)
    payload: dict = {
        "known": rec is not None,
        "canonical_path": canonical_path,
        "duration_ms": rec.duration_ms if rec else None,
        "is_movie": rec.is_movie if rec else None,
        "use_ours": bool(rec and store.is_use_ours(rec.id)),
        "decisions": {},
        "evidence": [],
        "sharing": None,
        "max_credits_sections": MAX_CREDITS_SPANS,
        "share_max_ms": {mtype.value: longest for mtype, longest in share.MAX_SPAN_MS.items()},
        "servers": [],
    }
    for mtype in MarkerType:
        d = decisions.get(mtype)
        payload["decisions"][mtype.value] = {
            **_decision_dict(d, markers.get(mtype, ()), lock_dates.get(mtype)),
            "shortened_by": _shortened_by(d, registry) if d else None,
        }
    if rec:
        shown = {t: markers.get(t, ()) for t, d in decisions.items() if d.status is DecisionStatus.DECIDED}
        recorded = _recorded_outcomes(store.get_decisions(rec.id))
        payload["evidence"] = [_evidence_dict(r, shown, rec.duration_ms, recorded) for r in store.evidence_rows(rec.id)]
        payload["sharing"] = _sharing(store, rec, stored_markers)
    for cfg, server, matches in owners:
        try:
            row = _server_row(
                cfg,
                server,
                matches,
                canonical_path=canonical_path,
                rec=rec,
                markers=stored_markers,
                store=store,
                left_to_servers=frozenset(left),
            )
        except Exception as exc:
            row = _degraded_row(cfg, exc)
        payload["servers"].append(row)
    return payload


def _verdict(answer: Candidate, markers: tuple[Marker, ...], duration_ms: int | None) -> dict | None:
    """What the decision made of one answer, against the nearest decided section by the edge the decision checks.

    Args:
        answer: One source's stored times.
        markers: The decided sections of its type, in the order the payload lists them.
        duration_ms: The file's length.

    Returns:
        ``kind`` (``used``: its source is behind that section, with the ``edges`` it shares with it; ``agrees``;
        ``differs``), ``gap_ms`` between the checked edges and ``section`` (the index in the type's markers); None when
        nothing is decided for the type, or the file's length isn't known.
    """
    if not markers or duration_ms is None:
        return None
    compared = [marker_agreement(answer, marker, duration_ms) for marker in markers]
    section = min(range(len(markers)), key=lambda i: compared[i][1])
    agrees, gap = compared[section]
    marker = markers[section]
    if answer.source.value not in marker.decided_by:
        return {"kind": "agrees" if agrees else "differs", "gap_ms": gap, "section": section}
    ends = (("start", answer.start_ms, marker.start_ms), ("end", resolve_end_ms(answer, duration_ms), marker.end_ms))
    edges = [edge for edge, mine, theirs in ends if abs(mine - theirs) <= SAME_EDGE_MS]
    return {"kind": "used", "gap_ms": gap, "section": section, "edges": edges}


def _recorded_outcomes(decisions: dict[MarkerType, DecisionRow]) -> dict[tuple, dict]:
    """What the last check made of each answer (``decide.answer_outcomes``), by the answer."""
    return {
        (answer["source"], answer["origin"], mtype, answer["start_ms"], answer["end_ms"]): answer
        for mtype, row in decisions.items()
        for answer in row.answers
    }


def _evidence_dict(
    row: EvidenceRow,
    decided: dict[MarkerType, tuple[Marker, ...]],
    duration_ms: int | None,
    recorded: dict[tuple, dict] | None = None,
) -> dict:
    """One evidence row for the Inspector; a credits chapter found on story is an answer without times."""
    on_story = row.type is not None and row.found_nothing
    verdict = None
    if row.type is not None and row.start_ms is not None and not on_story:
        markers = decided.get(row.type, ())
        key = (row.source.value, row.label or row.origin, row.type, row.start_ms, row.end_ms)
        verdict = (recorded or {}).get(key)
        # One compared with a section the page doesn't show (the type is left to the servers now) says nothing.
        if verdict is not None and verdict["kind"] != "set_aside" and verdict["section"] >= len(markers):
            verdict = None
        elif verdict is None:
            # Stored since the last check, or checked before the outcome was recorded.
            verdict = _verdict(Candidate(row.type, row.start_ms, row.end_ms, row.source), markers, duration_ms)
    return {
        "source": row.source.value,
        "origin": row.origin,
        "type": None if row.type is None or on_story else row.type.value,
        "start_ms": None if on_story else row.start_ms,
        "end_ms": None if on_story else row.end_ms,
        "confidence": row.confidence,
        "detail": CHAPTER_OVER_STORY_DETAIL if on_story else row.detail,
        "fetched_at": row.fetched_at,
        "label": row.label,
        "stale": row.detail == STALE_SERVER_MARKERS_DETAIL,
        "verdict": verdict,
    }


def _sharing(store: MarkerStore, rec: FileRecord, markers: dict[MarkerType, tuple[Marker, ...]]) -> dict | None:
    """What sharing with TheIntroDB did or will do per type; None when it is off (or can't be read)."""
    try:
        return share.inspector_sharing(store, rec, markers, store.get_evidence(rec.id), get_global_settings())
    except Exception as exc:
        log_swallowed("DEBUG", "Sharing status for {} failed: {!r}", rec.canonical_path, exc, exc=exc)
        return None


_SEASON_TYPES = (MarkerType.INTRO, MarkerType.CREDITS)
_DOT_STATES = {"written": "ok", "waiting": "waiting", "failed": "failed", "skipped": "skipped"}


def _episode_label(path: str) -> str | None:
    ids = ids_from_path(path)
    return f"E{ids.episode:02d}" if ids.is_episode and ids.episode is not None else None


def _chips(rows: list[Any]) -> list[dict]:
    """Evidence chips: each source with intro or credits evidence, once, in stored order.

    Markers already on servers are the dots, not chips. Only season audio's label ("10/10") is shown; a chapter title
    belongs to the episode tab.
    """
    chips: dict[str, str] = {}
    for row in rows:
        if row.type in _SEASON_TYPES and row.source not in SERVER_SOURCES and not row.found_nothing:
            chips.setdefault(row.source.value, row.label if row.source in SEASON_AUDIO_SOURCES else "")
    return [{"source": source, "label": label} for source, label in chips.items()]


def _season_header(episode: str) -> tuple[str, str]:
    """The show and season the Season view names, as the Publish job names them (``triggers._season_job_name``).

    The show is named as the job log names it (``job_log.show_name``); the season comes from the episode's name ("Season
    2" / "Specials"), so two seasons of one flat folder read apart.
    """
    season = ids_from_path(episode).season
    label = os.path.basename(os.path.dirname(episode)) if season is None else season_label(season)
    return show_name(episode), label


def _dot(cfg: ServerConfig, matches: list[OwnershipMatch], rec: FileRecord | None, store: MarkerStore) -> dict:
    """One server's dot for one episode, from its last publish there."""
    if not allowed_matches(cfg, matches):
        return {"state": "off", "message": ""}
    row = store.get_publish_state(rec.id, cfg.id) if rec else None
    if row is None:
        return {"state": "none", "message": ""}
    state = _DOT_STATES.get(row.status, "none")
    if state == "ok" and not row.markers:
        state = "none"
    return {"state": state, "message": row.message}


def season_payload(canonical_path: str, *, registry: Any, store: MarkerStore) -> dict:
    """The Season view: every episode of a file's season group, from markers.db (a server is read only for an episode
    ``_left_to_servers`` asks about: one whose older answer the servers kept their own markers over).

    Args:
        canonical_path: An episode's local path (already validated by the caller).
        registry: The ``ServerRegistry``.
        store: The markers store.

    Returns:
        ``folder``; ``show`` and ``season`` as the Publish job names them (the show folder's name without its ids and
        tags; "Season N" or "Specials"); ``servers`` (the enabled servers owning the asked file, in registry order, with
        ``markers_enabled``: Intro & Credits on there and its library selected); ``episodes`` (the season group's files
        from every disk of the library, sorted; each with ``path``, ``name``, ``episode`` "E01", ``known``,
        ``duration_ms``, ``intro`` and ``credits`` in ``item_payload``'s decision shape without ``shortened_by`` (read
        the same way: a type of ``_left_to_servers`` has the kept status and doesn't count as ready), ``evidence`` chips
        ``{source, label}``, and ``servers`` dots ``{server_id: {state, message}}``: ``off`` (Intro & Credits off there,
        or this episode's library not selected or excluded), ``ok`` (last publish wrote markers of ours), ``none``
        (written with nothing of ours, or never published), ``waiting``, ``failed`` or ``skipped``); and ``counts``:
        ``episodes`` (the files listed), ``total_episodes`` (the season's size before the 40-nearest cap) and ``ready``
        (at least one decided marker of any type: what Publish sends).
    """
    videos = season_videos(canonical_path, registry.configs())
    group = season_group(canonical_path, videos)
    owners = list(_owners(canonical_path, registry))
    servers = [
        {
            "server_id": cfg.id,
            "server_name": cfg.name,
            "server_type": cfg.type.value,
            "markers_enabled": bool(allowed_matches(cfg, matches)),
        }
        for cfg, _server, matches in owners
    ]
    episodes, ready = [], 0
    unreadable: set[str] = set()
    for path in group.episodes:
        rec = store.get_file(path)
        decisions = store.get_decisions(rec.id) if rec else {}
        markers = store.get_markers(rec.id) if rec else {}
        lock_dates = store.locked_at(rec.id) if rec else {}
        # Per episode: a server's exclude rules can leave out single files.
        episode_owners = list(_owners(path, registry))
        left = _left_to_servers(rec, markers, episode_owners, store, unreadable)
        read, markers = _read_as_left(decisions, markers, left)
        types = {
            mtype.value: _decision_dict(read.get(mtype), markers.get(mtype, ()), lock_dates.get(mtype))
            for mtype in _SEASON_TYPES
        }
        ready += int(bool(markers))
        matches_by_server = {cfg.id: matches for cfg, _server, matches in episode_owners}
        episodes.append(
            {
                "path": path,
                "name": os.path.basename(path),
                "episode": _episode_label(path),
                "known": rec is not None,
                "duration_ms": rec.duration_ms if rec else None,
                **types,
                "evidence": _chips(store.evidence_rows(rec.id)) if rec else [],
                "servers": {
                    cfg.id: _dot(cfg, matches_by_server.get(cfg.id, []), rec, store) for cfg, _server, _m in owners
                },
            }
        )
    show, season = _season_header(canonical_path)
    return {
        "folder": group.folder,
        "show": show,
        "season": season,
        "servers": servers,
        "episodes": episodes,
        "counts": {
            "episodes": len(episodes),
            "total_episodes": season_size(canonical_path, videos),
            "ready": ready,
        },
    }
