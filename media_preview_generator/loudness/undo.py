"""Put back the audio tracks the Plex loudness job wrote, from its write log.

Each line of ``loudness-writes.jsonl`` holds a track's (``stream_id``) or an item's mark (``metadata_item_id``)
``extra_data`` before and after the write. A row that still holds exactly what the job wrote gets its old value back;
one Plex changed since (a new poster's blurhash, say) loses only the fields the job added, while they still hold the
job's values. A row whose added fields Plex changed is left alone.

Stop Plex first: it refuses while another process has the database open. Inside the app's container:

    python3 -m media_preview_generator.loudness.undo --db ".../com.plexapp.plugins.library.db" \
        --log /config/loudness-writes.jsonl
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import urllib.parse
from typing import BinaryIO, NamedTuple

from ..markers.publishers.base import PublishError
from ..markers.publishers.plex_db import decode_extra_data, encode_extra_data, shm_lock_held_elsewhere
from .plex_db import check_schema, database_identity, undo_target


def restored(before: str | None, after: str, current: str | None) -> str | None | bool:
    """What a row's ``extra_data`` goes back to, or False when it's left alone.

    Args:
        before: The row before the job's write.
        after: What the job wrote.
        current: The row now.
    """
    if current == after:
        return before
    try:
        old = decode_extra_data(before)[0]
        # ``url`` restates the other fields (the encoder rebuilds it), so it's no field of its own here.
        added = {k: v for k, v in decode_extra_data(after)[0].items() if k != "url" and old.get(k) != v}
        now, url_form = decode_extra_data(current)
    except PublishError:
        return False
    if not added or any(now.get(k) != v for k, v in added.items()):
        return False
    updated = {k: v for k, v in now.items() if k not in added}
    updated.update({k: old[k] for k in added if k in old})
    return encode_extra_data(updated, url_form=url_form)


class _Scan(NamedTuple):
    """What the first pass over the undo record keeps: line positions and counts, never the lines themselves."""

    offsets: list[int]  # this database's confirmed intents, oldest first
    other_database: int
    unconfirmed: int
    unreadable: int


def _valid_record(record: object) -> bool:
    if not (
        isinstance(record, dict)
        and record.get("format") == 2
        and isinstance(record.get("database"), dict)
        and isinstance(record.get("transaction_id"), str)
        and record.get("kind") in ("intent", "commit")
    ):
        return False
    return record["kind"] == "commit" or (
        isinstance(record.get("target"), list)
        and all(key in record for key in ("before", "after"))
        and ("stream_id" in record) != ("metadata_item_id" in record)
    )


def _scan(log: BinaryIO, identity: dict) -> _Scan | str:
    """Check every line of the record and find the writes to undo.

    Args:
        log: The undo record, read from its start.
        identity: ``database_identity`` of the database being restored.

    Returns:
        The scan, or why nothing may be restored from this record.
    """
    intents: list[tuple[int, str]] = []
    committed: set[str] = set()
    records = matching = other_database = unreadable = 0
    offset = 0
    for line in log:
        start, offset = offset, offset + len(line)
        try:
            record = json.loads(line)
        except ValueError:
            # A line cut short (the app stopped mid-write) or blank: the rest still undoes.
            unreadable += line.strip() != b""
            continue
        if not _valid_record(record):
            return "Unscoped or malformed undo records: refusing to guess which Plex database they belong to."
        records += 1
        if record["database"] != identity:
            other_database += record["kind"] == "intent"
            continue
        matching += 1
        if record["kind"] == "commit":
            committed.add(record["transaction_id"])
        else:
            intents.append((start, record["transaction_id"]))
    if records and not matching:
        return "No undo records belong to this exact Plex database file; nothing changed."
    offsets = [start for start, transaction in intents if transaction in committed]
    return _Scan(offsets, other_database, len(intents) - len(offsets), unreadable)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", required=True, help="Plex's com.plexapp.plugins.library.db")
    parser.add_argument("--log", required=True, help="loudness-writes.jsonl")
    parser.add_argument("--dry-run", action="store_true", help="count what would be restored, change nothing")
    args = parser.parse_args(argv)

    if shm_lock_held_elsewhere(args.db):
        print("Plex has the database open; stop Plex first.", file=sys.stderr)
        return 2
    try:
        log = open(args.log, "rb")
    except OSError as exc:
        print(f"Can't read the undo record {args.log} ({exc.strerror or exc}); nothing changed.", file=sys.stderr)
        return 2
    with log:
        return _restore(args.db, log, dry_run=args.dry_run)


def _restore(db_path: str, log: BinaryIO, *, dry_run: bool) -> int:
    # mode=rw: a mistyped path fails instead of creating an empty database next to Plex's.
    uri = f"file:{urllib.parse.quote(db_path)}?mode=rw"
    try:
        conn = sqlite3.connect(uri, uri=True, isolation_level=None)
    except sqlite3.Error as exc:
        print(f"Can't open the Plex database {db_path} ({exc}); nothing changed.", file=sys.stderr)
        return 2
    restored_count = changed = 0
    try:
        identity = database_identity(db_path)
        try:
            scan = _scan(log, identity)
        except OSError as exc:
            print(f"Can't read the undo record {log.name} ({exc.strerror or exc}); nothing changed.", file=sys.stderr)
            return 2
        if isinstance(scan, str):
            print(scan, file=sys.stderr)
            return 2
        conn.execute("BEGIN IMMEDIATE")
        check_schema(conn)
        # Newest first, so a row written twice ends at its oldest value.
        for offset in reversed(scan.offsets):
            log.seek(offset)
            record = json.loads(log.readline())
            # Only extra_data is set, so Plex's title-search triggers on metadata_items don't fire.
            table, row_id = (
                ("metadata_items", record["metadata_item_id"])
                if "metadata_item_id" in record
                else ("media_streams", record["stream_id"])
            )
            if undo_target(conn, record) != record["target"]:
                changed += 1
                continue
            row = conn.execute(f"SELECT extra_data FROM {table} WHERE id = ?", (row_id,)).fetchone()  # noqa: S608
            back = restored(record["before"], record["after"], row[0]) if row is not None else False
            if back is False:
                changed += 1
                continue
            conn.execute(f"UPDATE {table} SET extra_data = ? WHERE id = ?", (back, row_id))  # noqa: S608 - fixed names
            restored_count += 1
        conn.execute("ROLLBACK" if dry_run else "COMMIT")
    except (sqlite3.Error, OSError, PublishError) as exc:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        # A PublishError (Plex's schema changed since) already says what it refused; the others need the file named.
        if isinstance(exc, PublishError):
            print(exc, file=sys.stderr)
        else:
            print(f"Can't use the Plex database {db_path} ({exc}); nothing changed.", file=sys.stderr)
        return 2
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    verb = "Would restore" if dry_run else "Restored"
    left = f"; left {changed} that changed since or were already restored" if changed else ""
    print(f"{verb} {restored_count} track(s) and item mark(s){left}.")
    if scan.other_database:
        print(f"Left {scan.other_database} write(s) to other Plex databases unchanged.")
    if scan.unconfirmed:
        print(
            f"Left {scan.unconfirmed} unconfirmed write intent(s) unchanged; preserve the journal for recovery.",
            file=sys.stderr,
        )
    if scan.unreadable:
        print(f"Skipped {scan.unreadable} unreadable line(s) in {log.name}.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
