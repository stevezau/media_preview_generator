"""MediaServer interface and supporting dataclasses.

The :class:`MediaServer` abstract base class defines the operations every
supported media server (Plex, Emby, Jellyfin) must implement. The processing
pipeline interacts with servers exclusively through this interface; vendor
specifics live in concrete subclasses under this package.
"""

import os
import re
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable, Collection, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, TypedDict

import requests
from loguru import logger

from ..config.limits import DEFAULT_SERVER_TIMEOUT
from ..path_mapping import apply_inverse_path_mappings, expand_path_mapping_candidates
from ..utils import redact_secrets

# A request that got no HTTP answer at all (refused, reset, timed out): the next request to that server would most
# likely wait just as long.
NO_ANSWER_ERRORS = (requests.ConnectionError, requests.Timeout)


class FlagTarget(TypedDict, total=False):
    """One flag and the value to give it, for :meth:`MediaServer.apply_flag_values`.

    Unlike :meth:`MediaServer.apply_recommended_settings`, which only moves flags to their recommended values, this
    carries the value, so a user can also turn one away from it (real-time monitoring off, for example).
    """

    flag: str
    value: Any
    library_ids: list[str] | None


class ServerType(str, Enum):
    """Enumeration of supported media server types."""

    PLEX = "plex"
    EMBY = "emby"
    JELLYFIN = "jellyfin"


class ItemLookupError(Exception):
    """A server couldn't be asked about a file; the message says why. This is not "the server doesn't have it"."""


class ServerNoAnswerError(ItemLookupError):
    """A path lookup got no HTTP answer, so any further request would only wait out another timeout.

    A lookup that raises it asks nothing more, under this spelling of the path or another.
    """


def first_item_found(spellings: Iterable[str], look_up: Callable[[str], str | None]) -> str | None:
    """The first item id ``look_up`` gives for one of the ``spellings`` of a path.

    Args:
        spellings: The path as a server may write it.
        look_up: One spelling to its item id, or None when the server doesn't have it.

    Returns:
        The id, or None when every spelling was asked and none is an item.

    Raises:
        ServerNoAnswerError: At once, from ``look_up``.
        ItemLookupError: No spelling was found and at least one couldn't be asked.
    """
    unasked: ItemLookupError | None = None
    for spelling in spellings:
        try:
            item_id = look_up(spelling)
        except ServerNoAnswerError:
            raise
        except ItemLookupError as exc:
            unasked = exc
            continue
        if item_id is not None:
            return item_id
    if unasked is not None:
        raise unasked
    return None


# Plex's "never / scheduled / asap" choices for its own server-wide background generation prefs.
NATIVE_MODES = {
    "never": "Never",
    "scheduled": "As a scheduled task",
    "asap": "As a scheduled task and when media is added",
}


@dataclass(frozen=True)
class HealthCheckIssue:
    """A single mis-configured (or sub-optimally configured) setting on a server.

    Returned by :meth:`MediaServer.check_settings_health` so the UI can render
    a per-server "what needs fixing" panel and offer one-click remediation.

    Attributes:
        library_id: Owning library id, or ``None`` when the issue is
            server-wide (e.g. a Plex instance flag with no per-library
            equivalent). Used by the UI to group rows.
        library_name: Human-readable library name. May be empty for
            server-wide issues.
        flag: API-side flag name (e.g. ``"EnableRealtimeMonitor"``).
            Authoritative identifier the apply-fix path uses to know
            which setting to flip.
        label: Plain-English label for the setting. Goes on the row
            heading in the UI.
        rationale: One-sentence explanation of *why* the user should care.
            Rendered as the ⓘ tooltip body next to the label.
        current: The value the server currently reports. Stringified for
            display; could be a bool, int, str, or None.
        recommended: The value this app would set for an ideal preview
            workflow. Same type as ``current``.
        severity: ``"critical"`` (will break previews if left alone) or
            ``"recommended"`` (works without it but UX suffers). Drives
            the badge colour in the UI.
        fixable: Whether :meth:`MediaServer.apply_recommended_settings`
            can flip this flag programmatically. Some settings (e.g. Plex
            "Generate video preview thumbnails", set per-library via the
            Plex web UI) are read-only via API; we surface them with
            ``fixable=False`` and explain what the user must do manually.
    """

    library_id: str | None
    library_name: str
    flag: str
    label: str
    rationale: str
    current: Any
    recommended: Any
    severity: str
    fixable: bool


# Plex's kind for a Photo library: its videos get previews, and no other feature runs on it.
PHOTO_LIBRARY_KIND = "photo"
# The kind a Plex library is saved with, by the type Plex lists it as: the libraries that hold videos.
PLEX_SECTION_KINDS = {"movie": "movie", "show": "episode", "photo": PHOTO_LIBRARY_KIND}


# Emby and Jellyfin library types that hold videos a scan can't list: their items aren't movies or episodes.
_UNSCANNABLE_LIBRARY_KINDS = {"homevideos": "home video", "musicvideos": "music video", "photos": "photo"}


def scan_unsupported_note(server_type: ServerType, kind: str | None) -> str:
    """Why a scan finds nothing in an Emby or Jellyfin library of ``kind``, or "" for one it can scan."""
    label = _UNSCANNABLE_LIBRARY_KINDS.get((kind or "").lower())
    if not label or server_type is ServerType.PLEX:
        return ""
    return f"{server_type.value.title()} {label} libraries aren't supported yet, so a scan finds nothing in this one."


@dataclass(frozen=True)
class Library:
    """A library/section exposed by a media server.

    Attributes:
        id: Server-side library identifier (e.g. Plex section key, Jellyfin item id).
        name: Human-readable library name.
        remote_paths: Folder paths from the server's perspective. After applying
            the server's ``path_mappings`` these resolve to canonical local paths.
        enabled: Whether the user has opted to process this library with the tool.
            Disabled libraries are skipped during ownership resolution; see
            ``server_owns_path`` in ``ownership.py``.
        kind: Optional server-specific media type marker (e.g. ``"movie"``,
            ``"show"``). Treated as opaque metadata.
        agent: Plex's metadata agent for the library, which tells a sports or home video library apart. Read
            live from Plex, never saved; empty for Emby and Jellyfin.
    """

    id: str
    name: str
    remote_paths: tuple[str, ...]
    enabled: bool = True
    kind: str | None = None
    agent: str = ""

    def enabled_as(self, kind: str | None) -> bool:
        """This saved library's switch, now that the server says what kind it is.

        A Photo library is off until someone switches it on, and an entry saved without its kind can't tell that
        someone did: the switch did nothing for a Photo library before settings step 26, which turned off the saved
        ones it could recognise.

        Args:
            kind: The library's kind as the server gives it now.
        """
        return self.enabled and (kind != PHOTO_LIBRARY_KIND or self.kind == kind)


def chapter_thumbnails_on(config: "ServerConfig | None") -> bool:
    """Whether this app makes chapter thumbnails for the server."""
    return config is not None and config.output.get("chapter_thumbnails") is True


def different_title(original: object, title: str) -> str | None:
    """A server's original title when it says something the display title doesn't, else None."""
    text = original.strip() if isinstance(original, str) else ""
    return text if text and text.casefold() != title.strip().casefold() else None


@dataclass(frozen=True)
class MediaItem:
    """A single video item discovered via library enumeration or webhook.

    Attributes:
        id: Server-side item identifier.
        library_id: Identifier of the owning :class:`Library`.
        title: Display title (e.g. movie title or ``"Show S01E01"``).
        remote_path: Absolute path to the underlying media file from the server's
            perspective. Apply server path mappings to obtain a canonical local
            path before reading from disk.
        bundle_metadata: Vendor-specific pre-fetched ``(hash, file)`` pairs
            captured during enumeration. Plex populates this from
            ``item.media[*].parts[*].(hash, file)`` so :class:`PlexBundleAdapter`
            can compute the BIF output path without one ``/library/metadata/{id}/tree``
            request per item. Empty for Emby and Jellyfin, and for paths that didn't
            come from a listing (a webhook that carries only a path).
        added_at: Date added to the media server, normalized to aware UTC.
        media_type: Movie, episode, or another vendor item type in lowercase.
        series_id: Stable show identifier; never a title-based grouping.
        season_number: Episode season number; zero denotes specials.
        year: Movie release year from the media server.
        original_title: A movie's title in its original language, as the server knows it; None when the server has
            none or it equals ``title``.
    """

    id: str
    library_id: str
    title: str
    remote_path: str
    bundle_metadata: tuple[tuple[str, str], ...] = ()
    added_at: datetime | None = None
    media_type: str | None = None
    series_id: str | None = None
    season_number: int | None = None
    year: int | None = None
    original_title: str | None = None


@dataclass(frozen=True)
class MediaSuggestion:
    """A container- or leaf-level search hit for the Manual Generation picker.

    Unlike :class:`MediaItem`, which is one file, a suggestion keeps shows whole so
    the user can pick "Ben 10 (2005)" once and have the dispatcher expand its
    folder(s) into episodes. Movies and standalone episodes are leaf hits.

    Attributes:
        kind: One of ``"show"``, ``"movie"``, ``"episode"`` or ``"clip"`` (a video in a Plex Photo library).
        title: Display title (show/movie name, or ``"Show S01E02"`` for episodes).
        year: Release year when the server exposes one, else ``None``.
        remote_paths: Server-side paths. A show carries its folder(s) (Plex spreads
            one show across multiple disks), a movie/episode carries its file. Apply
            the server's ``path_mappings`` to obtain canonical local paths.
        library_id: Identifier of the owning :class:`Library`, for disabled-library
            filtering. Empty when the vendor doesn't expose it on the hit.
        child_count: Episode count for shows when cheaply known, else ``None``.
            Display-only ("· 52 eps"); never drives path expansion.
    """

    kind: str
    title: str
    year: int | None = None
    remote_paths: tuple[str, ...] = ()
    library_id: str = ""
    child_count: int | None = None


@dataclass(frozen=True)
class WebhookEvent:
    """Normalised representation of an inbound webhook event.

    Attributes:
        event_type: Free-text classifier (e.g. ``"library.new"``,
            ``"ItemAdded"``). Used for logging only.
        item_id: Server-side item identifier when the payload references one.
        remote_path: Absolute media path when the payload exposes one directly.
            Path-bearing webhooks (Sonarr/Radarr/templated) avoid the API
            callback that item-id-only webhooks require.
        raw: Original parsed payload, retained for diagnostics.
    """

    event_type: str
    item_id: str | None = None
    remote_path: str | None = None
    raw: dict[str, Any] | None = None


_CONTAINER_ID = re.compile(r"[0-9a-f]{12}")


def chosen_name(reported: object) -> str | None:
    """The name a server gives itself, or None when nobody has chosen one.

    A server without a name reports its hostname, and in Docker that is the container's id.
    """
    name = str(reported or "").strip()
    return None if _CONTAINER_ID.fullmatch(name) else name or None


@dataclass(frozen=True)
class ConnectionResult:
    """Outcome of a server connection probe.

    Attributes:
        ok: True when the probe succeeded and the server identified itself.
        server_id: Server-reported unique identifier (Plex ``machineIdentifier``,
            Emby/Jellyfin ``ServerId``). Used for webhook auto-routing.
        server_name: The name the server gives itself; None when it has none (see :func:`chosen_name`).
        version: Server software version string.
        message: Human-readable status (success summary or error text).
        auth_rejected: The server answered that the credentials aren't accepted (HTTP 401 or 403).
    """

    ok: bool
    server_id: str | None = None
    server_name: str | None = None
    version: str | None = None
    message: str = ""
    auth_rejected: bool = False


class MediaServer(ABC):
    """Common operations every supported media server must provide.

    Concrete subclasses (``PlexServer``, ``EmbyServer``, ``JellyfinServer``)
    encapsulate the vendor-specific HTTP, auth, and payload handling. The rest
    of the codebase interacts only with this interface.

    Attributes:
        id: Stable identifier from settings (UUID generated at server-add).
        type: Vendor type, one of :class:`ServerType`.
        name: User-supplied label.
    """

    def __init__(self, server_id: str, name: str) -> None:
        self.id = server_id
        self.name = name
        # A webhook batch forwards one job-wide deletedFiles[] list with every imported file, so without this each
        # deletion would be announced once per file (hundreds of thousands of requests on a large batch). Server
        # objects are rebuilt for each job, so the set covers one job.
        self._notified_deleted_paths: set[str] = set()
        self._notified_deleted_lock = threading.Lock()

    def _claim_deleted_notification(self, server_view_path: str) -> bool:
        """Claim a deleted-path notification for this job-run.

        Returns True if this is the first claim (caller should notify the
        server), False if the path was already announced this run (skip the
        redundant POST). Claim-before-fire: a later duplicate is suppressed even
        if the first POST is still in flight or failed — the storm is the bug,
        and the server's own filesystem scan is the fallback for a missed nudge.
        """
        with self._notified_deleted_lock:
            if server_view_path in self._notified_deleted_paths:
                return False
            self._notified_deleted_paths.add(server_view_path)
            return True

    @property
    @abstractmethod
    def type(self) -> ServerType:
        """Vendor type identifier."""

    @abstractmethod
    def test_connection(self) -> ConnectionResult:
        """Probe the server and return a :class:`ConnectionResult`.

        Implementations must not raise on transport errors; the failure is
        reported via ``ConnectionResult.ok=False`` and ``message``.
        """

    @abstractmethod
    def list_libraries(self) -> list[Library]:
        """Return every library the configured credentials can see.

        The returned list is the *cached snapshot* the rest of the system uses
        for ownership resolution. Each library's ``enabled`` flag reflects the
        user's per-library toggle from settings.

        Raises:
            Exception: The server couldn't be reached or its answer couldn't be read. An empty list means the
                server has no libraries.
        """

    @abstractmethod
    def list_items(
        self, library_id: str, *, sort_by: str | None = None, cancel_check: Callable[[], bool] | None = None
    ) -> Iterator[MediaItem]:
        """Yield every item in the named library.

        Newest/oldest order by when items were added to this library. Other
        values retain server order; callers shuffle combined lists for random.
        Implementations may stream results; callers are expected to iterate.
        ``cancel_check`` returns True once the job is cancelled, which ends a wait for a retry.

        Raises:
            Exception: The library couldn't be listed in full. An iteration that ends without one saw all of it.
        """

    @abstractmethod
    def search_suggestions(self, query: str, limit: int = 20) -> list[MediaSuggestion]:
        """Return up to ``limit`` shows, movies and episodes for ``query``, for the Manual Generation picker.

        A show is one row with its folder path, and each row has a ``kind`` the picker groups by. Uses the server's
        own search: walking every library takes seconds on a large server, and a person is waiting for the answer.

        Raises:
            Exception: The server couldn't be asked. An empty list means nothing matched.
        """

    @abstractmethod
    def resolve_item_to_remote_path(self, item_id: str) -> str | None:
        """Return the server-side absolute path for ``item_id`` or ``None``.

        Used to convert webhook events that carry only an item id into a path
        the dispatcher can canonicalise.
        """

    def resolve_item_to_remote_paths(self, item_id: str) -> list[tuple[str, str]]:
        """Return ``[(version_item_id, remote_path)]`` for EVERY version of ``item_id``.

        A single library item can hold multiple *versions* (alternate/multi-
        edition), each a distinct file. Native-webhook fan-out needs all of them
        so every version gets a preview — the per-item analog of ``list_items``'
        per-version emission. The default returns the lone
        :meth:`resolve_item_to_remote_path` result (correct when an item has one
        version, and for Emby where versions are already separate item ids);
        :class:`PlexServer` and the Emby/Jellyfin base override to enumerate
        every version. ``version_item_id`` is the id off-media publishers key on
        (Jellyfin's per-version MediaSource GUID) and equals ``item_id`` when
        there is a single version.
        """
        path = self.resolve_item_to_remote_path(item_id)
        return [(item_id, path)] if path else []

    @property
    def path_mappings(self) -> list[dict[str, Any]]:
        """Per-server path mappings used to translate canonical paths
        into server-view paths during resolve / refresh fan-out.

        Subclasses backed by a :class:`ServerConfig` inherit the
        default, which reads ``self._config.path_mappings``. Stub
        servers used in tests can override directly.
        """
        cfg = getattr(self, "_config", None)
        return getattr(cfg, "path_mappings", None) or []

    def looks_up_item_id(self, *, if_unanswered: bool = True) -> bool:
        """Whether publishing asks this server for an item id by path, and so has to register the output under it.

        False by default: Plex and Emby publish without one. Only a server that answers True can be left waiting for
        a registration; for the others the id never comes, so the retry could not end.

        Args:
            if_unanswered: What to answer when the server didn't say whether it has what takes the registration.
        """
        return False

    def find_item_id(self, remote_path: str, *, library_ids: Collection[str] | None = None) -> str | None:
        """Inverse of :meth:`resolve_item_to_remote_path`, telling "not there" apart from "couldn't ask".

        Walks every server-view candidate of ``expand_path_mapping_candidates`` (which expands the path both ways
        through the server's ``path_mappings``) and returns the first hit of :meth:`_resolve_one_path`. This loop is
        the single source of truth for path-mapping translation during reverse lookup; subclasses implement only the
        per-path API call.

        Args:
            remote_path: Canonical absolute path of the file.
            library_ids: Search only these libraries. Intro & Credits passes the libraries that hold the file,
                because its library choice is separate from the preview opt-in. None keeps each server's
                default scope (Plex: the preview-enabled libraries).

        Returns:
            The item id, or None when the server doesn't have the file.

        Raises:
            ItemLookupError: No candidate was found and at least one couldn't be asked.
        """
        if not remote_path:
            return None
        # The server's own forms first, since that is where a mapped server stores the file.
        candidates = dict.fromkeys(
            [
                *apply_inverse_path_mappings(remote_path, self.path_mappings),
                *expand_path_mapping_candidates(remote_path, self.path_mappings),
            ]
        )
        return first_item_found(
            candidates, lambda candidate: self._resolve_one_path(candidate, library_ids=library_ids)
        )

    def resolve_remote_path_to_item_id(
        self, remote_path: str, *, library_ids: Collection[str] | None = None
    ) -> str | None:
        """:meth:`find_item_id` for callers that only need an id: None also when the server couldn't be asked.

        The dispatcher then skips publishers that need an item id, and the retry asks again.
        """
        try:
            return self.find_item_id(remote_path, library_ids=library_ids)
        except ItemLookupError as exc:
            logger.warning("Couldn't ask {} for {}: {}", self.name, remote_path, redact_secrets(str(exc)))
            return None

    def _resolve_one_path(self, server_view_path: str, *, library_ids: Collection[str] | None = None) -> str | None:
        """Subclass hook: server-view path → item id, or ``None`` on miss.

        Default returns ``None``. Plex overrides it with its ``type=`` and
        ``file=`` query. Emby and Jellyfin share a caching override and
        replace the lookup under it,
        ``_uncached_resolve_remote_path_to_item_id`` (Emby's
        ``Path=<exact>`` filter, Jellyfin's
        ``MediaPreviewBridge/ResolvePath``). Each gets one already-translated
        path. ``library_ids`` is the caller's library scope (see
        :meth:`resolve_remote_path_to_item_id`).

        Raises:
            ItemLookupError: The server couldn't be asked about this path.
        """
        del server_view_path, library_ids
        return None

    def forget_silence(self) -> None:
        """Have the next requests sent even though one got no answer a moment ago, for a file that depends on them."""
        return None

    def register_preview(self, item_id: str) -> bool:
        """Have the server add the preview saved for ``item_id``, on a server that has to be told.

        Returns:
            False when the request got no answer (or wasn't sent to a server that stopped answering) or a server
            error, so it has to be sent again. True otherwise, also where there is nothing to add.
        """
        del item_id
        return True

    def trigger_refresh(
        self,
        *,
        item_id: str | None,
        remote_path: str | None,
        deleted_paths: list[str] | None = None,
    ) -> bool:
        """Notify the server about media or sidecar changes.

        For path-based scan-nudges, fires :meth:`_trigger_path_refresh`
        once per mapped candidate. Multi-disk installs that map a
        single canonical root onto multiple server-view mounts get one
        nudge per mount — Plex has done this since the targeted-scan
        feature shipped, and the unified path here means Emby and
        Jellyfin inherit the same behaviour.

        For item-based metadata refresh, fires
        :meth:`_trigger_item_refresh` once. Both hooks are best-effort:
        per-candidate exceptions are swallowed and logged so a single
        transient HTTP failure can't suppress the rest of the fan-out.
        A request that gets no answer (:data:`NO_ANSWER_ERRORS`) is the
        exception: nothing more is sent, since each further request
        would wait out another timeout.

        ``deleted_paths`` is the list of source paths that no longer
        exist (typical Radarr/Sonarr upgrade — old release deleted,
        new release imported). Each path is fanned out through
        :meth:`_trigger_path_deleted` so the server drops the stale
        library entry instead of waiting for its own filesystem
        monitor / scheduled scan to notice the deletion.

        Returns:
            True when the server was asked to scan ``remote_path``. Never raises.
        """
        requested = False
        try:
            if remote_path:
                for candidate in expand_path_mapping_candidates(remote_path, self.path_mappings):
                    try:
                        requested = self._trigger_path_refresh(candidate) or requested
                    except (*NO_ANSWER_ERRORS, ServerNoAnswerError):
                        raise
                    except Exception as exc:
                        logger.warning("Scan-nudge failed on {} for {}: {}", self.name, candidate, exc)
            self._announce_deleted_paths(deleted_paths or [])
            if item_id:
                try:
                    self._trigger_item_refresh(item_id)
                except (*NO_ANSWER_ERRORS, ServerNoAnswerError):
                    raise
                except Exception as exc:
                    logger.warning("Item refresh failed on {} for item {}: {}", self.name, item_id, exc)
        except (*NO_ANSWER_ERRORS, ServerNoAnswerError) as exc:
            logger.warning(
                "{} didn't answer, so it was sent nothing more about {}: {}",
                self.name,
                remote_path or item_id,
                redact_secrets(f"{type(exc).__name__}: {exc}"),
            )
        return requested

    def _announce_deleted_paths(self, deleted_paths: list[str]) -> None:
        """Tell the server about each of ``deleted_paths`` that is gone from disk, under every mapped path.

        Raises:
            requests.RequestException: One of :data:`NO_ANSWER_ERRORS`; nothing more is sent.
        """
        for old in deleted_paths:
            if not old:
                continue
            # Skip "deletions" where the file still exists. Radarr's
            # ``deletedFiles[]`` for an in-place upgrade (same path,
            # new content) lists the path of the file that was
            # overwritten — telling the server it's deleted would
            # drop a library entry that should stay. Same guard the
            # cleanup function uses.
            try:
                if os.path.exists(old):
                    logger.debug("Deleted-path nudge: skipping {!r}: still exists on disk.", old)
                    continue
            except OSError:
                continue
            for candidate in expand_path_mapping_candidates(old, self.path_mappings):
                # Per-mount safety check — a path-mapping fan-out
                # could surface a candidate that maps to a live file
                # on a different mount. Stat each candidate before
                # nudging the server.
                try:
                    if os.path.exists(candidate):
                        logger.debug(
                            "Deleted-path nudge on {}: candidate {!r} still exists; skipping.",
                            self.name,
                            candidate,
                        )
                        continue
                except OSError:
                    continue
                # Skip if this exact path was already announced this job-run
                # — the job-wide deletedFiles[] list is forwarded to every
                # imported item, so without this each deletion fires once
                # per file (the O(files × deletions) notify storm).
                if not self._claim_deleted_notification(candidate):
                    continue
                try:
                    self._trigger_path_deleted(candidate)
                except (*NO_ANSWER_ERRORS, ServerNoAnswerError):
                    raise
                except Exception as exc:
                    logger.warning("Deleted-path nudge failed on {} for {}: {}", self.name, candidate, exc)

    def _trigger_path_refresh(self, server_view_path: str) -> bool:
        """Subclass hook: nudge the server to scan a single path.

        Default asks nothing. Subclasses override with their
        vendor-specific scan-nudge call (Plex
        ``/library/sections/{key}/refresh?path=…``, Emby/Jellyfin
        ``/Library/Media/Updated``).

        Returns:
            True when the server was asked to scan.
        """
        del server_view_path
        return False

    def _trigger_path_deleted(self, server_view_path: str) -> None:
        """Subclass hook: tell the server an old path is gone.

        Default is a no-op (Plex's targeted partial-scan on the *new*
        path naturally also re-checks the surrounding folder, so a
        separate deletion nudge isn't required there).

        Emby and Jellyfin override with ``POST /Library/Media/Updated``
        carrying ``UpdateType:"Deleted"`` so the server drops the
        stale library row immediately instead of waiting for its
        filesystem monitor or the next scheduled scan.
        """
        del server_view_path

    def _trigger_item_refresh(self, item_id: str) -> None:
        """Subclass hook: refresh metadata for a single item id.

        Default is a no-op. Subclasses override with the vendor's
        per-item refresh call (Emby/Jellyfin ``/Items/{id}/Refresh``;
        Plex has no equivalent and inherits the default).
        """
        del item_id

    def refresh_if_file_changed(self, item_id: str, canonical_path: str) -> None:
        """Let the server catch up on a changed file before new previews are written for it.

        Default is a no-op. Jellyfin overrides it: its first refresh after a file changes deletes the item's
        trickplay, so new tiles written before that refresh would be lost.

        Args:
            item_id: The server's id for the file's item.
            canonical_path: The file's path, for the job log.
        """
        del item_id, canonical_path

    @abstractmethod
    def parse_webhook(self, payload: dict[str, Any], headers: dict[str, str]) -> WebhookEvent | None:
        """Normalise a vendor-specific webhook payload to a :class:`WebhookEvent`.

        Returns ``None`` when the payload is not relevant to this tool
        (e.g. playback events). The caller passes the body already parsed.
        """

    def get_external_ids(self, item_id: str) -> dict[str, Any] | None:
        """Return tmdb/imdb/tvdb ids plus season/episode for an item (series ids for episodes).

        Default: unsupported → None. Vendors override.
        """
        return None

    def check_settings_health(self) -> list[HealthCheckIssue]:
        """Return a list of mis-configured settings on this server.

        Used by the Edit-Server modal's health-check panel to surface
        per-library settings the user should flip for the preview
        pipeline to work optimally — e.g. Jellyfin's
        ``EnableTrickplayImageExtraction`` (must be true or our sidecar
        trickplay is invisible) or ``EnableRealtimeMonitor`` (off →
        new files require a manual scan-nudge to be discovered).

        Empty list means "all good". A non-empty list is rendered with
        a per-issue severity badge and a single "Fix all" button that
        calls :meth:`apply_recommended_settings`.

        Default returns an empty list — concrete server clients
        override when they have settings worth checking.

        Raises:
            Exception: The settings couldn't be read. An empty list is never "couldn't check".
        """
        return []

    def get_vendor_extraction_status(self) -> dict[str, int]:
        """Report current per-library state of vendor-side preview generation.

        Drives the "Stop this server from generating previews itself"
        panel — without this probe the UI has to render both Disable and
        Re-enable buttons regardless of state, which is noisy when one
        of them would be a no-op. Returns:

        .. code-block:: python

            {
                "extracting_count": int,   # libraries where the server IS generating
                "stopped_count":  int,     # libraries where it ISN'T (recommended state)
                "skipped_count":  int,     # libraries whose setting couldn't be read
                "total":          int,
            }

        Default returns zeros — concrete server clients override.

        Raises:
            Exception: The libraries couldn't be read. Zeros never stand for a failed read.
        """
        return {"extracting_count": 0, "stopped_count": 0, "skipped_count": 0, "total": 0}

    def apply_recommended_settings(self, flags: list[str] | None = None) -> dict[str, str]:
        """Flip the ``flag``s named in ``check_settings_health`` to their recommended values.

        Args:
            flags: Restrict to the named flag list, or ``None`` for "every
                fixable issue currently surfaced by ``check_settings_health``".

        Returns:
            Dict mapping ``"<library_id>:<flag>"`` (or ``":<flag>"`` for
            server-wide settings) to ``"ok"`` on success or an error
            message string on failure. Same envelope shape as the existing
            ``set_vendor_extraction`` family of helpers so the UI can
            render a per-row outcome.
        """
        del flags  # unused in base; override
        return {}

    @classmethod
    def destructive_confirm_phrase(cls, flag: str, value: Any) -> str | None:
        """Return the typed-phrase required to set ``flag`` to ``value``, or None.

        Vendors override to declare which (flag, value) pairs are
        destructive and need a typed acknowledgement before
        :meth:`apply_flag_values` accepts them. Route handlers call
        this for every ``set`` row; when non-None, the request body
        MUST carry a matching ``confirm: {<flag>: <phrase>}`` entry or
        the request is rejected. This is the server-side enforcement
        of the UI's type-to-confirm modal — UI is UX gloss; this
        map is the security boundary.

        Default: no flags require typed confirmation. Plex / Emby
        flag flips are reversible and don't need it; only Jellyfin's
        destructive prune flag does.
        """
        del flag, value
        return None

    def settable_flags(self) -> frozenset[str]:
        """The settings :meth:`apply_flag_values` may write; every one of them is a boolean."""
        return frozenset()

    def apply_flag_values(self, targets: list[FlagTarget]) -> dict[str, str]:
        """Set each ``(flag, value)`` pair to its explicit value across libraries.

        The per-check toggle UX needs BOTH directions — a user can turn a
        flag off as well as on. :meth:`apply_recommended_settings` only
        flips toward the recommended value; this method carries explicit
        booleans in each ``FlagTarget`` so disabling is a first-class
        operation with the same envelope.

        Args:
            targets: List of ``{flag, value, library_ids}`` rows. Omitting
                ``library_ids`` (or passing ``None``) means "every library
                this vendor supports for that flag"; server-wide flags
                (e.g. Plex prefs) ignore ``library_ids`` entirely.

        Returns:
            Same ``{"<library_id>:<flag>": "ok"|"error: ..."}`` shape as
            :meth:`apply_recommended_settings` so the UI can render a
            per-row outcome identically. Server-wide flags key under
            ``":<flag>"`` (empty library_id segment).
        """
        del targets  # unused in base; override
        raise NotImplementedError(f"{type(self).__name__} does not support apply_flag_values")

    def previews_readiness(self) -> dict[str, Any]:
        """Unified readiness-probe payload for the "Previews readiness" card.

        Returns a single envelope the UI walks to render the unified
        readiness card:

        .. code-block:: python

            {
              "vendor": "plex" | "emby" | "jellyfin",
              "overall_ok": bool,
              "sections": [
                {
                  "id": str,            # e.g. "connection", "library_settings"
                  "title": str,
                  "ok": bool,
                  "severity": "critical" | "recommended" | "info",
                  "checks": [
                    {
                      "id": str,           # stable; drives toggle args + anchor
                      "label": str,
                      "tooltip": str,      # one-liner for the ⓘ hover
                      "ok": bool,
                      "severity": str,
                      "current": Any,
                      "recommended": Any,  # None for read-only checks
                      "actions": {         # absent key = hide that toggle
                        "enable":  {"action": str, "args": dict, "confirm": ... | None},
                        "disable": {"action": str, "args": dict, "confirm": ... | None},
                      },
                      "reason": str | None,
                      "meta": dict,
                      # Optional:
                      "explanation": str,  # HTML behind the ⓘ
                      "fix_action": str,   # the ``actions`` key that fixes the row
                      "fix_label": str,    # the fix button's text
                      "fix_where": str,    # fixed elsewhere: "app", "agent" or "node"
                      "bulk": bool,        # False leaves it out of "fix all"
                      "help_url": str,     # a page in this app
                      "help_label": str,
                      "note": dict,        # {text, tooltip, button, action}
                    },
                    ...
                  ]
                },
                ...
              ]
            }

        ``confirm`` is ``None`` for safe toggles; for destructive cases
        it's ``{"kind": "button"|"type", "phrase": str, "body": str}``
        so the frontend's confirm modal is driven by data, not by
        frontend heuristics. Subclasses emit the sections relevant to
        their vendor.

        Two rules the card's frontend imposes on every emitted check:

        * Info rows are hidden unless ``informational: True`` explicitly
          makes a current server setting visible in "All good". Such a row
          can expose an optional action with ``optional_action`` (an actions
          key) and ``optional_label``, without recommending a different value.
          Other passing health checks use ``severity: "recommended"`` and
          ``ok: True``.
        * The plugin install controls key on ``section.id == "plugin"``
          and read that section's FIRST check's ``current``, which is
          ``"not installed"`` or a version string. A vendor adding
          plugin rows keeps both conventions.

        Intro & Credits rows follow the same envelope and are built in
        :mod:`media_preview_generator.markers.readiness` from the facts
        the server Edit tab already computed — never a second probe,
        except Plex's per-library detection switches (read fresh so the
        row reflects a switch flipped after the Edit tab last asked) —
        and never at all for a server with the feature switched off
        (which gets one row saying so).

        Default raises ``NotImplementedError``. Concrete subclasses
        override.
        """
        raise NotImplementedError(f"{type(self).__name__} does not implement previews_readiness")


@dataclass
class ServerConfig:
    """Persisted configuration for a single media server.

    This is the JSON-serialisable shape stored under ``media_servers`` in
    ``settings.json``. Concrete server clients are constructed from this by
    the server registry; the dataclass itself contains no live HTTP state.

    Attributes:
        id: Locally generated UUID — stable identifier for this entry,
            used in URLs and per-server fan-out routing.
        server_identity: Server-reported unique identifier captured at
            test-connection time (Plex ``machineIdentifier``,
            Emby/Jellyfin ``ServerId``). Populated when the server probe
            succeeds; the universal webhook router compares it against
            the identifier embedded in inbound vendor payloads to route
            to the right configured server when more than one of the
            same vendor is configured.
    """

    id: str
    type: ServerType
    name: str
    enabled: bool
    url: str
    auth: dict[str, Any]
    verify_ssl: bool = True
    timeout: int = DEFAULT_SERVER_TIMEOUT
    libraries: list[Library] = field(default_factory=list)
    path_mappings: list[dict[str, Any]] = field(default_factory=list)
    # Per-server exclusion rules — same shape as the legacy global
    # ``exclude_paths`` setting (list of ``{"value": str, "type": "path"|"regex"}``).
    # Each server can have its own; "Apply to all servers" in the UI copies
    # one server's list to the others.
    exclude_paths: list[dict[str, Any]] = field(default_factory=list)
    output: dict[str, Any] = field(default_factory=dict)
    server_identity: str | None = None
    # Intro & Credits per-server block; validated by markers.settings.validate_server.
    markers: dict[str, Any] = field(default_factory=dict)
    # Plex loudness per-server block; validated by loudness.settings.validate_server_loudness.
    loudness: dict[str, Any] = field(default_factory=dict)
    # Plex voice activity per-server block; validated by voice.settings.validate_server_voice.
    voice: dict[str, Any] = field(default_factory=dict)

    @property
    def saves_beside_the_video(self) -> bool:
        """Whether this server's previews go into the media folder: always for Emby, by default for Jellyfin."""
        if self.type is ServerType.JELLYFIN:
            return bool((self.output or {}).get("save_with_media", True))
        return self.type is ServerType.EMBY
