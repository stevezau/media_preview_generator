"""Prove a Plex database node against a real, running Plex Media Server (``macos-node.yml``).

With Plex running and unclaimed on this machine, this makes a TV library on
``--media-dir`` (one episode: ``<show>/Season 01/<show> - S01E01.mkv``; Plex serves intro markers on episodes only),
waits for Plex to scan it, then drives the node the way the app does
(``RemotePlexDb``): the file and database checks must pass with Plex holding its database open, the node must read
Plex's own server id, and an intro marker the node writes, then removes, must show in Plex's database as read by Plex's
own SQLite (``--plex-sqlite``), which must find the database intact each time, with Plex still answering. A claimed
Plex with Plex Pass also serves the marker from its API, which is checked then; an unclaimed one serves no markers.
Plex for macOS answers local requests only with the token it leaves in its folder (``--plex-token-file``,
``.LocalAdminToken``); Plex for Linux answers them without one. Needs the app's package installed, and Plex's marker tag (``tags`` row of type 12), which Plex makes the first time its
own intro or credits detection runs.

Usage:
    python nodes/standalone/real_plex_proof.py --node http://127.0.0.1:9497 --media-dir <TV folder> \
        --plex-sqlite "<Plex SQLite>" --plex-db <com.plexapp.plugins.library.db>   (the node's key in NODE_KEY)
"""

from __future__ import annotations

import argparse
import os
import subprocess  # nosec B404 - runs Plex's own SQLite tool on a path the caller names
import sys
import time
import xml.etree.ElementTree as ET  # nosec B405 - Plex's own answers on 127.0.0.1
from urllib.parse import quote, urlencode

import requests

from media_preview_generator.markers.models import Marker, MarkerType
from media_preview_generator.markers.publishers.base import Capability
from media_preview_generator.markers.publishers.plex_db import WriteRequest
from media_preview_generator.markers.publishers.plex_remote import RemotePlexDb

INTRO = Marker(MarkerType.INTRO, 5_000, 35_000, ("proof",))
# Every request to Plex; main() adds the token when there is one.
PLEX_SESSION = requests.Session()
PLEX_SESSION.headers["Accept"] = "application/xml"


def _check(condition: bool, what: str) -> None:
    print(("ok   " if condition else "FAIL ") + what, flush=True)
    if not condition:
        raise SystemExit(1)


def _plex(plex: str, path: str, *, method: str = "GET") -> ET.Element:
    response = PLEX_SESSION.request(method, f"{plex}{path}", timeout=30)
    response.raise_for_status()
    return ET.fromstring(response.content or b"<MediaContainer/>")  # nosec B314 - Plex's own answer


def _wait_for(what: str, probe, timeout_s: float = 180.0):  # noqa: ANN001, ANN202 - a small polling helper
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            found = probe()
        except (requests.RequestException, ET.ParseError):
            found = None
        if found:
            return found
        time.sleep(2)
    _check(False, f"{what} within {timeout_s:.0f} s")
    return None


def _episode(plex: str, media_dir: str) -> tuple[int, int]:
    """Make the TV library and return the scanned episode's rating key and duration."""
    query = urlencode(
        {
            "name": "Proof",
            "type": "show",
            "agent": "tv.plex.agents.none",
            "scanner": "Plex TV Series",
            "language": "xn",
            "location": media_dir,
        },
        quote_via=quote,
    )
    section = _plex(plex, f"/library/sections?{query}", method="POST").find("Directory")
    key = section.get("key") if section is not None else None
    if key is None:
        key = next(
            d.get("key") for d in _plex(plex, "/library/sections").iter("Directory") if d.get("title") == "Proof"
        )
    _plex(plex, f"/library/sections/{key}/refresh")

    def scanned() -> tuple[int, int] | None:
        for video in _plex(plex, f"/library/sections/{key}/all?type=4").iter("Video"):
            duration = int(video.get("duration") or 0)
            if duration > INTRO.end_ms:
                return int(video.get("ratingKey") or 0), duration
        return None

    return _wait_for("Plex scans the episode", scanned)


def _plex_intro(plex: str, rating_key: int) -> tuple[int, int] | None:
    for marker in _plex(plex, f"/library/metadata/{rating_key}?includeMarkers=1").iter("Marker"):
        if marker.get("type") == "intro":
            return int(marker.get("startTimeOffset") or -1), int(marker.get("endTimeOffset") or -1)
    return None


def _plex_sqlite(tool: str, db: str, sql: str) -> str:
    """Run ``sql`` with Plex's own SQLite build (it has Plex's tokenizers; Python's sqlite3 can't open every table)."""
    done = subprocess.run([tool, db, sql], capture_output=True, text=True, timeout=60, check=False)  # nosec B603
    if done.returncode:
        _check(False, f"Plex SQLite ran ({done.returncode}: {done.stderr.strip()})")
    return done.stdout.strip()


def _in_plex_db(tool: str, db: str, rating_key: int) -> tuple[str, str]:
    """What Plex's database holds for the episode's markers, and its integrity check."""
    rows = _plex_sqlite(
        tool,
        db,
        "SELECT text, time_offset, end_time_offset FROM taggings WHERE metadata_item_id = "
        f"{int(rating_key)} AND tag_id IN (SELECT id FROM tags WHERE tag_type = 12 AND tag = '');",
    )
    return rows, _plex_sqlite(tool, db, "PRAGMA integrity_check;")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--node", required=True)
    parser.add_argument("--plex", default="http://127.0.0.1:32400")
    parser.add_argument("--media-dir", required=True)
    parser.add_argument("--plex-sqlite", required=True, help="Plex's own SQLite tool")
    parser.add_argument("--plex-db", required=True, help="Plex's library database")
    parser.add_argument("--plex-token-file", help="a file holding a token for Plex's API (Plex for macOS needs one)")
    args = parser.parse_args(argv)
    if args.plex_token_file:
        with open(args.plex_token_file, encoding="utf-8") as fh:
            PLEX_SESSION.headers["X-Plex-Token"] = fh.read().strip()

    def identity() -> tuple[str, bool] | None:
        answer = _plex(args.plex, "/identity")
        machine = answer.get("machineIdentifier")
        return (machine, answer.get("claimed") == "1") if machine else None

    machine, claimed = _wait_for("Plex answers", identity)
    rating_key, duration = _episode(args.plex, os.path.abspath(args.media_dir))
    print(f"Plex {machine}: episode {rating_key}, {duration} ms", flush=True)

    db = RemotePlexDb(args.node, os.environ["NODE_KEY"], name="proof")
    deadline = lambda: time.monotonic() + 30  # noqa: E731

    report = db.file_checks(deadline=deadline())
    _check(report.details.get("lock_holder") is True, "the node sees Plex holding its database open")
    _check(report.state is Capability.READY, f"the file checks pass ({report.state}: {report.message})")
    _check(db.node_machine_identifier() == machine, "the node reads Plex's own server id from its preferences")
    report = db.db_checks(deadline=deadline())
    _check(report.state is Capability.READY, f"the database checks pass ({report.state}: {report.message})")

    item = db.read_item(rating_key, deadline=deadline())
    _check(bool(item.parts), f"the node reads the episode's {len(item.parts)} part(s)")
    part_ids = tuple(part.id for part in item.parts)
    write = WriteRequest(rating_key, item.parts, [INTRO], [], duration, [], part_ids, frozenset(), False)
    result = db.write_item(write, deadline=deadline())
    _check(result.changed and result.ours == [INTRO], "the node writes an intro marker")
    rows, integrity = _in_plex_db(args.plex_sqlite, args.plex_db, rating_key)
    _check(rows == f"intro|{INTRO.start_ms}|{INTRO.end_ms}", f"Plex's SQLite reads it from Plex's database ({rows!r})")
    _check(integrity == "ok", f"Plex's SQLite finds the database intact ({integrity!r})")
    if claimed:
        shown = _wait_for("Plex serves the marker", lambda: _plex_intro(args.plex, rating_key), timeout_s=30)
        _check(shown == (INTRO.start_ms, INTRO.end_ms), f"Plex's own API serves it at {shown}")
    else:
        print("note Plex is unclaimed, so its API serves no markers; its database was checked instead", flush=True)

    item = db.read_item(rating_key, deadline=deadline())
    remove = WriteRequest(rating_key, item.parts, [], [INTRO], duration, [], part_ids, frozenset(), False)
    _check(db.write_item(remove, deadline=deadline()).changed, "the node removes it again")
    rows, integrity = _in_plex_db(args.plex_sqlite, args.plex_db, rating_key)
    _check(rows == "" and integrity == "ok", "Plex's database no longer holds it and is still intact")
    _check(
        _plex(args.plex, f"/library/metadata/{rating_key}").find("Video") is not None, "Plex still serves the episode"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
