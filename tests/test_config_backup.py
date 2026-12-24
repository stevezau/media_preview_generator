"""The full backup zip: what goes in, and what an uploaded zip must hold before anything is restored from it."""

import errno
import io
import json
import os
import shutil
import sqlite3
import struct
import zipfile
import zlib

import pytest

from media_preview_generator.markers.store import SCHEMA_VERSION, MarkerStore
from media_preview_generator.web import config_backup
from media_preview_generator.web.config_backup import (
    FULL_BACKUP_JSON_FILES,
    BackupRejected,
    check_markers_db,
    extract_full_backup,
    write_full_backup,
)

JSON_BODIES = {
    "settings.json": {"setup_complete": True},
    "schedules.json": {"schedules": {}},
    "webhook_history.json": [],
    "auth.json": {"token": "secret-token-value"},
}


@pytest.fixture
def config_dir(tmp_path):
    folder = tmp_path / "config"
    folder.mkdir()
    return folder


@pytest.fixture
def staging(tmp_path):
    folder = tmp_path / "staging"
    folder.mkdir()
    return folder


def _fill(config_dir, names=FULL_BACKUP_JSON_FILES) -> None:
    for name in names:
        (config_dir / name).write_text(json.dumps(JSON_BODIES[name]))


def _make_markers_db(path, schema_version: int | None = None) -> None:
    store = MarkerStore(str(path))
    store.close()
    if schema_version is not None:
        conn = sqlite3.connect(str(path))
        conn.execute("UPDATE meta SET value=? WHERE key='schema_version'", (str(schema_version),))
        conn.commit()
        conn.close()


def _zip_bytes(entries: list[tuple[str, bytes]], *, compression=zipfile.ZIP_STORED) -> io.BytesIO:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression) as zf:
        for name, data in entries:
            zf.writestr(name, data)
    buffer.seek(0)
    return buffer


def _patch_central(upload: io.BytesIO, offset: int, value: bytes) -> io.BytesIO:
    """The zip with ``value`` written at ``offset`` in the central directory's first entry."""
    raw = bytearray(upload.getvalue())
    at = raw.find(b"PK\x01\x02") + offset
    raw[at : at + len(value)] = value
    return io.BytesIO(bytes(raw))


# Where a central directory entry holds these fields (the zip format's own layout).
_VERSION_NEEDED, _CRC, _FILE_SIZE, _NAME = 6, 16, 24, 46


def _valid_entries() -> list[tuple[str, bytes]]:
    return [("settings.json", json.dumps({"setup_complete": True}).encode())]


def _write_zip(config_dir) -> zipfile.ZipFile:
    buffer = io.BytesIO()
    write_full_backup(str(config_dir), str(config_dir / "auth.json"), buffer)
    buffer.seek(0)
    return zipfile.ZipFile(buffer)


class TestWriteFullBackup:
    def test_zip_holds_each_present_file_when_all_exist(self, config_dir):
        _fill(config_dir)
        _make_markers_db(config_dir / "markers.db")
        buffer = io.BytesIO()

        names = write_full_backup(str(config_dir), str(config_dir / "auth.json"), buffer)

        buffer.seek(0)
        with zipfile.ZipFile(buffer) as zf:
            assert sorted(zf.namelist()) == sorted([*FULL_BACKUP_JSON_FILES, "markers.db"])
            assert json.loads(zf.read("auth.json")) == JSON_BODIES["auth.json"]
        assert sorted(names) == sorted([*FULL_BACKUP_JSON_FILES, "markers.db"])

    def test_zip_leaves_out_files_that_are_absent(self, config_dir):
        _fill(config_dir, ("settings.json",))

        with _write_zip(config_dir) as zf:
            assert zf.namelist() == ["settings.json"]

    def test_zip_never_holds_excluded_files(self, config_dir):
        _fill(config_dir)
        for name in ("flask_secret.key", "jobs.db", "node.json", "settings.json.20260101-100000.bak", "client_id"):
            (config_dir / name).write_text("x")

        with _write_zip(config_dir) as zf:
            assert set(zf.namelist()) == set(FULL_BACKUP_JSON_FILES)

    def test_zip_reads_auth_json_from_the_given_path(self, config_dir, tmp_path):
        _fill(config_dir, ("settings.json",))
        elsewhere = tmp_path / "elsewhere-auth.json"
        elsewhere.write_text(json.dumps({"token": "other"}))
        buffer = io.BytesIO()

        write_full_backup(str(config_dir), str(elsewhere), buffer)

        buffer.seek(0)
        with zipfile.ZipFile(buffer) as zf:
            assert json.loads(zf.read("auth.json")) == {"token": "other"}

    def test_markers_db_in_zip_holds_rows_still_in_wal_when_store_open(self, config_dir, tmp_path):
        _fill(config_dir, ("settings.json",))
        store = MarkerStore(str(config_dir / "markers.db"))
        try:
            store._conn.execute("INSERT INTO meta(key, value) VALUES ('probe', 'in-wal')")
            buffer = io.BytesIO()
            write_full_backup(str(config_dir), str(config_dir / "auth.json"), buffer)
        finally:
            store.close()

        buffer.seek(0)
        out = tmp_path / "out"
        out.mkdir()
        with zipfile.ZipFile(buffer) as zf:
            (out / "markers.db").write_bytes(zf.read("markers.db"))
        conn = sqlite3.connect(str(out / "markers.db"))
        try:
            assert conn.execute("SELECT value FROM meta WHERE key='probe'").fetchone() == ("in-wal",)
        finally:
            conn.close()


def _oversize_json_entries(monkeypatch) -> list[tuple[str, bytes]]:
    monkeypatch.setattr(config_backup, "MAX_JSON_BYTES", 64)
    return [("settings.json", b'{"pad": "' + b"x" * 200 + b'"}')]


class TestExtractRejects:
    @pytest.mark.parametrize(
        "case",
        [
            "not-zip",
            "missing-settings",
            "unknown-name",
            "dotdot",
            "absolute",
            "subfolder",
            "duplicate",
            "encrypted",
            "declared-oversize",
            "lzma",
            "json-syntax",
            "json-empty",
            "json-not-utf8",
            "json-truncated",
            "json-binary",
            "markers-corrupt",
            "markers-newer",
        ],
    )
    def test_extract_rejects(self, case, staging, tmp_path, monkeypatch):
        valid = _valid_entries()
        if case == "not-zip":
            upload = io.BytesIO(b"this is not a zip")
        elif case == "missing-settings":
            upload = _zip_bytes([("schedules.json", b"{}")])
        elif case == "unknown-name":
            upload = _zip_bytes([*valid, ("flask_secret.key", b"x")])
        elif case == "dotdot":
            upload = _zip_bytes([*valid, ("../settings.json", b"{}")])
        elif case == "absolute":
            upload = _zip_bytes([*valid, ("/settings.json", b"{}")])
        elif case == "subfolder":
            upload = _zip_bytes([*valid, ("sub/settings.json", b"{}")])
        elif case == "duplicate":
            with pytest.warns(UserWarning):
                upload = _zip_bytes([*valid, ("settings.json", b"{}")])
        elif case == "encrypted":
            upload = _zip_bytes(valid)
            raw = bytearray(upload.getvalue())
            # Set the encryption bit in both the local header and the central directory entry.
            local = raw.find(b"PK\x03\x04")
            central = raw.find(b"PK\x01\x02")
            raw[local + 6] |= 1
            raw[central + 8] |= 1
            upload = io.BytesIO(bytes(raw))
        elif case == "declared-oversize":
            upload = _zip_bytes(_oversize_json_entries(monkeypatch))
        elif case == "lzma":
            upload = _zip_bytes(valid, compression=zipfile.ZIP_LZMA)
        elif case == "json-syntax":
            upload = _zip_bytes([("settings.json", b"{not json")])
        elif case == "json-empty":
            upload = _zip_bytes([("settings.json", b"")])
        elif case == "json-not-utf8":
            upload = _zip_bytes([("settings.json", b'{"a": "\xff\xfe"}')])
        elif case == "json-truncated":
            upload = _zip_bytes([("settings.json", b'{"a": [1, 2')])
        elif case == "json-binary":
            upload = _zip_bytes([("settings.json", bytes(range(256)))])
        elif case == "markers-corrupt":
            good = tmp_path / "good.db"
            _make_markers_db(good)
            data = bytearray(good.read_bytes())
            data[4096:] = b"\xff" * (len(data) - 4096)
            upload = _zip_bytes([*valid, ("markers.db", bytes(data))])
        else:
            newer = tmp_path / "newer.db"
            _make_markers_db(newer, schema_version=SCHEMA_VERSION + 1)
            upload = _zip_bytes([*valid, ("markers.db", newer.read_bytes())])

        with pytest.raises(BackupRejected) as excinfo:
            extract_full_backup(upload, str(staging))

        assert "Nothing was changed." in str(excinfo.value)

    def test_a_zip_made_by_newer_software_is_refused(self, staging):
        upload = _patch_central(_zip_bytes(_valid_entries()), _VERSION_NEEDED, bytes([99]))

        with pytest.raises(BackupRejected, match="isn't a zip file this app can read"):
            extract_full_backup(upload, str(staging))

    def test_an_entry_name_that_is_not_text_is_refused(self, staging):
        raw = bytearray(_zip_bytes(_valid_entries()).getvalue())
        central = raw.find(b"PK\x01\x02")
        raw[central + 9] |= 0x08  # the name is declared to be UTF-8
        raw[central + _NAME] = 0xFF

        with pytest.raises(BackupRejected, match="isn't a zip file this app can read"):
            extract_full_backup(io.BytesIO(bytes(raw)), str(staging))

    @pytest.mark.parametrize("on_disk", [False, True], ids=["in-memory", "on-disk"])
    def test_an_entry_that_starts_before_the_file_is_refused(self, staging, tmp_path, on_disk):
        # A central directory said to start too late makes every entry's position negative. A small upload is held in
        # memory and a large one in a file, and seeking there raises a different error in each.
        raw = bytearray(_zip_bytes(_valid_entries()).getvalue())
        end = raw.rfind(b"PK\x05\x06")
        start = struct.unpack("<I", raw[end + 16 : end + 20])[0]
        raw[end + 16 : end + 20] = struct.pack("<I", start + 40)
        (tmp_path / "upload.zip").write_bytes(raw)

        with (
            (tmp_path / "upload.zip").open("rb") if on_disk else io.BytesIO(bytes(raw)) as upload,
            pytest.raises(BackupRejected, match="can't be read|isn't a zip file"),
        ):
            extract_full_backup(upload, str(staging))

    def test_very_deeply_nested_json_is_refused(self, staging):
        upload = _zip_bytes([("settings.json", b"[" * 200_000)], compression=zipfile.ZIP_DEFLATED)

        with pytest.raises(BackupRejected, match="settings.json can't be read"):
            extract_full_backup(upload, str(staging))

    @pytest.mark.parametrize("crc_of_the_declared_part", [False, True])
    def test_an_entry_larger_than_it_says_writes_no_more_than_it_says(self, staging, crc_of_the_declared_part):
        body = b'{"pad": "' + b"x" * 5_000_000 + b'"}'
        declared = 100
        upload = _zip_bytes([("settings.json", body)], compression=zipfile.ZIP_DEFLATED)
        upload = _patch_central(upload, _FILE_SIZE, struct.pack("<I", declared))
        if crc_of_the_declared_part:
            upload = _patch_central(upload, _CRC, struct.pack("<I", zlib.crc32(body[:declared])))

        with pytest.raises(BackupRejected, match="settings.json can't be read"):
            extract_full_backup(upload, str(staging))

        assert (staging / "settings.json").stat().st_size <= declared

    def test_a_full_disk_is_not_blamed_on_the_backup(self, staging, monkeypatch):
        def disk_full(source, target, length=0):
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(shutil, "copyfileobj", disk_full)

        with pytest.raises(OSError, match="No space left on device"):
            extract_full_backup(_zip_bytes(_valid_entries()), str(staging))

    def test_unknown_name_is_named_in_the_message(self, staging):
        upload = _zip_bytes([*_valid_entries(), ("flask_secret.key", b"x")])

        with pytest.raises(BackupRejected, match="flask_secret.key, which a backup never holds"):
            extract_full_backup(upload, str(staging))

    def test_newer_schema_says_to_update(self, staging, tmp_path):
        newer = tmp_path / "newer.db"
        _make_markers_db(newer, schema_version=SCHEMA_VERSION + 1)
        upload = _zip_bytes([*_valid_entries(), ("markers.db", newer.read_bytes())])

        with pytest.raises(BackupRejected, match="saved by a newer version"):
            extract_full_backup(upload, str(staging))


class TestExtractAccepts:
    def test_extract_stages_inside_staging_dir_when_valid(self, config_dir, staging):
        _fill(config_dir)
        _make_markers_db(config_dir / "markers.db")
        upload = io.BytesIO()
        write_full_backup(str(config_dir), str(config_dir / "auth.json"), upload)
        upload.seek(0)

        staged = extract_full_backup(upload, str(staging))

        assert set(staged) == {*FULL_BACKUP_JSON_FILES, "markers.db"}
        for name, path in staged.items():
            assert path == os.path.join(str(staging), name)
            assert os.path.isfile(path)
            assert os.stat(path).st_mode & 0o777 == 0o600, f"{name} holds tokens"
        assert json.loads(open(staged["auth.json"]).read()) == JSON_BODIES["auth.json"]

    def test_extract_accepts_an_older_markers_schema(self, staging, tmp_path):
        older = tmp_path / "older.db"
        _make_markers_db(older, schema_version=SCHEMA_VERSION - 1)
        upload = _zip_bytes([*_valid_entries(), ("markers.db", older.read_bytes())])

        staged = extract_full_backup(upload, str(staging))

        assert "markers.db" in staged


class TestCheckMarkersDb:
    def test_current_schema_passes(self, tmp_path):
        _make_markers_db(tmp_path / "m.db")

        check_markers_db(str(tmp_path / "m.db"))

    def test_older_schema_passes(self, tmp_path):
        _make_markers_db(tmp_path / "m.db", schema_version=SCHEMA_VERSION - 1)

        check_markers_db(str(tmp_path / "m.db"))

    def test_newer_schema_is_refused(self, tmp_path):
        _make_markers_db(tmp_path / "m.db", schema_version=SCHEMA_VERSION + 1)

        with pytest.raises(BackupRejected, match="newer version"):
            check_markers_db(str(tmp_path / "m.db"))

    def test_damaged_file_is_refused(self, tmp_path):
        _make_markers_db(tmp_path / "m.db")
        data = bytearray((tmp_path / "m.db").read_bytes())
        data[4096:] = b"\xff" * (len(data) - 4096)
        (tmp_path / "m.db").write_bytes(bytes(data))

        with pytest.raises(BackupRejected, match="Intro & Credits database is damaged"):
            check_markers_db(str(tmp_path / "m.db"))

    @pytest.mark.parametrize(
        "change",
        [
            pytest.param("DELETE FROM meta WHERE key='schema_version'", id="no-version"),
            pytest.param("UPDATE meta SET value='new' WHERE key='schema_version'", id="version-not-a-number"),
            pytest.param("DROP TABLE meta", id="another-app's-database"),
        ],
    )
    def test_a_healthy_database_without_a_version_is_refused(self, tmp_path, change):
        _make_markers_db(tmp_path / "m.db")
        conn = sqlite3.connect(str(tmp_path / "m.db"))
        conn.execute(change)
        conn.commit()
        conn.close()

        with pytest.raises(BackupRejected, match="Intro & Credits database is damaged"):
            check_markers_db(str(tmp_path / "m.db"))

    def test_an_empty_version_is_refused(self, tmp_path):
        conn = sqlite3.connect(str(tmp_path / "m.db"))
        conn.execute("CREATE TABLE meta (key TEXT, value TEXT)")
        conn.execute("INSERT INTO meta VALUES ('schema_version', NULL)")
        conn.commit()
        conn.close()

        with pytest.raises(BackupRejected, match="Intro & Credits database is damaged"):
            check_markers_db(str(tmp_path / "m.db"))

    def test_a_database_that_fails_its_integrity_check_is_refused(self, tmp_path):
        # Readable, with a version, and still broken: a NULL in a column that can't hold one.
        _make_markers_db(tmp_path / "m.db")
        conn = sqlite3.connect(str(tmp_path / "m.db"))
        conn.execute("CREATE TABLE extra (x)")
        conn.execute("INSERT INTO extra VALUES (NULL)")
        conn.execute("PRAGMA writable_schema=ON")
        conn.execute("UPDATE sqlite_master SET sql='CREATE TABLE extra (x NOT NULL)' WHERE name='extra'")
        conn.commit()
        conn.close()

        with pytest.raises(BackupRejected, match="Intro & Credits database is damaged") as excinfo:
            check_markers_db(str(tmp_path / "m.db"))

        assert excinfo.value.__cause__ is None

    def test_a_file_that_is_not_a_database_is_refused(self, tmp_path):
        (tmp_path / "m.db").write_bytes(b"not a database" * 100)

        with pytest.raises(BackupRejected, match="Intro & Credits database is damaged"):
            check_markers_db(str(tmp_path / "m.db"))
