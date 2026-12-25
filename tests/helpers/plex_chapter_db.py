"""A Plex database and chapter images on disk, for the chapter thumbnail tests."""

from __future__ import annotations

import contextlib
import hashlib
import sqlite3
import time
from pathlib import Path

import pytest
from PIL import Image

from media_preview_generator.markers.publishers import plex_db
from media_preview_generator.markers.publishers.plex_chapters import LocalChapters

VERSION = "1.43.4.10903-e5521bd8c"

MACHINE = "synthetic-server"

HASH = "a" * 40

SOURCE = "/media/synthetic.mkv"


@pytest.fixture
def backend(tmp_path, monkeypatch):
    """Actual SQLite and image files; only the external Plex lock holder is simulated."""
    folder = tmp_path / "Plex Media Server"
    db = Path(plex_db.plex_db_path(str(folder)))
    db.parent.mkdir(parents=True)
    (folder / "Preferences.xml").write_text(f'<Preferences ProcessedMachineIdentifier="{MACHINE}"/>')
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE tags(id INTEGER PRIMARY KEY,tag_type INTEGER);
            CREATE TABLE taggings(id INTEGER PRIMARY KEY,metadata_item_id INTEGER,tag_id INTEGER,
                "index" INTEGER,time_offset INTEGER,end_time_offset INTEGER,thumb_url TEXT,extra_data TEXT);
            CREATE TABLE media_items(id INTEGER PRIMARY KEY,metadata_item_id INTEGER,deleted_at INTEGER,proxy_type INTEGER,duration INTEGER);
            CREATE TABLE media_streams(id INTEGER PRIMARY KEY,media_part_id INTEGER,stream_type_id INTEGER);
            CREATE TABLE media_parts(id INTEGER PRIMARY KEY,media_item_id INTEGER,file TEXT,hash TEXT,size INTEGER,
                updated_at INTEGER,deleted_at INTEGER,extra_data TEXT);
            INSERT INTO tags VALUES(9,9);
            INSERT INTO tags VALUES(12,12);
            INSERT INTO media_items VALUES(10,1,NULL,NULL,NULL);
            INSERT INTO taggings VALUES(1,1,9,1,0,10000,'','chapter data');
            INSERT INTO taggings VALUES(2,1,9,2,10000,20000,'','chapter data');
            INSERT INTO taggings VALUES(3,1,12,0,500,5000,'','marker data');
        """)
        conn.execute(
            "INSERT INTO media_parts(id,media_item_id,file,hash,size,updated_at,deleted_at) VALUES(20,10,?,?,65536,100,NULL)",
            (SOURCE, HASH),
        )
        conn.commit()
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text("36 25 0:32 / / rw,relatime - ext4 /dev/sda1 rw\n")
    monkeypatch.setattr(plex_db, "shm_lock_held_elsewhere", lambda *_a, **_k: True)
    return LocalChapters(str(folder), mountinfo_path=str(mountinfo))


def read(backend):
    return backend.read(SOURCE, MACHINE, VERSION, deadline=time.monotonic() + 3)


def images(backend):
    folder = backend.folder / "Media" / "localhost" / HASH[0] / f"{HASH[1:]}.bundle" / "Contents" / "Chapters"
    folder.mkdir(parents=True, exist_ok=True)
    revisions = {}
    for index, color in [(1, "red"), (2, "blue")]:
        path = folder / f"chapter{index}.jpg"
        Image.new("RGB", (32, 18), color).save(path, "JPEG")
        revisions[index] = hashlib.sha256(path.read_bytes()).hexdigest()
    return folder, revisions


def rows(backend):
    with contextlib.closing(sqlite3.connect(plex_db.plex_db_path(str(backend.folder)), isolation_level=None)) as conn:
        return conn.execute("SELECT * FROM taggings ORDER BY id").fetchall()


def mutate(backend, sql, args=()):
    with contextlib.closing(sqlite3.connect(plex_db.plex_db_path(str(backend.folder)), isolation_level=None)) as conn:
        conn.execute(sql, args)
