"""``guarded``: a Plex loudness database behind its identity and schema checks, on a copy of Plex's schema."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from xml.etree.ElementTree import Element

import pytest

from media_preview_generator.loudness import guard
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
    server.query.return_value = Element("MediaContainer", machineIdentifier="plex-a", version="1.43.4.12345-abc123")
    return create_loudness_db(cfg, server), cfg, server


@pytest.fixture
def served(guarded):
    from xml.etree.ElementTree import SubElement

    from media_preview_generator.loudness.plex_db import AudioStream
    from media_preview_generator.markers.publishers.plex_db import encode_extra_data
    from tests.loudness.plex_fixture import FIELDS

    db, _, server = guarded
    expected = AudioStream(
        11, 1, "aac", encode_extra_data(FIELDS), 5000, "/media/film.mkv", 7, True, 3, 2, "hash", 123, 1, 1, 2
    )
    metadata = Element("MediaContainer")
    part = SubElement(
        SubElement(SubElement(metadata, "Video", ratingKey="7"), "Media", id="2"), "Part", id="3", file=expected.file
    )
    audio = SubElement(
        part,
        "Stream",
        id="11",
        index="1",
        streamType="2",
        canNormalizeLoudness="1",
        **{key.removeprefix("ln:"): value for key, value in FIELDS.items()},
    )
    identity = server.query.return_value
    server.query.side_effect = lambda path: identity if path == "/identity" else metadata
    return db, server, expected, part, audio


class _NodeThatDoesNotAnswer:
    """A ``requests.Session`` for a Plex database node that is down (restarting, updating, unplugged)."""

    def post(self, *_args, **_kwargs):
        import requests

        raise requests.ConnectionError("connection refused")

    get = post


def _remote_loudness_db(*, capability_known: bool = False) -> guard.RemoteLoudnessDb:
    from media_preview_generator.markers.publishers.plex_remote import RemotePlexDb

    server = MagicMock()
    server.query.return_value = Element("MediaContainer", machineIdentifier="plex-a", version="1.43.4.10903-e5521bd8c")
    remote = RemotePlexDb("http://plex-host:9494", "k" * 32, session=_NodeThatDoesNotAnswer())
    if capability_known:
        # Mid-job: the node answered earlier, so the next request goes straight to the loudness route.
        remote._client.capabilities = ["loudness_v1"]
    return guard.RemoteLoudnessDb(server, remote)
