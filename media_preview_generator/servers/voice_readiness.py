"""Setup Health for Plex voice activity: Plex's databases, chosen libraries, CPU workers and the model."""

from __future__ import annotations

import html
from typing import Any

from loguru import logger

from ..markers.credits.textdet import ModelError, verify_pinned
from .base import NATIVE_MODES, Library, MediaServer, ServerConfig

DOCS_ANCHOR = "plex-voice-activity"
_WORKERS_URL = "/settings#section-workers"
# Plex's own server-wide "Voice activity detection" job and its per-library switch.
PLEX_VOICE_PREF = "GenerateVADBehavior"
_LIBRARY_PREF = "enableVoiceActivityGeneration"
_NEVER_ACTION = {
    "action": "set_plex_voice_never",
    "args": {},
    "confirm": {
        "kind": "button",
        "phrase": "",
        "body": (
            "Sets Plex's server-wide voice activity setting to Never (Plex Settings → Library). Plex stops making "
            "voice activity data in every library; this app makes it for its chosen movie and TV libraries. "
            "Existing data stays. You can change it back in Plex Settings → Library."
        ),
    },
}


def _library_action(libraries_on: list[Library]) -> dict[str, Any]:
    titles = ", ".join(html.escape(lib.name) for lib in libraries_on)
    return {
        "action": "set_plex_voice_library_off",
        "args": {"library_ids": [lib.id for lib in libraries_on]},
        "confirm": {
            "kind": "button",
            "phrase": "",
            "body": (
                f"Turns off Plex's voice activity in {titles} (Library settings → Advanced). Plex keeps making it "
                "in every other library. Existing data stays. You can turn it back on in each library's settings."
            ),
        },
    }


def _check(
    check_id: str, label: str, tooltip: str, explanation: str, ok: bool, severity: str, reason: str | None
) -> dict:
    return {
        "id": check_id,
        "label": label,
        "docs_anchor": DOCS_ANCHOR,
        "tooltip": tooltip,
        "explanation": explanation,
        "ok": ok,
        "severity": severity if not ok else "recommended",
        "reason": None if ok else reason,
        "actions": {},
        "meta": {},
    }


def _model_problem() -> str | None:
    """Why the voice activity model can't be used, or None when the pinned file is in place."""
    from ..voice import detector

    try:
        verify_pinned(
            detector.model_path(),
            detector.MODEL_SIZE,
            detector.MODEL_SHA256,
            "voice activity",
            f"Set {detector.MODEL_ENV} to point at it.",
        )
    except ModelError as exc:
        return str(exc)
    return None


def _plex_voice_row(
    server: MediaServer, mode: str, ready: bool, selected: list[Library], workers_ready: bool
) -> dict[str, Any]:
    """The row recommending Plex's own voice activity job off, with its fix when this app can take over."""
    from .loudness_readiness import _plex_library_state

    plex_off = mode == "never"
    still_on: list[Library] = []
    has_other: bool | None = False
    if not plex_off and selected:
        still_on, has_other = _plex_library_state(server, selected, _LIBRARY_PREF, music_counts=False)
    off_in_libraries = not plex_off and bool(selected) and not still_on
    row_ok = plex_off or off_in_libraries
    fix_name = "Turn off in this app's libraries" if has_other else "Set to Never"
    reason: str | None = None
    if not row_ok:
        reason = (
            "Plex makes voice activity data for new files too and replaces this app's within minutes, repeating "
            "the work on the Plex machine's CPU."
        )
        if not ready:
            reason += f" {fix_name} is unavailable until this app can store voice activity."
        elif not selected:
            reason += f" Choose at least one movie or TV library for voice activity to use {fix_name}."
        elif not workers_ready:
            reason += (
                f" Add CPU workers for voice activity with hours outside the Pause schedule before using {fix_name}."
            )
        if has_other is None:
            reason += " Couldn't read Plex's libraries. Try Setup Health again."
    actions: dict[str, Any] = {}
    if not row_ok and ready and selected and workers_ready and has_other is not None:
        actions = {"disable": _library_action(still_on) if has_other else _NEVER_ACTION}
    current = NATIVE_MODES[mode]
    if still_on and not plex_off:
        current += f"; on in {', '.join(lib.name for lib in still_on)}"
    if plex_off:
        label = "Plex's own voice activity detection is off"
    elif off_in_libraries:
        label = "Plex's own voice activity detection is off in this app's libraries"
    else:
        label = "Plex also makes voice activity data"
    return {
        "id": "voice_plex_detection",
        "label": label,
        "docs_anchor": DOCS_ANCHOR,
        "tooltip": "Plex's server-wide voice activity setting, or its per-library switch in this app's libraries.",
        "explanation": (
            "<p>Plex's voice activity setting (Plex Settings → Library) and its per-library switch make the same "
            "data this app makes. For a new file Plex replaces this app's data within minutes.</p>"
            "<p>Either setting stops that repeat work. Existing voice activity data stays in use for subtitle "
            "auto-sync.</p>"
        ),
        "ok": row_ok,
        "severity": "recommended",
        "current": current,
        "recommended": f"Off in {', '.join(lib.name for lib in selected)}" if has_other and selected else "Never",
        "reason": reason,
        "help_url": _WORKERS_URL if not workers_ready else None,
        "help_label": "Configure CPU workers" if not workers_ready else None,
        "actions": actions,
        "fix_action": "disable",
        "fix_label": fix_name,
        # Changes Plex's own settings: never part of a bulk fix.
        "bulk": False,
        "meta": {"flag": PLEX_VOICE_PREF},
    }


def voice_readiness_section(
    server: MediaServer, server_config: ServerConfig | None, preferences: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    """Report whether voice activity can run for a Plex server.

    Args:
        server: Plex client whose identity must match the databases.
        server_config: Saved configuration, including the voice opt-in.
        preferences: Plex's server prefs by id (``/:/prefs``); Plex's own voice activity job gets a row when known.

    Returns:
        A health section, or None when voice activity is off.
    """
    if server_config is None:
        return None
    from ..voice.guard import voice_capability
    from ..voice.settings import load_server_voice, voice_libraries

    if not load_server_voice(server_config).enabled:
        return None
    try:
        report = voice_capability(server, server_config)
        ready, reason = bool(report.ready), report.message
    except Exception as exc:
        logger.debug("Voice activity readiness probe failed for {} ({})", server.id, type(exc).__name__)
        ready = False
        reason = "Couldn't check voice activity. Check the Plex connection, then check Setup Health again."

    from ..web.settings_manager import peek_settings_manager
    from ..worker_groups import effective_worker_groups, future_capacity

    settings = peek_settings_manager()
    saved = settings.get_all() if settings is not None else {}
    workers = future_capacity(effective_worker_groups(saved), saved.get("quiet_hours"), "voice")
    libraries = voice_libraries(server_config)
    model_problem = _model_problem()

    checks = [
        _check(
            "voice_registration",
            "Voice activity can be stored" if ready else "Voice activity cannot be stored",
            "Checks Plex's databases and server identity without changing them.",
            "<p>Voice activity needs Plex's config folder mounted locally on the same machine, or a Plex database "
            "node (version 1.3.0 or newer) beside a Plex on another machine. The databases must match the connected "
            "server and a supported Plex version.</p>",
            ready,
            "critical",
            reason,
        ),
        _check(
            "voice_libraries",
            "Libraries are chosen" if libraries else "No libraries are chosen",
            "The movie and TV libraries this app maps voice activity for.",
            "<p>Choose at least one movie or TV library in the Voice column of the server's Libraries tab.</p>",
            bool(libraries),
            "recommended",
            "Choose at least one movie or TV library for voice activity.",
        ),
        _check(
            "voice_workers",
            "CPU workers are available" if workers else "No CPU workers for voice activity",
            "Voice activity runs on CPU workers, outside the Pause schedule.",
            "<p>Voice activity runs only on CPU workers. Add a CPU worker group that takes voice activity jobs, "
            "with hours outside the Pause schedule.</p>",
            bool(workers),
            "recommended",
            "Turn on Plex voice activity for a CPU device in a worker group with hours outside the Pause schedule.",
        ),
        _check(
            "voice_model",
            "The voice activity model is in place" if model_problem is None else "The voice activity model is missing",
            "The speech model the Docker image includes.",
            "<p>The Docker image includes the speech model. Without it voice activity can't run.</p>",
            model_problem is None,
            "critical",
            model_problem,
        ),
    ]
    # Libraries, workers and the model are fixed in this app, not in Plex: the UI badges them "Fix in this app".
    for check in checks[1:]:
        check["fix_where"] = "app"
    checks[2]["help_url"] = None if workers else _WORKERS_URL
    checks[2]["help_label"] = None if workers else "Configure CPU workers"
    mode = (preferences or {}).get(PLEX_VOICE_PREF)
    if isinstance(mode, str) and mode in NATIVE_MODES:
        checks.append(_plex_voice_row(server, mode, ready, libraries if ready else [], bool(workers)))
    return {
        "id": "plex_voice",
        "title": "Plex voice activity",
        "docs_anchor": DOCS_ANCHOR,
        "ok": all(check["ok"] for check in checks),
        "severity": "critical" if any(not c["ok"] and c["severity"] == "critical" for c in checks) else "recommended",
        "checks": checks,
    }
