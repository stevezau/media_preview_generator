"""Setup Health rows for opt-in Plex chapter thumbnails."""

from __future__ import annotations

from typing import Any, cast

from loguru import logger

from ..utils import redact_secrets
from .base import NATIVE_MODES, MediaServer, ServerConfig, chapter_thumbnails_on
from .plex_scheduled_jobs import PLEX_JOBS_BY_KEY

CHAPTER_PREF = PLEX_JOBS_BY_KEY["chapter_thumbs"].server_pref


def chapter_readiness_section(
    server: MediaServer, server_config: ServerConfig | None, preferences: dict[str, Any]
) -> dict[str, Any] | None:
    """Check chapter registration prerequisites and competing native generation.

    Args:
        server: Plex client being checked.
        server_config: Persisted server configuration, including the opt-in.
        preferences: Existing server-wide preference response; never queried again here.

    Returns:
        A readiness section, or None when chapter generation is disabled.
    """
    if not chapter_thumbnails_on(server_config):
        return None

    from ..markers.publishers.base import Capability
    from .plex_chapters import chapter_capability

    # Refusals a different Plex database choice can fix. A Plex version, schema or node update can't be fixed there.
    database_choice_fixes = {Capability.NEEDS_LOCAL_DB, Capability.MISCONFIGURED, Capability.AGENT_UNAVAILABLE}
    try:
        capability = chapter_capability(server, server_config)
        ready = capability.ready
        reason = capability.message
        offer_database_choice = capability.state in database_choice_fixes
    except Exception as exc:
        logger.warning(
            "Couldn't check chapter thumbnails for server {!r} ({}: {})",
            server.name,
            type(exc).__name__,
            redact_secrets(str(exc)),
        )
        ready = False
        reason = "Couldn't check chapter thumbnails. Check the Plex connection, then check Setup Health again."
        offer_database_choice = False

    registration: dict[str, Any] = {
        "id": "chapter_registration",
        "label": "Chapter thumbnails can be registered" if ready else "Chapter thumbnails cannot be registered",
        "docs_anchor": "chapter-thumbnails",
        "tooltip": "Checks the local Plex database or the chosen Plex database node without changing it.",
        "explanation": (
            "<p>This app adds chapter thumbnails to the chapters Plex already has. It doesn't create chapters "
            "or change their timing.</p>"
            "<p>The Plex database must be on the same machine as the app that writes to it and belong to this "
            "Plex server. When Plex runs on another machine, choose a Plex database node beside it. "
            "Intro &amp; Credits can stay off.</p>"
        ),
        "ok": ready,
        "severity": "recommended" if ready else "critical",
        "reason": None if ready else reason,
        "actions": {},
        "meta": {},
    }
    if offer_database_choice:
        registration["note"] = {
            "text": (
                "The Plex database node is shared by chapter thumbnails and Intro & Credits. "
                "You can choose it without enabling Intro & Credits."
            ),
            "configure_plex_helper": True,
        }

    mode = preferences.get(CHAPTER_PREF)
    known = isinstance(mode, str) and mode in NATIVE_MODES
    native_off = known and mode == "never"
    if not known:
        label = "Couldn't check Plex's chapter setting"
        native_reason = "Check Plex Settings → Library → Generate chapter thumbnails."
    elif native_off:
        label = "Plex's own chapter generation is off"
        native_reason = None
    else:
        label = "Plex also generates chapter thumbnails"
        native_reason = (
            "Plex may repeat this app's work and replace its chapter images. "
            "Review Generate chapter thumbnails in Plex Settings → Library; "
            "Never disables automatic chapter generation for all libraries."
        )
    native = {
        "id": "chapter_native_generation",
        "label": label,
        "docs_anchor": "chapter-thumbnails",
        "tooltip": "Plex's server-wide Generate chapter thumbnails setting.",
        "explanation": (
            "<p>Plex's Generate chapter thumbnails setting lets Plex make chapter images itself. Set it to "
            "Never so Plex doesn't repeat this app's work. It doesn't affect this app's chapter thumbnails.</p>"
            "<p>This check changes nothing in Plex. A change you make in Plex applies to all its libraries.</p>"
        ),
        "ok": native_off,
        "severity": "recommended",
        "current": NATIVE_MODES[cast(str, mode)] if known else "Couldn't check",
        "recommended": "Never",
        "reason": native_reason,
        "actions": {},
        "meta": {"flag": CHAPTER_PREF},
    }
    return {
        "id": "chapter_thumbnails",
        "title": "Chapter thumbnails",
        "docs_anchor": "chapter-thumbnails",
        "ok": ready and native_off,
        "severity": "recommended" if ready else "critical",
        "checks": [registration, native],
    }
