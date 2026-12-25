"""Fixtures shared by the node tests."""

from __future__ import annotations

import pytest


@pytest.fixture
def clean_node_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unset the variables a node entry point reads or sets, and put them back after the test.

    ``setenv`` before ``delenv``: deleting a name that isn't set records nothing, so a value the code under test
    assigns to ``os.environ`` would stay for every later test in the process.
    """
    for name in ("NODE_KEY", "AGENT_TOKEN", "NODE_ROLES", "PLEX_CONFIG_DIR", "CONFIG_DIR"):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
