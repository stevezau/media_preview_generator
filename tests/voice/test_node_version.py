"""The Plex database node version voice activity needs, as the app says it and as the node ships it."""

from __future__ import annotations

import json
import re
from pathlib import Path

from media_preview_generator.nodes.server.plex_db import AGENT_VERSION
from media_preview_generator.voice.guard import VOICE_AGENT_VERSION
from tests.voice.test_readiness import _cfg, _section


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split("."))


def test_the_registration_check_names_the_needed_node_version():
    section = _section(_cfg({"enabled": True, "library_ids": None}))
    check = next(c for c in section["checks"] if c["id"] == "voice_registration")

    assert f"version {VOICE_AGENT_VERSION} or newer" in json.dumps(check)


def test_the_node_is_at_least_the_version_voice_needs():
    assert _version(AGENT_VERSION) >= _version(VOICE_AGENT_VERSION)


def test_the_compose_image_tag_is_the_nodes_version():
    compose = Path(__file__).resolve().parents[2] / "nodes" / "plex-db" / "docker-compose.yml"
    tag = re.search(r"image:\s*\S+:(\S+)", compose.read_text())

    assert tag is not None and tag.group(1) == AGENT_VERSION
