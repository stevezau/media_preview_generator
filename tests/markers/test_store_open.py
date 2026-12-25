"""Opening markers.db: the copy made before a schema upgrade, and what a database that can't be opened says."""

import os
import sqlite3

import pytest
from loguru import logger

from media_preview_generator.markers import store as store_mod
from media_preview_generator.markers.store import MarkerStore, get_marker_store, reset_marker_store


def _database(path: str, *, schema: int | None = None) -> None:
    """A markers.db as this build makes it, recorded as ``schema`` when one is given."""
    MarkerStore(path).close()
    if schema is not None:
        raw = sqlite3.connect(path)
        raw.execute("UPDATE meta SET value=? WHERE key='schema_version'", (str(schema),))
        raw.commit()
        raw.close()


def _schema_of(path: str) -> int:
    raw = sqlite3.connect(path)
    try:
        return int(raw.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0])
    finally:
        raw.close()


@pytest.fixture
def next_schema(monkeypatch):
    """A build one schema ahead of this one."""
    monkeypatch.setattr(store_mod, "SCHEMA_VERSION", store_mod.SCHEMA_VERSION + 1)
    return store_mod.SCHEMA_VERSION


@pytest.fixture
def singleton():
    reset_marker_store()
    yield
    reset_marker_store()


def test_the_next_schema_copies_the_database_beside_the_older_copy(tmp_path, monkeypatch):
    path = str(tmp_path / "markers.db")
    current = store_mod.SCHEMA_VERSION
    _database(path)
    older_copy = tmp_path / f"markers.db.pre-v{current}.bak"
    older_copy.write_bytes(b"the copy made before the last upgrade")
    monkeypatch.setattr(store_mod, "SCHEMA_VERSION", current + 1)

    MarkerStore(path).close()

    assert _schema_of(path + f".pre-v{current + 1}.bak") == current
    assert _schema_of(path) == current + 1
    assert older_copy.read_bytes() == b"the copy made before the last upgrade"


def test_a_copy_that_fails_leaves_no_file_and_the_upgrade_goes_on(tmp_path, monkeypatch, next_schema):
    path = str(tmp_path / "markers.db")
    monkeypatch.setattr(store_mod, "SCHEMA_VERSION", next_schema - 1)
    _database(path)
    monkeypatch.setattr(store_mod, "SCHEMA_VERSION", next_schema)
    replace = os.replace

    def full_disk(source, target):
        if str(source).endswith(".partial"):
            raise OSError("No space left on device")
        replace(source, target)

    monkeypatch.setattr(os, "replace", full_disk)
    warnings: list[str] = []
    sink = logger.add(warnings.append, level="WARNING", format="{message}")
    try:
        MarkerStore(path).close()
    finally:
        logger.remove(sink)

    assert _schema_of(path) == next_schema
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.endswith((".bak", ".partial"))) == []
    assert any("Couldn't copy markers.db" in line and "No space left" in line for line in warnings)


def test_a_newer_database_names_the_copy_this_version_opens(tmp_path):
    path = str(tmp_path / "markers.db")
    current = store_mod.SCHEMA_VERSION
    _database(path + f".pre-v{current + 1}.bak", schema=current)
    _database(path + f".pre-v{current + 2}.bak")
    raw = sqlite3.connect(path + f".pre-v{current + 2}.bak")
    raw.execute("UPDATE meta SET value=? WHERE key='schema_version'", (str(current + 1),))
    raw.commit()
    raw.close()
    _database(path, schema=current + 2)

    with pytest.raises(store_mod.MarkerStoreUnavailable, match="newer version") as refused:
        MarkerStore(path)

    assert f"put markers.db.pre-v{current + 1}.bak back as markers.db" in str(refused.value)


def test_a_newer_database_without_a_copy_names_none(tmp_path):
    path = str(tmp_path / "markers.db")
    _database(path, schema=store_mod.SCHEMA_VERSION + 1)

    with pytest.raises(store_mod.MarkerStoreUnavailable, match="newer version") as refused:
        MarkerStore(path)

    assert ".bak" not in str(refused.value)


def test_a_damaged_database_says_to_put_a_backup_back(tmp_path, singleton, monkeypatch):
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    (tmp_path / "markers.db").write_bytes(b"this is not a database, whatever its name says" * 100)
    _database(str(tmp_path / f"markers.db.pre-v{store_mod.SCHEMA_VERSION}.bak"), schema=store_mod.SCHEMA_VERSION - 1)

    with pytest.raises(store_mod.MarkerStoreUnavailable, match="damaged") as refused:
        get_marker_store()

    assert f"markers.db.pre-v{store_mod.SCHEMA_VERSION}.bak" in str(refused.value)


def test_a_locked_database_is_not_reported_as_damaged(tmp_path, monkeypatch, singleton):
    def locked(*_args):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store_mod, "MarkerStore", locked)
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))

    with pytest.raises(sqlite3.OperationalError, match="locked"):
        get_marker_store()
