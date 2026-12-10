"""The Setup Health row that recommends turning off one of Plex's own jobs this app also runs (loudness, voice activity)."""

from __future__ import annotations

import html
from dataclasses import dataclass
from typing import Any

from .base import NATIVE_MODES, Library, MediaServer
from .plex_scheduled_jobs import plex_library_state

_WORKERS_URL = "/settings#section-workers"


@dataclass(frozen=True)
class PlexNativeJob:
    """Everything that differs between the loudness row and the voice activity row.

    ``library_body`` takes ``{titles}``; ``reason_in`` takes ``{where}``.
    """

    check_id: str
    docs_anchor: str
    pref: str
    library_pref: str
    music_counts: bool
    never_action: str
    library_action: str
    never_body: str
    library_body: str
    label_off: str
    label_off_in_libraries: str
    label_on: str
    tooltip: str
    explanation: str
    reason_everywhere: str
    reason_in: str
    stored_noun: str
    libraries_noun: str
    workers_noun: str


def _never_action(job: PlexNativeJob) -> dict[str, Any]:
    return {"action": job.never_action, "args": {}, "confirm": {"kind": "button", "phrase": "", "body": job.never_body}}


def _library_action(job: PlexNativeJob, libraries_on: list[Library]) -> dict[str, Any]:
    titles = ", ".join(html.escape(lib.name) for lib in libraries_on)
    return {
        "action": job.library_action,
        "args": {"library_ids": [lib.id for lib in libraries_on]},
        "confirm": {"kind": "button", "phrase": "", "body": job.library_body.format(titles=titles)},
    }


def plex_native_job_row(
    job: PlexNativeJob, server: MediaServer, mode: str, ready: bool, selected: list[Library], workers_ready: bool
) -> dict[str, Any]:
    """Build the row for Plex's own job.

    Args:
        job: The per-job strings and preference names.
        server: Plex client used to read the libraries' switches.
        mode: Plex's server-wide setting, a key of ``NATIVE_MODES``.
        ready: Whether this app can store the job's output.
        selected: The libraries this app uses for the job.
        workers_ready: Whether a CPU worker group takes the job.

    Returns:
        The check dict; its fix action is present only when the fix can run now.
    """
    plex_off = mode == "never"
    still_on: list[Library] = []
    has_other: bool | None = False
    if not plex_off and ready and selected:
        still_on, has_other = plex_library_state(server, selected, job.library_pref, job.music_counts)
    off_in_libraries = not plex_off and ready and bool(selected) and not still_on
    row_ok = plex_off or off_in_libraries
    fix_name = "Turn off in this app's libraries" if has_other else "Set to Never"
    reason: str | None = None
    if not row_ok:
        if still_on:
            reason = job.reason_in.format(where=", ".join(lib.name for lib in still_on))
        else:
            reason = job.reason_everywhere
        if not ready:
            reason += f" {fix_name} is unavailable until this app can store {job.stored_noun}."
        elif not selected:
            reason += f" Choose at least one movie or TV library for {job.libraries_noun} to use {fix_name}."
        elif not workers_ready:
            reason += f" Add CPU workers for {job.workers_noun} with hours outside the Pause schedule before using {fix_name}."
        if has_other is None:
            reason += " Couldn't read Plex's libraries. Try Setup Health again."
    actions: dict[str, Any] = {}
    fix_label = "Set to Never"
    if not row_ok and ready and selected and workers_ready and has_other is not None:
        if has_other:
            actions = {"disable": _library_action(job, still_on)}
            fix_label = "Turn off in this app's libraries"
        else:
            actions = {"disable": _never_action(job)}
    current = NATIVE_MODES[mode]
    if still_on and not plex_off:
        current += f"; on in {', '.join(lib.name for lib in still_on)}"
    if plex_off:
        label = job.label_off
    elif off_in_libraries:
        label = job.label_off_in_libraries
    else:
        label = job.label_on
    return {
        "id": job.check_id,
        "label": label,
        "docs_anchor": job.docs_anchor,
        "tooltip": job.tooltip,
        "explanation": job.explanation,
        "ok": row_ok,
        "severity": "recommended",
        "current": current,
        "recommended": f"Off in {', '.join(lib.name for lib in selected)}" if has_other and selected else "Never",
        "reason": reason,
        "help_url": _WORKERS_URL if not workers_ready else None,
        "help_label": "Configure CPU workers" if not workers_ready else None,
        "actions": actions,
        "fix_action": "disable",
        "fix_label": fix_label,
        # Changes Plex's own settings: never part of a bulk fix.
        "bulk": False,
        "meta": {"flag": job.pref},
    }
