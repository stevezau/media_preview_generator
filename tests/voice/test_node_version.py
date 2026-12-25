"""The Plex database node version voice activity needs, as the app says it and as the node ships it."""

from __future__ import annotations

import json

from media_preview_generator.markers.publishers.plex_remote import MIN_AGENT_VERSION
from media_preview_generator.nodes.server.plex_db import AGENT_VERSION
from tests.voice.readiness_helpers import _cfg, _section


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split("."))


def test_the_registration_check_names_the_needed_node_version():
    section = _section(_cfg({"enabled": True, "library_ids": None}))
    check = next(c for c in section["checks"] if c["id"] == "voice_registration")

    assert f"version {MIN_AGENT_VERSION} or newer" in json.dumps(check)


def test_the_node_is_at_least_the_oldest_this_app_takes():
    assert _version(AGENT_VERSION) >= _version(MIN_AGENT_VERSION)
