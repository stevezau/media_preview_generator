"""What a node settles before it makes its identity, and how node.json is written.

A new node shows its key once, in the log of the start that made it. A start that then fails spends that notice: the
container is recreated with the missing setting, its log goes with it, and the next start says nothing.
"""

from __future__ import annotations

import json
import os
import stat

import pytest

from media_preview_generator.nodes.server import app as node_app
from media_preview_generator.nodes.server import identity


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


def test_a_new_identity_is_private_and_on_disk_before_the_node_goes_on(tmp_path, monkeypatch):
    """A power cut just after the first start could leave a node without its node.json, and so with a new id and key."""
    steps: list[str] = []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd: int) -> None:
        steps.append("folder synced" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file synced")
        real_fsync(fd)

    def replace(src: str, dst: str) -> None:
        steps.append("renamed into place")
        real_replace(src, dst)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", replace)

    created, made = identity._load_or_create(str(tmp_path / "config"))

    path = tmp_path / "config" / "node.json"
    assert made is True and json.loads(path.read_text()) == created
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert steps == ["file synced", "renamed into place", "folder synced"]
    assert os.listdir(path.parent) == ["node.json"]
