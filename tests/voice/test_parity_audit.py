"""scripts/voice_parity_audit.py: Plex's voice activity against this app's, read-only."""

from __future__ import annotations

import io
import os
import sqlite3

import pytest

from media_preview_generator.markers.publishers.plex_db import encode_extra_data
from media_preview_generator.voice import blob as voice_blob
from scripts import voice_parity_audit as audit
from tests.voice.conftest import FILE, SECONDS, execute, make_blob

pytestmark = pytest.mark.tooling

PLEX_BITS = [s in (2, 3, 4) for s in range(SECONDS)]


def _blob_row(plex, part_id: int = 1) -> None:
    execute(
        plex.blobs,
        "INSERT INTO blobs (blob, linked_type, linked_id, created_at, blob_type) VALUES (?, 'media_part', ?, 1, 8)",
        (make_blob(), part_id),
    )


def _run(plex, analyzer, maps=()):
    lib, blobs = audit.open_readonly(str(plex.lib)), audit.open_readonly(str(plex.blobs))
    out, err = io.StringIO(), io.StringIO()
    try:
        rows = audit.audit(lib, blobs, [1], analyzer, audit.parse_maps(maps), out=out, err=err)
    finally:
        lib.close()
        blobs.close()
    return rows, out.getvalue(), err.getvalue()


def test_exact_and_dolby_rows_with_stub_analyzer(plex):
    _blob_row(plex)
    execute(plex.lib, "UPDATE media_streams SET channels = 6 WHERE id = 12")
    seen = []

    def exact(path, index, seconds):
        seen.append((path, index, seconds))
        return list(PLEX_BITS)

    rows, out, _ = _run(plex, exact, ["/data=/media"])
    assert seen == [("/media/movies/Film (2020)/Film (2020).mkv", 2, SECONDS)]
    assert out.strip() == "1|ac3|6|10|0|0.00|0"
    assert audit.exit_code(rows) == 0

    shifted = [not bit for bit in PLEX_BITS[:2]] + PLEX_BITS[2:]
    rows, out, _ = _run(plex, lambda *_: shifted)
    assert out.strip() == "1|ac3|6|10|2|20.00|0"
    assert rows[0].dolby
    assert audit.exit_code(rows) == 0
    assert audit.summarize(rows) == [("ac3", 1, 10, 2, 20.0)]


def test_a_plex_map_longer_than_the_file_counts_only_the_files_seconds(plex):
    """Plex's map for some files runs on past the end of the file; the seconds the file has still match."""
    _blob_row(plex)
    execute(plex.lib, "UPDATE media_streams SET channels = 2 WHERE id = 12")

    rows, out, _ = _run(plex, lambda *_: list(PLEX_BITS[:6]))

    assert out.strip() == "1|ac3|2|6|0|0.00|4"
    assert audit.exit_code(rows) == 0


@pytest.mark.parametrize(
    ("codec", "channels", "gates"),
    [
        ("aac", 2, True),
        ("aac", 6, True),
        ("dts", 6, True),
        ("flac", 2, True),
        ("ac3", 2, True),
        ("ac3", 6, False),
        ("eac3", 6, False),
        ("truehd", 8, False),
    ],
)
def test_exit_code_rule_each_codec_class(codec, channels, gates):
    assert audit.exit_code([audit.Row(1, codec, channels, 100, 1)]) == int(gates)
    assert audit.exit_code([audit.Row(1, codec, channels, 100, 0)]) == 0


def test_never_writes(plex):
    _blob_row(plex)

    def snapshot():
        return {p: (p.read_bytes(), os.stat(p).st_mtime_ns) for p in (plex.lib, plex.blobs)}

    before = snapshot()
    _run(plex, lambda *_: list(PLEX_BITS))
    lib, blobs = audit.open_readonly(str(plex.lib)), audit.open_readonly(str(plex.blobs))
    try:
        audit.failed_part_ids(lib, blobs)
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            lib.execute("DELETE FROM media_parts")
    finally:
        lib.close()
        blobs.close()
    assert snapshot() == before
    with pytest.raises(ValueError, match="mode=ro"):
        audit.open_readonly(f"file:{plex.lib}")


def test_failed_listing(plex, capsys):
    _blob_row(plex)
    errored = encode_extra_data({"pv:vadErrorCount": "4"})
    execute(
        plex.lib, "INSERT INTO media_parts (id, media_item_id, file, extra_data) VALUES (2, 1, '/x.mkv', ?)", (errored,)
    )
    execute(
        plex.lib, "INSERT INTO media_parts (id, media_item_id, file, extra_data) VALUES (3, 1, '/y.mkv', ?)", (errored,)
    )
    _blob_row(plex, 3)
    folder = plex.folder
    assert audit.main(["--plex-config", str(folder), "--failed"]) == 0
    assert capsys.readouterr().out.split() == ["2"]


def test_pure_helpers():
    assert audit.map_path("/data/a/b.mkv", audit.parse_maps(["/data=/media", "/data/a=/other"])) == "/other/b.mkv"
    assert audit.map_path("/datax/a.mkv", audit.parse_maps(["/data=/media"])) == "/datax/a.mkv"
    # Only seconds both maps cover count: Plex's map can stop with the audio or run on past the end of the file.
    assert audit.count_differing([True, False], [True, False, True]) == 0
    assert audit.count_differing([True, False, True, True], [True, True]) == 1
    assert audit.choose_part_ids([5, 1, 3], wanted=[3, 9], sample=None, seed=None) == [3]
    assert audit.choose_part_ids(list(range(50)), wanted=[], sample=5, seed=1) == audit.choose_part_ids(
        list(range(50)), wanted=[], sample=5, seed=1
    )
    assert voice_blob.decode(make_blob()) == PLEX_BITS
    assert FILE
