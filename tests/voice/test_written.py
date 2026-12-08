"""voice.written: the results version of each blob this app wrote."""

from __future__ import annotations

import pytest

from media_preview_generator.results_versions import registry
from media_preview_generator.voice import written


@pytest.fixture
def store(tmp_path):
    return str(tmp_path / "voice.db")


def test_record_and_read(store):
    assert written.record("hash-a", "sha-a", store) is True
    assert written.read_records(store) == {"hash-a": (registry.VOICE_VERSION, "sha-a")}


def test_a_part_without_a_hash_is_not_recorded(store):
    assert written.record(None, "sha", store) is False
    assert written.read_records(store) == {}


def test_a_newer_write_replaces_the_record(store, monkeypatch):
    written.record("hash-a", "sha-1", store)
    monkeypatch.setattr(registry, "VOICE_VERSION", 2)
    written.record("hash-a", "sha-2", store)
    assert written.read_records(store) == {"hash-a": (2, "sha-2")}


def test_count_and_forget_older(store, monkeypatch):
    written.record("old", "sha-old", store)
    monkeypatch.setattr(registry, "VOICE_VERSION", 2)
    written.record("new", "sha-new", store)
    assert written.count_older(2, store) == 1
    written.forget_older(2, store)
    assert written.count_older(2, store) == 0
    assert set(written.read_records(store)) == {"new"}


def test_forget(store):
    written.record("a", "x", store)
    written.record("b", "y", store)
    written.forget(["a"], store)
    assert set(written.read_records(store)) == {"b"}


def test_an_unreadable_store_reads_as_none(tmp_path):
    folder = tmp_path / "is-a-folder"
    folder.mkdir()
    assert written.read_records(str(folder)) is None
    assert written.count_older(2, str(folder)) is None
    assert written.record("a", "x", str(folder)) is False


def test_the_store_is_voice_db_in_the_config_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    assert written.db_path() == str(tmp_path / "voice.db")
