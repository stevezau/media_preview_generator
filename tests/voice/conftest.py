"""A Plex library.db and blobs.db in WAL mode, as Plex 1.43.6 lays them out, for the voice activity tests."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import NoReturn

import pytest

from media_preview_generator.markers.publishers.base import Capability, CapabilityReport
from media_preview_generator.plex_db.database import LocalPlexDb
from media_preview_generator.plex_db.locks import plex_blobs_db_path, plex_db_path
from media_preview_generator.voice import blob as voice_blob
from media_preview_generator.voice.plex_db import LocalVoiceDb
from tests.markers.conftest import app, client, configured_servers, seed_servers  # noqa: F401 - fixtures

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
FILE = "/data/movies/Film (2020)/Film (2020).mkv"
SECONDS = 10
# Plex's cached shift of an external subtitle (production 1.43.6, 2026-12-08).
OFFSETS_ONLY = (
    '{"at:autoOffset":"-500","at:autoOffsetResultCode":"0","at:autoOffsetVersion":"4","url":'
    '"at%3AautoOffset=-500&at%3AautoOffsetResultCode=0&at%3AautoOffsetVersion=4"}'
)


class ReadyVoiceDb(LocalVoiceDb):
    """The real reads and writes, with the file checks Plex's running process would satisfy answered ready."""

    def file_checks(self, *, deadline: float) -> CapabilityReport:
        return CapabilityReport(Capability.READY, "")


def skip_without_prerequisite(reason: str) -> NoReturn:
    """Skip a test that needs the real model or FFmpeg; fail it where CI provides both
    (``MPG_REQUIRE_VOICE_MODEL=1``)."""
    if os.environ.get("MPG_REQUIRE_VOICE_MODEL") == "1":
        pytest.fail(reason)
    pytest.skip(reason)


def make_blob(*, seconds: int = SECONDS, speech: tuple[int, ...] = (2, 3, 4)) -> bytes:
    return voice_blob.encode([s in speech for s in range(seconds)])


def _build(path: Path, *scripts: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    for script in scripts:
        conn.executescript(script.read_text())
    conn.commit()
    conn.close()


def build_plex_folder(folder: Path, *, machine_identifier: str = "plex-a") -> Path:
    """Build a Plex config folder holding one movie part (id 1): Japanese then English audio and two subtitle
    streams, in a library and blobs database, with ``Preferences.xml`` naming the server.

    Args:
        folder: The "Plex Media Server" folder to create.
        machine_identifier: The server ``Preferences.xml`` names.

    Returns:
        ``folder``.
    """
    lib, blobs = Path(plex_db_path(str(folder))), Path(plex_blobs_db_path(str(folder)))
    _build(lib, FIXTURES / "markers/plex_schema_1_43.sql", FIXTURES / "voice/plex_voice_schema_1_43_6.sql")
    _build(blobs, FIXTURES / "voice/plex_blobs_schema_1_43_6.sql")
    conn = sqlite3.connect(lib)
    conn.execute("INSERT INTO metadata_items (id, metadata_type, title) VALUES (1, 1, 'Film')")
    conn.execute(
        "INSERT INTO media_items (id, metadata_item_id, duration, library_section_id) VALUES (1, 1, ?, 1)",
        (SECONDS * 1000 + 500,),
    )
    conn.execute(
        "INSERT INTO media_parts (id, media_item_id, file, hash, size, updated_at) VALUES (1, 1, ?, 'abc', 4096, 1000)",
        (FILE,),
    )
    conn.executemany(
        'INSERT INTO media_streams (id, stream_type_id, "index", codec, language, media_part_id, media_item_id) '
        "VALUES (?, ?, ?, ?, ?, 1, 1)",
        [(10, 1, 0, "h264", None), (11, 2, 1, "aac", "ja"), (12, 2, 2, "ac3", "en-US"), (21, 3, 3, "srt", "en"),
         (22, 3, 4, "srt", "fr")],
    )  # fmt: skip
    conn.execute("INSERT INTO accounts (id, name, default_audio_language) VALUES (1, 'owner', 'en')")
    conn.commit()
    conn.close()
    (folder / "Preferences.xml").write_text(f'<Preferences ProcessedMachineIdentifier="{machine_identifier}"/>')
    return folder


@pytest.fixture
def plex(tmp_path):
    """:func:`build_plex_folder` with a database object on it."""
    folder = build_plex_folder(tmp_path / "Plex Media Server")
    lib, blobs = Path(plex_db_path(str(folder))), Path(plex_blobs_db_path(str(folder)))
    db = ReadyVoiceDb(lambda: str(lib), label="Plex")
    db.blobs = LocalPlexDb(lambda: str(blobs), label="Plex")
    return SimpleNamespace(db=db, lib=lib, blobs=blobs, folder=folder)


def query(path: Path, sql: str, params: tuple = ()) -> list[tuple]:
    conn = sqlite3.connect(path)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def execute(path: Path, sql: str, params: tuple = ()) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()
