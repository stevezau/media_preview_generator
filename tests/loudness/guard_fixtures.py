"""``guarded``: a Plex loudness database behind its identity and schema checks, on a copy of Plex's schema."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from xml.etree.ElementTree import Element

import pytest

from media_preview_generator.loudness.guard import create_loudness_db
from media_preview_generator.markers.publishers.plex_db import plex_db_path
from media_preview_generator.servers.base import ServerType


@pytest.fixture(name="guarded")
def guarded_fixture(tmp_path):
    folder = tmp_path / "Plex Media Server"
    path = Path(plex_db_path(str(folder)))
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript((Path(__file__).parents[1] / "fixtures/markers/plex_schema_1_43.sql").read_text())
    conn.close()
    (folder / "Preferences.xml").write_text('<Preferences ProcessedMachineIdentifier="plex-a"/>')
    cfg = SimpleNamespace(type=ServerType.PLEX, markers={}, output={"plex_config_folder": str(folder)}, name="Plex A")
    server = MagicMock()
    server._connect.return_value.query.return_value = Element(
        "MediaContainer", machineIdentifier="plex-a", version="1.43.4.12345-abc123"
    )
    return create_loudness_db(cfg, server), cfg, server
