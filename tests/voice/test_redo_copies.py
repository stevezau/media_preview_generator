"""A redo of a file Plex lists under two items (voice.job)."""

# ruff: noqa: F811 - imported fixtures
from __future__ import annotations

import hashlib

from media_preview_generator.markers.publishers.base import DatabaseBusyError
from media_preview_generator.output.plex_hash import calculate_plex_hash
from media_preview_generator.results_versions import registry
from media_preview_generator.voice import job, written
from media_preview_generator.voice.plex_db import LocalVoiceDb
from tests.voice.conftest import execute, make_blob, plex  # noqa: F401 - fixtures
from tests.voice.job_env import Env, _own_config_dir, env  # noqa: F401 - fixtures


def _list_the_file_under_a_second_item(env: Env) -> None:
    execute(env.plex.lib, "INSERT INTO metadata_items (id, metadata_type, title) VALUES (2, 1, 'Film')")
    execute(
        env.plex.lib,
        "INSERT INTO media_items (id, metadata_item_id, duration, library_section_id) "
        "SELECT 2, 2, duration, library_section_id FROM media_items WHERE id = 1",
    )
    execute(
        env.plex.lib,
        "INSERT INTO media_parts (id, media_item_id, file, hash, size, updated_at) "
        "SELECT 2, 2, file, hash, size, updated_at FROM media_parts WHERE id = 1",
    )
    execute(
        env.plex.lib,
        'INSERT INTO media_streams (id, stream_type_id, "index", codec, language, media_part_id, media_item_id) '
        'SELECT id + 100, stream_type_id, "index", codec, language, 2, 2 FROM media_streams WHERE media_part_id = 1',
    )


def _new_speech_map(monkeypatch) -> bytes:
    """A later version finds speech elsewhere; the blob it encodes."""
    monkeypatch.setattr(job.analyze, "run", lambda *a, **k: [second == 7 for second in range(a[3])])
    return make_blob(speech=(7,))


def _redo_at_version_2(env: Env, monkeypatch) -> None:
    monkeypatch.setattr(registry, "VOICE_VERSION", 2)
    env.ctx.redo_older = True
    env.ctx._blob_ids.clear()
    env.ctx._records = None


def _written_twice_at_version_1(env: Env) -> str:
    _list_the_file_under_a_second_item(env)
    assert env.process().outcome_key == job.WRITTEN
    assert len(env.blobs()) == 2
    return calculate_plex_hash(str(env.path))


def test_a_redo_replaces_the_blob_of_every_copy(env, monkeypatch):
    part_hash = _written_twice_at_version_1(env)
    new_blob = _new_speech_map(monkeypatch)
    _redo_at_version_2(env, monkeypatch)

    assert env.process().outcome_key == job.WRITTEN

    assert [blob for _part, blob in env.blobs()] == [new_blob, new_blob]
    assert written.read_records()[("plex1", part_hash)] == (2, hashlib.sha256(new_blob).hexdigest())


def test_a_redo_stopped_between_two_copies_keeps_its_record_for_the_second(env, monkeypatch):
    part_hash = _written_twice_at_version_1(env)
    new_blob = _new_speech_map(monkeypatch)
    _redo_at_version_2(env, monkeypatch)
    real_write = LocalVoiceDb.write_part

    def busy_on_the_second_copy(db, part_id, *args, **kwargs):
        if part_id == 2:
            raise DatabaseBusyError("Plex database busy")
        return real_write(db, part_id, *args, **kwargs)

    monkeypatch.setattr(LocalVoiceDb, "write_part", busy_on_the_second_copy)
    assert env.process().outcome_key == job.WAITING
    assert written.read_records()[("plex1", part_hash)][0] == 1

    monkeypatch.setattr(LocalVoiceDb, "write_part", real_write)
    _redo_at_version_2(env, monkeypatch)
    assert env.process().outcome_key == job.WRITTEN

    assert [blob for _part, blob in env.blobs()] == [new_blob, new_blob]
    assert written.read_records()[("plex1", part_hash)] == (2, hashlib.sha256(new_blob).hexdigest())
