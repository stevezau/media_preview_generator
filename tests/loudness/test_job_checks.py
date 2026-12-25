"""What a loudness file run reads, reports and records around its writes (loudness.job)."""

# ruff: noqa: F811 - imported fixtures
from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import MagicMock, patch

from media_preview_generator.loudness import job, measured, plex_db, undecodable
from media_preview_generator.loudness.plex_db import decode_extra_data
from media_preview_generator.markers.publishers.base import Capability, PublishError
from media_preview_generator.output.plex_hash import calculate_plex_hash
from media_preview_generator.results_versions import registry
from tests.loudness.conftest import record_at

from .test_job import _item, _loudness_failures, _streams, ctx, health_store, media  # noqa: F401 - fixtures
from .test_plex_db import FIELDS, db  # noqa: F401 - the fixture

MEASURED = {**FIELDS, "ln:loudness": "-21.75"}


def test_a_failed_read_back_is_not_called_a_failure_to_read_the_streams(ctx, db, media):
    for stream_id in (11, 12):
        plex_db.write_stream(db, stream_id, FIELDS, deadline=1e12)
    plex_db.mark_item(db, 1, deadline=1e12)
    refused = "Couldn't confirm the loudness in Plex: Plex didn't answer. It is checked again on the next job."
    db.verify_streams = MagicMock(side_effect=PublishError(refused, state=Capability.UNREACHABLE))

    with patch.object(job, "GuardedLoudnessDb", type(db)):
        outcome = job.check_item(_item(media), ctx=ctx)

    assert outcome.outcome_key == job.WAITING
    assert [row["message"] for row in outcome.publisher_rows] == [refused]


def test_a_worker_compares_the_file_with_plex_once_per_server(ctx, db, media):
    with (
        patch.object(job.analyze, "run_many", return_value={1: FIELDS, 2: FIELDS}),
        patch.object(job, "calculate_plex_hash", wraps=calculate_plex_hash) as hashed,
    ):
        outcome = job.process_item(_item(media), ctx=ctx)

    assert outcome.outcome_key == job.WRITTEN, outcome.message
    assert hashed.call_count == 1


def test_a_file_swapped_while_the_item_is_read_waits(ctx, db, media):
    real = job.read_item_snapshot

    def swap_then_read(*args, **kwargs):
        Path(media).write_bytes(b"another file")
        return real(*args, **kwargs)

    with (
        patch.object(job, "read_item_snapshot", side_effect=swap_then_read),
        patch.object(job.analyze, "run_many") as run_many,
    ):
        outcome = job.process_item(_item(media), ctx=ctx)

    assert outcome.outcome_key == job.WAITING
    run_many.assert_not_called()


def test_marking_uses_the_jobs_skip_list_when_the_store_turns_unreadable(ctx, db, media, monkeypatch):
    part_hash = calculate_plex_hash(media)
    assert undecodable.record(part_hash, 2, "aac", "no decoder", undecodable.ffmpeg_identity(ctx.ffmpeg))

    def measure_then_lose_the_store(*args, **kwargs):
        monkeypatch.setattr(undecodable, "_read", lambda *a: None)
        return FIELDS

    with patch.object(job.analyze, "run", side_effect=measure_then_lose_the_store):
        outcome = job.process_item(_item(media), ctx=ctx)

    assert outcome.outcome_key == job.WRITTEN, outcome.message
    assert job.read_streams(db, ["/data/kids/Puffin Rock S01E34.mp4"], deadline=1e12)[0][0].item_marked


def test_a_bad_track_inside_a_good_batch_is_recorded_for_library_health(ctx, db, media, health_store):
    results = {1: FIELDS, 2: job.analyze.LoudnessUnmeasurable("ffmpeg omitted the loudnorm report for stream 2")}

    with patch.object(job.analyze, "run_many", return_value=results):
        outcome = job.process_item(_item(media), ctx=ctx)

    assert outcome.outcome_key == job.FAILED
    assert _loudness_failures(health_store) == {media}


def _list_the_file_under_a_second_item(db) -> None:
    with sqlite3.connect(db._path()) as conn:
        conn.execute("INSERT INTO metadata_items (id, metadata_type, title) VALUES (2, 4, 'Ep')")
        conn.execute("INSERT INTO media_items (id, metadata_item_id, duration) VALUES (2, 2, 424000)")
        conn.execute(
            "INSERT INTO media_parts (id, media_item_id, file, hash, size) "
            "SELECT 2, 2, file, hash, size FROM media_parts WHERE id = 1"
        )
        conn.execute(
            'INSERT INTO media_streams (id, stream_type_id, "index", codec, extra_data, media_part_id, media_item_id) '
            'SELECT id + 10, stream_type_id, "index", codec, extra_data, 2, 2 FROM media_streams WHERE id = 11'
        )


def _recorded_older_under_two_items(ctx, db, media, monkeypatch) -> str:
    """Stream 1 measured by this app at version 1 and listed twice; stream 2 is Plex's own."""
    for stream_id in (11, 12):
        plex_db.write_stream(db, stream_id, FIELDS, deadline=1e12)
    _list_the_file_under_a_second_item(db)
    part_hash = calculate_plex_hash(media)
    record_at(1, "plex1", part_hash, 1, "aac", fingerprint=measured.fingerprint(FIELDS))
    monkeypatch.setattr(registry, "LOUDNESS_VERSION", 2)
    ctx.redo_older = True
    return part_hash


def _loudness_of(db, stream_id: int) -> str:
    return decode_extra_data(_streams(db)[stream_id])[0]["ln:loudness"]


def test_a_redo_replaces_every_copy_of_a_file_plex_lists_twice(ctx, db, media, monkeypatch):
    part_hash = _recorded_older_under_two_items(ctx, db, media, monkeypatch)

    with patch.object(job.analyze, "run", return_value=MEASURED) as run:
        outcome = job.process_item(_item(media), ctx=ctx)

    assert outcome.outcome_key == job.WRITTEN, outcome.message
    run.assert_called_once()
    assert [_loudness_of(db, 11), _loudness_of(db, 21)] == ["-21.75", "-21.75"]
    assert measured.read_records()[("plex1", part_hash, 1, "aac")] == (2, measured.fingerprint(MEASURED))


def test_a_redo_stopped_between_two_copies_keeps_its_record_for_the_second(ctx, db, media, monkeypatch):
    part_hash = _recorded_older_under_two_items(ctx, db, media, monkeypatch)
    real_write = job.write_stream

    def busy_on_the_second_copy(database, stream_id, *args, **kwargs):
        if stream_id == 21:
            raise job.DatabaseBusyError("Plex database busy")
        return real_write(database, stream_id, *args, **kwargs)

    with (
        patch.object(job.analyze, "run", return_value=MEASURED),
        patch.object(job, "write_stream", side_effect=busy_on_the_second_copy),
    ):
        assert job.process_item(_item(media), ctx=ctx).outcome_key == job.WAITING
    assert measured.read_records()[("plex1", part_hash, 1, "aac")][0] == 1

    ctx._measured = None  # the next job
    with patch.object(job.analyze, "run", return_value=MEASURED):
        outcome = job.process_item(_item(media), ctx=ctx)

    assert outcome.outcome_key == job.WRITTEN, outcome.message
    assert [_loudness_of(db, 11), _loudness_of(db, 21)] == ["-21.75", "-21.75"]
    assert measured.read_records()[("plex1", part_hash, 1, "aac")] == (2, measured.fingerprint(MEASURED))
