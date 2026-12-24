"""What a node settles before it makes its identity, and how node.json is written.

A new node shows its key once, in the log of the start that made it. A start that then fails spends that notice: the
container is recreated with the missing setting, its log goes with it, and the next start says nothing.
"""

from __future__ import annotations

import pytest

from media_preview_generator.nodes.server import app as node_app


@pytest.fixture(autouse=True)
def _node_env(tmp_path, monkeypatch):
    for name in ("NODE_KEY", "AGENT_TOKEN", "NODE_NAME", "NODE_ROLES", "NODE_IMAGE_ROLES", "PLEX_CONFIG_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("NODE_TEMP_DIR", str(tmp_path / "node-tmp"))


@pytest.mark.parametrize("roles", [["plex_db"], ["worker", "plex_db"]], ids=["plex-db", "both-roles"])
@pytest.mark.parametrize("value", [None, "  "], ids=["left-out", "blank"])
def test_a_missing_plex_config_dir_stops_the_node_before_it_makes_its_key(tmp_path, monkeypatch, roles, value):
    if value is not None:
        monkeypatch.setenv("PLEX_CONFIG_DIR", value)

    with pytest.raises(SystemExit, match="The Plex database role needs PLEX_CONFIG_DIR"):
        node_app.create_node_app(roles=roles, ops={})

    assert not (tmp_path / "config" / "node.json").exists()
