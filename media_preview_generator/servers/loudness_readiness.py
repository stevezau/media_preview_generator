"""Setup Health for the independently enabled local Plex loudness writer."""

from __future__ import annotations

from typing import Any, cast

from loguru import logger

from ..loudness.guard import LOUDNESS_AGENT_VERSION
from ..markers.publishers.plex_db import NODE_FOR_PMS
from ..version_check import parse_version
from .base import NATIVE_MODES, MediaServer, ServerConfig
from .plex_native_job_row import (
    PlexNativeJob,
    app_check,
    configured_workers,
    library_and_worker_rows,
    plex_native_job_row,
)
from .plex_scheduled_jobs import PLEX_JOBS_BY_KEY

# The one node version to ask for: it meets loudness's own minimum and every per-Plex-release one.
LOUDNESS_NODE_VERSION = max((LOUDNESS_AGENT_VERSION, *NODE_FOR_PMS.values()), key=parse_version)

# Plex's own server-wide "Analyze audio tracks for loudness": one setting for every library, music included.
PLEX_LOUDNESS_PREF = PLEX_JOBS_BY_KEY["loudness"].server_pref
_PLEX_LOUDNESS_JOB = PlexNativeJob(
    check_id="loudness_plex_analysis",
    pref=PLEX_LOUDNESS_PREF,
    library_pref=PLEX_JOBS_BY_KEY["loudness"].library_pref,
    music_counts=True,
    never_action="set_plex_loudness_never",
    library_action="set_plex_loudness_library_off",
    never_body=(
        "Sets Plex's server-wide <em>Analyze audio tracks for loudness</em> to Never (Plex Settings → Library). "
        "Plex stops creating loudness measurements in every library, including music and unselected movie and TV "
        "libraries. This app analyzes only its chosen movie and TV libraries and respects your exclusions. "
        "Keep Plex's analysis on if you need it for those other files, music loudness leveling or smart transitions. "
        "Existing measurements remain available. You can restore Plex's schedule in Plex Settings → Library."
    ),
    library_body=(
        "Turns off Plex's <em>Enable Loudness Analysis</em> in {titles} (Library settings → Advanced). "
        "Plex keeps analyzing every other library. Existing measurements, this app's included, "
        "stay in use for playback leveling. You can turn it back on in each library's settings."
    ),
    label_off="Plex's own loudness analysis is off",
    label_off_in_libraries="Plex's own loudness analysis is off in this app's libraries",
    label_on="Plex also analyzes loudness",
    tooltip=(
        "Plex's server-wide Analyze audio tracks for loudness setting, or its per-library Enable "
        "Loudness Analysis switch in this app's libraries."
    ),
    explanation=(
        "<p>Plex's <em>Analyze audio tracks for loudness</em> schedule applies server-wide, including music. "
        "For video libraries with Plex's <em>Enable Loudness Analysis</em> on, Plex analyzes the same files "
        "this app does.</p>"
        "<p>Either setting stops that repeat work. Never stops Plex's analysis everywhere, so music loudness "
        "leveling and smart transitions lose new measurements. Turning off <em>Enable Loudness Analysis</em> "
        "in this app's libraries leaves music and every other library on Plex's schedule. "
        "Existing measurements stay available either way.</p>"
    ),
    reason_everywhere=(
        "Plex also analyzes loudness on its own schedule, repeating this app's work on the Plex machine's CPU."
    ),
    reason_in=(
        "Plex also analyzes loudness on its own schedule in {where}, repeating this app's work on the "
        "Plex machine's CPU."
    ),
    stored_noun="loudness measurements",
    libraries_noun="this app's loudness analysis",
    workers_noun="loudness analysis",
)


def loudness_readiness_section(
    server: MediaServer, server_config: ServerConfig | None, preferences: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    """Report whether loudness analysis can run for a Plex server.

    Args:
        server: Plex client whose identity must match the local database.
        server_config: Saved configuration, including the independent loudness opt-in.
        preferences: Plex's server prefs by id (``/:/prefs``); its own loudness analysis gets a row when known.

    Returns:
        A health section, or None when loudness is disabled.
    """
    if server_config is None:
        return None
    from ..loudness.guard import loudness_capability
    from ..loudness.settings import loudness_libraries, validate_server_loudness

    block_valid = False
    try:
        block, reason = validate_server_loudness(
            server_config.loudness,
            server_config.type.value,
            library_kinds={lib.id: lib.kind for lib in server_config.libraries},
        )
        block_valid = not reason
        if block_valid and not cast(dict, block)["enabled"]:
            return None
        ready = False
        if block_valid:
            report = loudness_capability(server, server_config)
            ready, reason = report.ready, report.message
    except Exception as exc:
        logger.debug("Loudness readiness probe failed for {} ({})", server.id, type(exc).__name__)
        ready = False
        reason = "Couldn't check loudness analysis. Check the Plex connection, then check Setup Health again."
    checks = [
        app_check(
            "loudness_registration",
            "Loudness measurements can be stored" if ready else "Loudness measurements cannot be stored",
            "Checks Plex's database and server identity without changing them.",
            "<p>Loudness requires Plex's config folder mounted locally on the same machine, or a Plex database node "
            f"(version {LOUDNESS_NODE_VERSION} or newer) beside a Plex on another machine. The database must match the "
            "connected server and supported Plex version.</p>"
            "<p>Intro &amp; Credits can stay off.</p>",
            ready,
            "critical",
            reason,
        )
    ]
    mode = (preferences or {}).get(PLEX_LOUDNESS_PREF)
    selected = loudness_libraries(server_config)
    workers = configured_workers("loudness")
    if isinstance(mode, str) and mode in NATIVE_MODES:
        checks.append(plex_native_job_row(_PLEX_LOUDNESS_JOB, server, mode, ready, selected, bool(workers)))
    library_row, worker_row = library_and_worker_rows(
        "loudness",
        libraries=selected,
        workers=workers,
        noun="loudness analysis",
        job_name="Plex loudness",
        column="Loudness",
        libraries_tooltip="The movie and TV libraries this app analyzes loudness for.",
    )
    # A stored block that can't be read selects nothing: the first row says why, so don't blame the libraries.
    if block_valid:
        checks.append(library_row)
    checks.append(worker_row)
    return {
        "id": "plex_loudness",
        "title": "Plex loudness",
        "ok": all(check["ok"] for check in checks),
        "severity": "critical" if any(not c["ok"] and c["severity"] == "critical" for c in checks) else "recommended",
        "checks": checks,
    }
