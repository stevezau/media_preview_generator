"""Setup Health for Plex voice activity: Plex's databases, chosen libraries, CPU workers and the model."""

from __future__ import annotations

from typing import Any

from loguru import logger

from ..markers.credits.textdet import ModelError, verify_pinned
from .base import NATIVE_MODES, MediaServer, ServerConfig
from .plex_native_job_row import PlexNativeJob, plex_native_job_row

DOCS_ANCHOR = "plex-voice-activity"
_WORKERS_URL = "/settings#section-workers"
# Plex's own server-wide "Generate voice activity data" and its per-library switch.
PLEX_VOICE_PREF = "GenerateVADBehavior"
_PLEX_VOICE_JOB = PlexNativeJob(
    check_id="voice_plex_detection",
    docs_anchor=DOCS_ANCHOR,
    pref=PLEX_VOICE_PREF,
    library_pref="enableVoiceActivityGeneration",
    music_counts=False,
    never_action="set_plex_voice_never",
    library_action="set_plex_voice_library_off",
    never_body=(
        "Sets Plex's server-wide <em>Generate voice activity data</em> to Never (Plex Settings → Library). "
        "Plex stops making voice activity data in every library; this app makes it for its chosen movie and TV "
        "libraries. Existing data stays. You can change it back in Plex Settings → Library."
    ),
    library_body=(
        "Turns off Plex's <em>Enable voice activity detection</em> in {titles} (the library's Edit → Advanced settings). "
        "Plex keeps making it in every other library. Existing data stays. "
        "You can turn it back on in each library's settings."
    ),
    label_off="Plex's own voice activity detection is off",
    label_off_in_libraries="Plex's own voice activity detection is off in this app's libraries",
    label_on="Plex also makes voice activity data",
    tooltip=(
        "Plex's Generate voice activity data setting, or its per-library Enable voice activity detection "
        "switch in this app's libraries."
    ),
    explanation=(
        "<p>Plex's <em>Generate voice activity data</em> (Plex Settings → Library) and its per-library "
        "<em>Enable voice activity detection</em> make the same data this app makes. Turning either off stops "
        "Plex repeating that work.</p>"
    ),
    reason_everywhere=(
        "Plex also makes voice activity data for new files, replacing this app's within minutes and repeating "
        "the work on the Plex machine's CPU."
    ),
    reason_in=(
        "Plex also makes voice activity data for new files in {where}, replacing this app's within minutes and "
        "repeating the work on the Plex machine's CPU."
    ),
    stored_noun="voice activity",
    libraries_noun="voice activity",
    workers_noun="voice activity",
)


def _check(
    check_id: str,
    label: str,
    tooltip: str,
    explanation: str,
    ok: bool,
    severity: str,
    reason: str | None,
    **row_fields: str | None,
) -> dict:
    """One readiness row. ``row_fields`` are the UI's extras: ``fix_where``, ``help_url``, ``help_label``."""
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
        **row_fields,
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
    from ..voice.guard import VOICE_AGENT_VERSION, voice_capability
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

    # Libraries, workers and the model are fixed in this app, not in Plex: the UI badges them "Fix in this app".
    checks = [
        _check(
            "voice_registration",
            "Voice activity can be stored" if ready else "Voice activity cannot be stored",
            "Checks Plex's databases and server identity without changing them.",
            "<p>Voice activity needs Plex's config folder mounted locally on the same machine, or a Plex database "
            f"node (version {VOICE_AGENT_VERSION} or newer) beside a Plex on another machine. The databases must "
            "match the connected server and a supported Plex version.</p>",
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
            fix_where="app",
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
            fix_where="app",
            help_url=None if workers else _WORKERS_URL,
            help_label=None if workers else "Configure CPU workers",
        ),
        _check(
            "voice_model",
            "The voice activity model is in place" if model_problem is None else "The voice activity model is missing",
            "The speech model the Docker image includes.",
            "<p>The Docker image includes the speech model. Without it voice activity can't run.</p>",
            model_problem is None,
            "critical",
            model_problem,
            fix_where="app",
        ),
    ]
    mode = (preferences or {}).get(PLEX_VOICE_PREF)
    if isinstance(mode, str) and mode in NATIVE_MODES:
        checks.append(
            plex_native_job_row(_PLEX_VOICE_JOB, server, mode, ready, libraries if ready else [], bool(workers))
        )
    return {
        "id": "plex_voice",
        "title": "Plex voice activity",
        "docs_anchor": DOCS_ANCHOR,
        "ok": all(check["ok"] for check in checks),
        "severity": "critical" if any(not c["ok"] and c["severity"] == "critical" for c in checks) else "recommended",
        "checks": checks,
    }
