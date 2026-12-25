"""The full backup: one zip of the app's config files and Intro & Credits data, and the checks on one uploaded.

An uploaded zip is untrusted. Entry names are compared with a fixed list and never used as paths: each allowed
entry is written to a path built here, so nothing in the zip can land anywhere else.
"""

import json
import os
import shutil
import sqlite3
import tempfile
import zipfile
import zlib
from typing import BinaryIO
from urllib.parse import quote

from ..markers.store import SCHEMA_VERSION, backup_database

# In the order a restore puts them back. Settings first: the others are read against it. auth.json last, so a restore
# that stops early keeps the token the script or browser in use already has.
# A new file also needs its shape in api_settings._BACKUP_SHAPES and, if the app keeps it in memory, a reload in
# api_settings._put_back.
FULL_BACKUP_JSON_FILES = ("settings.json", "schedules.json", "webhook_history.json", "auth.json")
MARKERS_DB = "markers.db"
_ALLOWED_NAMES = frozenset((*FULL_BACKUP_JSON_FILES, MARKERS_DB))

MAX_UPLOAD_BYTES = 2 * 1024**3
MAX_JSON_BYTES = 32 * 1024**2
MAX_MARKERS_DB_BYTES = 4 * 1024**3

_CHUNK = 1024 * 1024
# What zipfile raises on a damaged or made-up zip. RuntimeError: a zip made by newer software (NotImplementedError) or a
# locked one. ValueError: an entry name that isn't text, or a negative position. OverflowError: a position past what a
# file can have.
_BAD_ZIP_ERRORS = (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, ValueError, OverflowError)
_DAMAGED_MARKERS_DB = "its Intro & Credits database is damaged."
NEWER_VERSION_MESSAGE = (
    "This backup was saved by a newer version of the app, and this version can't read all of it. Nothing "
    "was changed. Update the app, then restore it."
)


class BackupRejected(ValueError):
    """An uploaded backup can't be restored. The message is shown to the user."""


def _reject(reason: str) -> BackupRejected:
    return BackupRejected(f"Couldn't restore the backup: {reason} Nothing was changed.")


def _size_text(limit: int) -> str:
    return f"{limit // 1024**3} GiB" if limit >= 1024**3 else f"{limit // 1024**2} MiB"


def write_full_backup(config_dir: str, auth_file: str, dest: BinaryIO) -> list[str]:
    """Write a zip of the config files that exist, and a consistent copy of markers.db, to ``dest``.

    Args:
        config_dir: The config folder.
        auth_file: The access token file, which may live outside ``config_dir``.
        dest: A binary file to write the zip to.

    Returns:
        The names of the files put in the zip.
    """
    added: list[str] = []
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in FULL_BACKUP_JSON_FILES:
            path = auth_file if name == "auth.json" else os.path.join(config_dir, name)
            if os.path.isfile(path):
                zf.write(path, name)
                added.append(name)
        live_db = os.path.join(config_dir, MARKERS_DB)
        if os.path.isfile(live_db):
            with tempfile.TemporaryDirectory(prefix=".backup-", dir=config_dir) as scratch:
                copy = os.path.join(scratch, MARKERS_DB)
                backup_database(live_db, copy)
                zf.write(copy, MARKERS_DB)
            added.append(MARKERS_DB)
    return added


def check_markers_db(path: str) -> None:
    """Refuse a markers.db that is damaged or written by a newer version.

    Args:
        path: The database file to check. It is opened read-only.

    Raises:
        BackupRejected: The file isn't a healthy database from this build or an older one.
    """
    conn = None
    try:
        conn = sqlite3.connect(f"file:{quote(path)}?mode=ro", uri=True)
        conn.execute("PRAGMA trusted_schema=OFF")
        healthy = conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        version = int(row[0]) if row else None
    except (sqlite3.Error, TypeError, ValueError) as exc:
        raise _reject(_DAMAGED_MARKERS_DB) from exc
    finally:
        if conn is not None:
            conn.close()
    if not healthy or version is None:
        raise _reject(_DAMAGED_MARKERS_DB)
    if version > SCHEMA_VERSION:
        raise BackupRejected(NEWER_VERSION_MESSAGE)


def _unreadable(name: str) -> BackupRejected:
    return _reject(f"{name} can't be read.")


def _stage_entry(zf: zipfile.ZipFile, info: zipfile.ZipInfo, target: str) -> None:
    """Copy one zip entry to ``target``, refusing it when it is too large or can't be read."""
    limit = MAX_MARKERS_DB_BYTES if info.filename == MARKERS_DB else MAX_JSON_BYTES
    if info.file_size > limit:
        raise _reject(f"{info.filename} is larger than {_size_text(limit)}.")
    # LZMA and BZIP2 can inflate a small entry to hundreds of MiB before zipfile's size check stops it.
    if info.flag_bits & 0x1 or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        raise _unreadable(info.filename)
    try:
        source = zf.open(info)
    except (*_BAD_ZIP_ERRORS, OSError) as exc:
        # OSError too: the zip says where the entry starts, and seeking to a place no file has raises one.
        raise _unreadable(info.filename) from exc
    # zipfile stops reading at the declared size (a mismatch fails its CRC check), so the declared size caps what is
    # written. Created private: the staged files hold tokens.
    with source, os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
        try:
            shutil.copyfileobj(source, out, _CHUNK)
        except _BAD_ZIP_ERRORS as exc:
            raise _unreadable(info.filename) from exc


def _check_json(name: str, path: str) -> None:
    try:
        with open(path, encoding="utf-8") as handle:
            json.load(handle)
    except (ValueError, RecursionError) as exc:
        raise _unreadable(name) from exc


def extract_full_backup(upload: BinaryIO, staging_dir: str) -> dict[str, str]:
    """Check an uploaded backup and unpack it into ``staging_dir``.

    Args:
        upload: The uploaded zip.
        staging_dir: An existing, empty folder. Nothing is written outside it. A refused backup can leave files in it,
            so the caller removes the folder.

    Returns:
        Each file in the backup mapped to its staged path.

    Raises:
        BackupRejected: The zip isn't a backup this app can restore.
        OSError: The files couldn't be written to ``staging_dir``, such as on a full disk.
    """
    try:
        zf = zipfile.ZipFile(upload)
    except _BAD_ZIP_ERRORS as exc:
        raise _reject("the file isn't a zip file this app can read.") from exc
    with zf:
        return _stage_all(zf, staging_dir)


def _stage_all(zf: zipfile.ZipFile, staging_dir: str) -> dict[str, str]:
    infos = zf.infolist()
    seen: set[str] = set()
    for info in infos:
        name = info.filename
        if name not in _ALLOWED_NAMES:
            raise _reject(f"it contains {name[:100]}, which a backup never holds.")
        if name in seen:
            raise _reject(f"it lists {name} twice.")
        seen.add(name)
    if "settings.json" not in seen:
        raise _reject("it has no settings.json, so it isn't a backup from this app.")
    staged: dict[str, str] = {}
    for info in infos:
        # The path is built from the allow-list's own string, never the one read from the upload.
        name = next(allowed for allowed in _ALLOWED_NAMES if allowed == info.filename)
        target = os.path.join(staging_dir, name)
        _stage_entry(zf, info, target)
        if name == MARKERS_DB:
            check_markers_db(target)
        else:
            _check_json(name, target)
        staged[name] = target
    return staged
