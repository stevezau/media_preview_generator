"""Publishes one file's frames to one server, and tells that server about the preview on disk."""

from __future__ import annotations

import os
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, cast

import requests
from loguru import logger

from ..output import BifBundle
from ..output.base import OutputAdapter
from ..output.journal import clear_meta, outputs_have_content, write_meta
from ..output.plex_hash import SourceFileChangedError, get_source_fingerprint, same_source
from ..servers.base import MediaServer, ServerType, chapter_thumbnails_on
from ..servers.ownership import find_library_matches
from ..servers.plex_scheduled_jobs import cached_settings, held_jobs, job_names, window_open, window_text
from . import plex_held_rereads
from .plex_refresh import enqueue_plex_refresh, plex_refresh_asked
from .preview_sources import outputs_fresh
from .publish_results import PublisherResult, PublisherStatus

if TYPE_CHECKING:
    from ..servers.plex import PlexServer

# What an adapter or a server call raises when a publish fails. Anything else is a bug and propagates.
_PUBLISH_ERRORS = (TypeError, ValueError, OSError, RuntimeError, requests.RequestException)


def _plex_library_id(server: PlexServer, canonical_path: str) -> str | None:
    """The Plex library holding this file, from the saved library folders; None when none is known."""
    config = server.server_config
    if config is None:
        return None
    matches = [m for m in find_library_matches(canonical_path, [config]) if m.server_id == server.id]
    return matches[0].library_id if matches else None


def _log_held_refresh(server: PlexServer, canonical_path: str, library_id: str | None) -> bool:
    """Tell the job log when Plex's scheduled jobs make the app wait for its maintenance window; True when it did.

    Uses only settings the refresh worker has already read, so a slow or offline Plex never stalls publishing.
    """
    settings = cached_settings(server.id)
    if settings is None or window_open(settings, datetime.now()) or chapter_thumbnails_on(server.server_config):
        return False
    jobs = held_jobs(settings, library_id)
    if not jobs:
        return False
    logger.info(
        "{}: Plex runs {} as a scheduled task, so it shows this preview during Plex's maintenance window ({}).",
        os.path.basename(canonical_path),
        job_names(jobs),
        window_text(settings),
    )
    return True


def _refresh_after_publish(
    server: MediaServer,
    item_id: str | None,
    canonical_path: str,
    deleted_paths: list[str] | None,
    *,
    new_output: bool = False,
) -> bool:
    """Ask the server to pick up previews; for Plex, only for new output or a file Plex doesn't show previews for."""
    if server.type is ServerType.PLEX:
        plex = cast("PlexServer", server)
        if new_output:
            library_id = _plex_library_id(plex, canonical_path)
            _log_held_refresh(plex, canonical_path, library_id)
            if not enqueue_plex_refresh(plex, canonical_path, item_id, library_id=library_id):
                plex_held_rereads.hold(plex.id, canonical_path, item_id=item_id, library_id=library_id)
            return True
        target = plex.unshown_item(canonical_path, item_id)
        if target is None or plex_refresh_asked(server.id, canonical_path, target):
            return False
        # True for a held re-read too: chapters must wait for the Analyze the maintenance-window flush sends.
        if plex_held_rereads.is_held(server.id, canonical_path):
            return True
        library_id = _plex_library_id(plex, canonical_path)
        queued = enqueue_plex_refresh(plex, canonical_path, target, library_id=library_id, quiet=True)
        if not queued:
            plex_held_rereads.hold(plex.id, canonical_path, item_id=target, library_id=library_id)
        if not _log_held_refresh(plex, canonical_path, library_id) and queued:
            logger.info(
                "{} isn't showing the previews for {} yet; asking it to re-read the file", server.name, canonical_path
            )
        # True for one held because the queue is full too: chapters must wait for that Analyze.
        return True
    if new_output:
        # A new preview is announced even to a server that was silent a moment ago: nothing would retry it.
        server.forget_silence()
    try:
        server.trigger_refresh(item_id=item_id, remote_path=canonical_path, deleted_paths=deleted_paths)
    except Exception as exc:
        logger.debug("trigger_refresh failed for {}: {}", server.name, exc)
    return False


def already_current_result(
    server: MediaServer,
    adapter: OutputAdapter,
    item_id: str | None,
    output_paths: list[Path],
    canonical_path: str,
    deleted_paths: list[str] | None,
    lookup_error: str | None = None,
    awaiting_registration: bool = False,
) -> PublisherResult:
    """The row of a server whose preview is on disk and current, telling the server only what it still needs.

    Nothing was written, so Emby and Jellyfin without the plugin have nothing new to read unless a replaced file was
    deleted. Plex is asked when it doesn't show the preview yet, and Jellyfin with the plugin so that a preview saved
    before it indexed the file gets registered.

    Args:
        server: The server that owns the output.
        adapter: The server's preview format.
        item_id: The server's id for the file, when known.
        output_paths: The current outputs.
        canonical_path: The source file.
        deleted_paths: Files an upgrade webhook reports as deleted.
        lookup_error: Why the server couldn't be asked for the file, when it couldn't.
        awaiting_registration: This is a retry of a preview the server hasn't registered yet.

    Returns:
        ``PUBLISHED_PENDING_REGISTRATION`` when the server still has to index the file, or a retry couldn't register
        it (so it is retried), else ``SKIPPED_OUTPUT_EXISTS``.
    """
    # For a scan: only a plugin known to be there, on a server that answers, or with Jellyfin down every current file
    # would wait and be retried. A file already waiting keeps waiting until the server says it has it.
    needs_registration = server.looks_up_item_id(if_unanswered=awaiting_registration)
    registered = not needs_registration or (item_id is not None and server.register_preview(item_id))
    refresh_requested = False
    if server.type is ServerType.PLEX or needs_registration or deleted_paths:
        refresh_requested = _refresh_after_publish(server, item_id, canonical_path, deleted_paths)
    if needs_registration and (item_id is None or (awaiting_registration and not registered)):
        status = PublisherStatus.PUBLISHED_PENDING_REGISTRATION
        if lookup_error and item_id is None:
            why = f"couldn't be asked for the file ({lookup_error})"
        elif item_id is None:
            why = "hasn't indexed the file yet"
        else:
            why = "couldn't add it yet"
        message = f"{server.name} already has this preview but {why}. It will be retried."
    else:
        status = PublisherStatus.SKIPPED_OUTPUT_EXISTS
        message = "The preview is already up to date"
    return PublisherResult(
        server_id=server.id,
        server_name=server.name,
        adapter_name=adapter.name,
        status=status,
        output_paths=output_paths,
        message=message,
        frame_source="output_existed",
        plex_refresh_requested=refresh_requested,
    )


def publish_one(
    server: MediaServer,
    adapter: OutputAdapter,
    bundle: BifBundle,
    item_id: str | None,
    *,
    skip_if_exists: bool,
    frame_source: str = "extracted",
    deleted_paths: list[str] | None = None,
    lookup_error: str | None = None,
    awaiting_registration: bool = False,
) -> PublisherResult:
    """Run one publisher; convert *expected* failures into a :class:`PublisherResult`.

    Only catches the runtime/IO/network/value exceptions adapters
    legitimately raise in their published contract. Programming errors
    (AttributeError, AssertionError, etc.) propagate so genuine bugs
    surface as test failures or 5xx responses instead of silently
    becoming a per-publisher ``FAILED`` row.

    ``frame_source`` records where the frames in ``bundle`` came from and
    is forwarded onto the result for UI display. The skip-if-exists path
    overrides this with ``"output_existed"`` because in that branch the
    publisher didn't need any frames at all.

    ``deleted_paths`` (Radarr/Sonarr ``deletedFiles[]`` from upgrade
    webhooks) is forwarded to ``server.trigger_refresh`` so the server
    drops its stale library row for the replaced source path.
    ``lookup_error`` says why the server couldn't be asked for the file, so
    a missing ``item_id`` isn't then reported as "not in the library".
    """
    row = partial(
        PublisherResult,
        server_id=server.id,
        server_name=server.name,
        adapter_name=adapter.name,
        frame_source=frame_source,
    )
    if adapter.needs_server_metadata() and item_id is None:
        message = _ask_for_a_scan(server, bundle.canonical_path, lookup_error)
        return row(status=PublisherStatus.SKIPPED_NOT_IN_LIBRARY, message=message)

    try:
        output_paths = adapter.compute_output_paths(bundle, server, item_id)
        _check_source_unchanged(bundle, "while resolving preview output")
    except _PUBLISH_ERRORS as exc:
        logger.warning(
            "Couldn't work out where to save previews for server {!r}: {}. "
            "The server may be unreachable or may have rejected this app's request. "
            "Check that it is running and the URL and credentials on its Connection tab.",
            server.name,
            exc,
        )
        return row(status=PublisherStatus.FAILED, message=f"Couldn't work out where to save the preview: {exc}")

    # Skip when every output exists AND, for outputs that aren't content-addressed, the journal
    # proves the source hasn't changed since the last publish. The journal check guards
    # against the "Sonarr quality upgrade" case: file replaced in place,
    # outputs still on disk, but stale — mtime+size mismatch forces
    # regeneration. A missing note counts as fresh (outputs from before
    # the journal existed); a note that doesn't match falls through to publish.
    if skip_if_exists and output_paths and outputs_fresh(adapter, output_paths, bundle.canonical_path):
        return already_current_result(
            server,
            adapter,
            item_id,
            output_paths,
            bundle.canonical_path,
            deleted_paths,
            lookup_error,
            awaiting_registration,
        )

    if item_id is not None:
        server.refresh_if_file_changed(item_id, bundle.canonical_path)
    replaced_plex_preview = adapter.content_addressed and outputs_have_content(output_paths)
    try:
        _write_preview(adapter, bundle, output_paths)
    except _PUBLISH_ERRORS as exc:
        logger.warning(
            "Failed to write preview output for media server {!r} (format: {}): {}. "
            "Common causes: write permission denied on the output folder, disk full, "
            "or the destination path doesn't exist. Verify the output folder is writable.",
            server.name,
            adapter.name,
            exc,
        )
        return row(
            status=PublisherStatus.FAILED, output_paths=output_paths, message=f"Could not write preview file: {exc}"
        )

    if adapter.content_addressed:
        # Notes written by older versions beside a bundle BIF are no longer read.
        clear_meta(output_paths)
        if replaced_plex_preview:
            # Plex keeps each preview's frame layout in memory and never re-reads a rewritten file; only a restart
            # clears it (proven on Plex 1.43, #414).
            logger.warning(
                "Replaced the previews of {} on {}. If someone played this video's previews since Plex "
                "last started, Plex shows broken preview images for it until Plex restarts.",
                bundle.canonical_path,
                server.name,
            )

    # First, so that nothing else sent about the file can stand in its way.
    registered = item_id is not None and server.register_preview(item_id)
    refresh_requested = _refresh_after_publish(server, item_id, bundle.canonical_path, deleted_paths, new_output=True)

    # Tiles are on disk but the server doesn't know about them: a retry looks the file up again and registers it.
    if not registered and server.looks_up_item_id():
        return row(
            status=PublisherStatus.PUBLISHED_PENDING_REGISTRATION,
            output_paths=output_paths,
            message=_waiting_to_be_added_message(server.name, item_id, lookup_error),
        )
    return row(
        status=PublisherStatus.PUBLISHED,
        output_paths=output_paths,
        message="Published",
        plex_refresh_requested=refresh_requested,
    )


def _ask_for_a_scan(server: MediaServer, canonical_path: str, lookup_error: str | None) -> str:
    """Nudge a server that has to name the file before its preview has a place, and say why the file waits.

    Off-media Jellyfin requires an item GUID, so without one there is no destination yet. That is "the file isn't in
    this server's library", not a failure. Plex's partial scan is rate-limited per folder inside
    ``plex_client.trigger_plex_partial_scan``, so a nudge sent within a minute of another for the same folder is
    dropped and a later attempt sends it. The dispatcher retries ``SKIPPED_NOT_IN_LIBRARY``, so the next attempt picks
    up the freshly indexed item.
    """
    scan_requested = False
    try:
        scan_requested = server.trigger_refresh(item_id=None, remote_path=canonical_path)
    except Exception as exc:
        logger.debug("Scan-nudge for not-in-library item failed on {}: {}", server.name, exc)
    if lookup_error:
        return f"Couldn't ask {server.name} for this file ({lookup_error}). It will be retried."
    return (
        f"This file isn't in {server.name}'s library yet. "
        f"{'A scan was requested and it' if scan_requested else 'It'} will be retried. If it never "
        f"appears, the file is probably outside every library folder of {server.name}."
    )


def _check_source_unchanged(bundle: BifBundle, doing: str) -> None:
    """Raise SourceFileChangedError when the file is no longer the one the bundle's frames were taken from."""
    if bundle.source_fingerprint is not None and not same_source(
        get_source_fingerprint(bundle.canonical_path), bundle.source_fingerprint
    ):
        raise SourceFileChangedError(f"Source file changed {doing}")


def _write_preview(adapter: OutputAdapter, bundle: BifBundle, output_paths: list[Path]) -> None:
    adapter.publish(bundle, output_paths)
    if not adapter.content_addressed:
        # Before the check below: the note says which file the output was made from, so a file replaced meanwhile
        # never matches it and the next run makes the preview again. A missing note would count as current.
        write_meta(
            output_paths,
            bundle.canonical_path,
            publisher=adapter.name,
            source_fingerprint=bundle.source_fingerprint,
        )
    _check_source_unchanged(bundle, "while publishing previews")


def _waiting_to_be_added_message(server_name: str, item_id: str | None, lookup_error: str | None) -> str:
    if lookup_error and item_id is None:
        return (
            f"Preview saved. Couldn't ask {server_name} for the file ({lookup_error}), so it will be added on a retry"
        )
    if item_id is not None:
        return f"Preview saved. {server_name} couldn't add it yet, so it will be added on a retry"
    return f"Preview saved, waiting for {server_name} to index the file so it can be added (will retry)"
