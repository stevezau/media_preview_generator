"""Fixtures shared by the node tests."""

from __future__ import annotations

from pathlib import Path

import pytest

# Every variable a node reads at start: a test node sets its own, so none of this host's may reach it.
NODE_ENV_VARS = (
    "AGENT_TOKEN",
    "APP_URL",
    "CONFIG_DIR",
    "NODE_CODE",
    "NODE_HOST",
    "NODE_IMAGE_ROLES",
    "NODE_INSTALLER",
    "NODE_KEY",
    "NODE_NAME",
    "NODE_PORT",
    "NODE_ROLES",
    "NODE_TEMP_DIR",
    "PLEX_CONFIG_DIR",
)


@pytest.fixture
def clean_node_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No node variable of this host's, the node's folders under ``tmp_path``, and no FFmpeg run for its version.

    Not autouse: the tests of ``info._ffmpeg`` need the real one.
    """
    from media_preview_generator.nodes.server import info

    for name in NODE_ENV_VARS:
        # Set first: deleting a name that isn't set records nothing, so a value the code under test puts in os.environ
        # would stay for every later test in the process.
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("NODE_TEMP_DIR", str(tmp_path / "node-tmp"))
    monkeypatch.setattr(info, "_ffmpeg", lambda: {"path": "/usr/bin/ffmpeg", "version": "ffmpeg version 7.1"})


@pytest.fixture(autouse=True)
def no_container_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Whatever box the tests run on, no Docker or Podman marker file: the mount table a test hands the node alone
    decides whether its undo record would survive an update."""
    from media_preview_generator import utils

    monkeypatch.setattr(utils, "_CONTAINER_MARKERS", ())
    monkeypatch.delenv("DOCKER_CONTAINER", raising=False)
    monkeypatch.delenv("container", raising=False)


@pytest.fixture
def plex_holds_the_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stand in for Plex having its databases open through these very paths (the role's lock proof). Not autouse."""
    from media_preview_generator.plex_db import locks

    monkeypatch.setattr(locks, "shm_lock_held_elsewhere", lambda _db, **_kw: True)
