"""A small Plex library database with loudness rows, shared by the loudness and node tests."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from media_preview_generator.plex_db.codec import encode_extra_data
from media_preview_generator.plex_db.database import LocalPlexDb
from media_preview_generator.plex_db.locks import plex_db_path

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "markers"

# A stream Plex analysed itself (Plex 1.43.4).
PLEX_ANALYSED = (
    '{"ln:gainOffset":"0.21","ln:loudness":"-23.23","ln:loudnessAnalysisVersion":"0.02","ln:lra":"7.30",'
    '"ln:peak":"-8.57","ln:threshold":"-33.93","ma:audioChannelLayout":"stereo","ma:profile":"he-aac",'
    '"ma:samplingRate":"48000","ma:streamIdentifier":"2","url":"ln%3AgainOffset=0%2E21&ln%3Aloudness=-23%2E23&'
    "ln%3AloudnessAnalysisVersion=0%2E02&ln%3Alra=7%2E30&ln%3Apeak=-8%2E57&ln%3Athreshold=-33%2E93&"
    'ma%3AaudioChannelLayout=stereo&ma%3Aprofile=he-aac&ma%3AsamplingRate=48000&ma%3AstreamIdentifier=2"}'
)

FIELDS = {k: v for k, v in json.loads(PLEX_ANALYSED).items() if k.startswith("ln:")}

BEFORE = encode_extra_data({k: v for k, v in json.loads(PLEX_ANALYSED).items() if k.startswith("ma:")})

FILE = "/data/kids/Puffin Rock S01E34.mp4"

# metadata_items' title-update search triggers, from production 1.43.4 (2026-09-30). Their FTS table needs Plex's own
# tokenizer and is left out, so a write that fired one would fail with "no such table".
PLEX_ITEM_TRIGGERS = """
CREATE TRIGGER fts4_metadata_titles_before_update_icu BEFORE UPDATE OF title, title_sort, original_title ON
metadata_items BEGIN DELETE FROM fts4_metadata_titles_icu WHERE docid=old.rowid; END;
CREATE TRIGGER fts4_metadata_titles_after_update_icu AFTER UPDATE OF title, title_sort, original_title ON
metadata_items BEGIN INSERT INTO fts4_metadata_titles_icu(docid, title, title_sort, original_title)
VALUES(new.rowid, new.title, new.title_sort, new.original_title); END;
"""


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = Path(plex_db_path(str(tmp_path / "Plex Media Server")))
    path.parent.mkdir(parents=True)
    conn = sqlite3.connect(path)
    conn.executescript("BEGIN;\n" + (FIX / "plex_schema_1_43.sql").read_text() + PLEX_ITEM_TRIGGERS + "\nCOMMIT;")
    conn.execute("INSERT INTO metadata_items (id, metadata_type, title) VALUES (1, 4, 'Ep')")
    conn.execute("INSERT INTO media_items (id, metadata_item_id, duration) VALUES (1, 1, 424000)")
    conn.execute("INSERT INTO media_parts (id, media_item_id, file) VALUES (1, 1, ?)", (FILE,))
    streams = [(10, 1, 0, "h264", None), (11, 2, 1, "aac", BEFORE), (12, 2, 2, "aac", None)]
    conn.executemany(
        'INSERT INTO media_streams (id, stream_type_id, "index", codec, extra_data, media_part_id, media_item_id) '
        "VALUES (?, ?, ?, ?, ?, 1, 1)",
        streams,
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    return LocalPlexDb(lambda: str(path))


SILENT = {**FIELDS, "ln:loudness": "-inf", "ln:gainOffset": "inf"}
