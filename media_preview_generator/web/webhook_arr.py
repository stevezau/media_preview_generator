"""Reading Radarr, Sonarr and Sportarr payloads, and the titles shown for a file."""

import os
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, cast

from ..utils import normalise_server_path
from .webhook_batching import (
    dedupe_normalised_paths,
    pending_lock,
    remember_import_file_event,
    reported_by_import_file_event,
    was_recently_dispatched,
)


def as_dict(value: object) -> dict:
    """Return value if dict-like, otherwise an empty dict."""
    return value if isinstance(value, dict) else {}


def _combine_path(base_path: str, relative_path: str) -> str:
    """Combine base and relative paths into a normalized absolute-ish path."""
    if not base_path or not relative_path:
        return ""
    return normalise_server_path(os.path.join(base_path, relative_path))


def _entry_path(entry: object, folder: object) -> str:
    """The file a payload entry names: its ``path``, else its ``relativePath`` inside ``folder``; "" when neither."""
    entry = as_dict(entry)
    absolute = str(entry.get("path") or "").strip()
    if absolute:
        return absolute
    return _combine_path(str(folder or "").strip(), str(entry.get("relativePath") or "").strip())


def _extract_radarr_file_path(payload: dict) -> str:
    """Extract a target file path from a Radarr Download webhook payload."""
    return _entry_path(payload.get("movieFile"), as_dict(payload.get("movie")).get("folderPath"))


def _extract_radarr_deleted_paths(payload: dict) -> list[str]:
    """Extract paths of files Radarr replaced during a Download upgrade.

    On upgrade events Radarr's ``Download`` webhook carries a top-level
    ``deletedFiles`` array — each entry has ``path`` (absolute) or
    ``relativePath`` (combined with ``movie.folderPath``). Some forks
    additionally include ``movieFile.previousFile`` with the same shape.

    Returns a list of unique normalised absolute paths in stable order.
    Missing / malformed entries are silently skipped — webhook payloads
    from older versions and forks can omit fields without warning, and
    blowing up on those would lose the legitimate new-file processing
    that this Download event is *primarily* about.
    """
    folder_path = as_dict(payload.get("movie")).get("folderPath")
    raw_deleted = payload.get("deletedFiles")
    entries = list(raw_deleted) if isinstance(raw_deleted, list) else []
    # Some Radarr forks (and the older v3 ``OnDownload`` template)
    # surface the replaced file under ``movieFile.previousFile`` instead.
    entries.append(as_dict(payload.get("movieFile")).get("previousFile"))
    return dedupe_normalised_paths([_entry_path(entry, folder_path) for entry in entries])


def _extract_sonarr_file_path(payload: dict) -> str:
    """Extract a target file path from a Sonarr/Sportarr Download webhook payload.

    Checks (in order):
    1. ``episodeFile.path``  (standard Sonarr)
    2. ``series.path`` + ``episodeFile.relativePath``  (Sonarr fallback)
    3. ``filePath``  (Sportarr flat payload)
    """
    path = _entry_path(payload.get("episodeFile"), as_dict(payload.get("series")).get("path"))
    # Sportarr uses a flat filePath key at the root level
    return path or str(payload.get("filePath") or "").strip()


def _sonarr_file_list_paths(payload: dict, key: str) -> list[str]:
    """Paths of the episode files a Sonarr payload lists under ``key``.

    Each entry has ``path`` or ``relativePath`` (combined with ``series.path``). Returns unique normalised paths in
    stable order; malformed entries are silently skipped (see :func:`_extract_radarr_deleted_paths` for the rationale).
    """
    series_path = as_dict(payload.get("series")).get("path")
    raw_files = payload.get(key)
    entries = raw_files if isinstance(raw_files, list) else []
    return dedupe_normalised_paths([_entry_path(entry, series_path) for entry in entries])


def _extract_sonarr_deleted_paths(payload: dict) -> list[str]:
    """Extract paths of episode files Sonarr replaced during a Download upgrade.

    Sonarr's ``Download`` event carries the same ``deletedFiles`` array
    shape as Radarr — each entry has ``path`` or ``relativePath``
    (combined with ``series.path``).
    """
    return _sonarr_file_list_paths(payload, "deletedFiles")


def _extract_sonarr_import_complete_paths(payload: dict) -> list[str]:
    """Extract the file paths of Sonarr's "Import Complete" event.

    Sonarr v4 sends it once per import, right after the per-file ``Download`` events (one per episode file). It
    reuses ``eventType: "Download"`` but has no ``episodeFile``: every imported file is listed under
    ``episodeFiles[]`` instead, in the same shape as ``deletedFiles``.

    Returns:
        Unique normalised paths; empty when the payload has no usable ``episodeFiles``.
    """
    return _sonarr_file_list_paths(payload, "episodeFiles")


@dataclass(frozen=True)
class ArrEvent:
    """What a Radarr or Sonarr-compatible webhook says, however its URL goes on to schedule it.

    Attributes:
        event_type: The payload's ``eventType``.
        about_new_file: Whether the event announces an imported file; no other event queues anything.
        title: The movie, or the series plus episode codes ("Unknown" when the payload names neither).
        titled: Whether ``title`` came from the payload.
        paths: The imported files, normalised.
        deleted_paths: The files an upgrade replaced.
        file_ids: The *arr's file id of each imported path that has one.
        download_id: Sonarr's ``downloadId``, which ties an Import Complete to its per-file events.
        import_complete: Whether this is Sonarr's "Import Complete" summary of several files.
    """

    event_type: str
    about_new_file: bool
    title: str = "Unknown"
    titled: bool = False
    paths: list[str] = field(default_factory=list)
    deleted_paths: list[str] = field(default_factory=list)
    file_ids: dict[str, str] = field(default_factory=dict)
    download_id: str = ""
    import_complete: bool = False


class Grouping(StrEnum):
    """How an address turns the files of its deliveries into jobs.

    Attributes:
        BATCHED: Files from one sender join one job, and each new file restarts its wait (the Radarr, Sonarr,
            Sportarr, custom and Plex addresses).
        PER_FILE: Each file or version gets its own job and wait, and later deliveries leave it alone (the
            ``/incoming`` and ``/server/<id>`` addresses).
    """

    BATCHED = "batched"
    PER_FILE = "per_file"


@dataclass(frozen=True)
class Resolution:
    """What a webhook delivery asks for, whichever address it came to.

    Attributes:
        files: ``(canonical_path, {server_id: item_id})`` per file; empty when nothing is to be queued.
        reason: Why nothing is queued.
        history_status: The webhook history's status for that.
        relevant: False for an event that isn't about new media (playback and the like), which is left out of the
            history and the log: every Play in Plex would fill them.
        title: The title the payload names, for the job.
        deleted_paths: Files an upgrade replaced.
        file_ids: The *arr's file id of each file that has one.
        arr_event: The Sonarr or Radarr event the files came from.
        one_job: Whether all files go into one job (a whole show or season) rather than one each.
        noun: What the files are to each other, for the answer to several jobs.
        looked_up: The sender named an item by its id, and the paths came from the server. The answer leaves them out:
            whoever holds the webhook secret could otherwise list a library by counting through the ids.
    """

    files: list[tuple[str, dict[str, str]]] = field(default_factory=list)
    reason: str = ""
    history_status: str = "ignored"
    relevant: bool = True
    title: str | None = None
    deleted_paths: list[str] = field(default_factory=list)
    file_ids: dict[str, str] = field(default_factory=dict)
    arr_event: ArrEvent | None = None
    one_job: bool = False
    noun: str = "version"
    looked_up: bool = False


def _file_ids(entries: list[tuple[str, object]]) -> dict[str, str]:
    """``{normalised path: file id}`` for the ``(path, payload entry)`` pairs whose entry has an ``id``."""
    return {
        normalised: str(file_id)
        for path, entry in entries
        if (normalised := normalise_server_path(path)) and (file_id := as_dict(entry).get("id"))
    }


def read_radarr_event(data: dict) -> ArrEvent:
    """Read a Radarr webhook payload."""
    event_type = str(data.get("eventType", "")).strip()
    if event_type != "Download":
        return ArrEvent(event_type, about_new_file=False)
    title = str(as_dict(data.get("movie")).get("title", "")).strip()
    return ArrEvent(
        event_type,
        about_new_file=True,
        title=title or "Unknown",
        titled=bool(title),
        paths=dedupe_normalised_paths([_extract_radarr_file_path(data)]),
        deleted_paths=_extract_radarr_deleted_paths(data),
        file_ids=_file_ids([(_extract_radarr_file_path(data), data.get("movieFile"))]),
    )


def read_sonarr_event(data: dict) -> ArrEvent:
    """Read a Sonarr or Sportarr webhook payload."""
    event_type = str(data.get("eventType", "")).strip()
    if event_type not in ("Download", "OnDownload"):
        return ArrEvent(event_type, about_new_file=False)
    # Sportarr uses eventTitle / instanceName instead of series.title
    series_title = next(
        (
            text
            for value in (as_dict(data.get("series")).get("title"), data.get("eventTitle"), data.get("instanceName"))
            if (text := str(value or "").strip())
        ),
        "",
    )
    paths = dedupe_normalised_paths([_extract_sonarr_file_path(data)])
    import_complete = False
    files = [(path, data.get("episodeFile")) for path in paths]
    if not paths:
        paths = _extract_sonarr_import_complete_paths(data)
        import_complete = bool(paths)
        series_path = as_dict(data.get("series")).get("path")
        entries = data.get("episodeFiles")
        files = [(_entry_path(entry, series_path), entry) for entry in (entries if isinstance(entries, list) else [])]
    return ArrEvent(
        event_type,
        about_new_file=True,
        title=_format_sonarr_episode_title(series_title or "Unknown", data.get("episodes")),
        titled=bool(series_title),
        paths=paths,
        deleted_paths=_extract_sonarr_deleted_paths(data),
        file_ids=_file_ids(files),
        download_id=str(data.get("downloadId") or "").strip(),
        import_complete=import_complete,
    )


def new_import_paths(source: str, server_id: str | None, event: ArrEvent) -> list[str]:
    """The files of a Sonarr event that still need a job.

    With "On File Import" on too, Sonarr sends one event per file and then the "Import Complete" summary. A summary's
    file is already covered when a per-file event of the same download got a job for it in the last few hours (a slow
    season pack reports its first files long before the summary), or when it was dispatched within the dedup window.

    Args:
        source: ``"sonarr"`` or ``"sportarr"``.
        server_id: The server the webhook URL names, if any.
        event: The event as read from the payload.

    Returns:
        The paths to schedule; for a per-file event, all of its paths.
    """
    if not event.import_complete:
        return event.paths
    with pending_lock:
        return [
            path
            for path in event.paths
            if not was_recently_dispatched(source, server_id, path, event.file_ids.get(path, ""))
            and not (event.download_id and reported_by_import_file_event(source, server_id, event.download_id, path))
        ]


def remember_queued_import_files(source: str, server_id: str | None, event: ArrEvent) -> None:
    """After a per-file import event was scheduled, note the files that have a job, for its Import Complete.

    A file that got no job (nothing to queue, or the job couldn't be created) is not in the dedup table and is left
    out, so the summary looks at it again.
    """
    if event.import_complete or not event.download_id:
        return
    with pending_lock:
        for path in event.paths:
            if was_recently_dispatched(source, server_id, path, event.file_ids.get(path, "")):
                remember_import_file_event(source, server_id, event.download_id, path)


def resolve_arr_event(kind: str, payload: dict[str, Any], pin: str | None) -> Resolution:
    """What a Sonarr or Radarr payload asks for: its events, paths and Import Complete handling."""
    event = read_radarr_event(payload) if kind == "radarr" else read_sonarr_event(payload)
    if not event.about_new_file:
        return Resolution(reason=f"Ignored event: {event.event_type}", arr_event=event)
    if not event.paths:
        return Resolution(
            reason="payload did not carry a usable file path",
            history_status="ignored_no_path",
            title=event.title if event.titled else None,
            arr_event=event,
        )
    paths = new_import_paths(kind, pin, event)
    if not paths:
        return Resolution(reason="every file already has a job", relevant=False, arr_event=event)
    return Resolution(
        files=[(path, {}) for path in paths],
        title=event.title if event.titled else None,
        deleted_paths=[] if event.import_complete else event.deleted_paths,
        file_ids=event.file_ids,
        arr_event=event,
        noun="file",
    )


def _format_sonarr_episode_title(series_title: str, episodes: object) -> str:
    """Build display title for Sonarr episode(s): 'Show Name S01E05' or 'Show Name S01E05, S01E06'.

    Args:
        series_title: Series name from payload.
        episodes: List of episode dicts with seasonNumber/episodeNumber, or non-list for series only.

    Returns:
        Series title with SxxExx suffix when episode data is present.

    """
    if not series_title:
        series_title = "Unknown"
    episode_list = episodes if isinstance(episodes, list) and episodes else []
    if not episode_list:
        return series_title.strip()

    parts = []
    for ep in episode_list:
        ep_dict = as_dict(ep)
        s = ep_dict.get("seasonNumber")
        e = ep_dict.get("episodeNumber")
        if s is not None and e is not None:
            try:
                parts.append(f"S{int(s):02d}E{int(e):02d}")
            except (TypeError, ValueError):
                pass
    if not parts:
        return series_title.strip()
    return f"{series_title.strip()} {', '.join(parts)}"


def format_plex_title_from_metadata(metadata: dict) -> str | None:
    """Build a descriptive job title from a Plex webhook Metadata dict.

    Episodes return ``"Show - SxxExx - Episode Title"`` (or just
    ``"Show - SxxExx"`` when the episode title is blank or the generic
    ``"Episode N"`` placeholder Plex uses for shows without canonical titles).
    Movies return ``"Title (Year)"`` (or bare title if year is missing).
    Returns ``None`` when required fields are absent so the caller can fall
    back to a ratingKey lookup or the raw ``metadata.title``.
    """
    if not isinstance(metadata, dict):
        return None
    item_type = str(metadata.get("type", "")).strip().lower()

    if item_type == "episode":
        show = str(metadata.get("grandparentTitle", "")).strip()
        if not show:
            return None
        try:
            season_num = int(cast(Any, metadata.get("parentIndex")))
            episode_num = int(cast(Any, metadata.get("index")))
        except (TypeError, ValueError):
            return None
        season_episode = f"S{season_num:02d}E{episode_num:02d}"
        ep_title = str(metadata.get("title", "")).strip()
        tautology = f"episode {episode_num}"
        if not ep_title or ep_title.lower() == tautology:
            return f"{show} - {season_episode}"
        return f"{show} - {season_episode} - {ep_title}"

    if item_type == "movie":
        title = str(metadata.get("title", "")).strip()
        if not title:
            return None
        year = metadata.get("year")
        try:
            year_int = int(year) if year is not None else None
        except (TypeError, ValueError):
            year_int = None
        if year_int:
            return f"{title} ({year_int})"
        return title

    return None
