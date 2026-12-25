"""Versions of one episode as parts of a Plex item, published through the real pipeline."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from unittest.mock import create_autospec

from media_preview_generator.markers import pipeline
from media_preview_generator.markers.probe import Chapter, MediaProbe
from media_preview_generator.markers.publishers import plex_db
from media_preview_generator.markers.store import MarkerStore
from media_preview_generator.processing.types import ProcessableItem
from media_preview_generator.servers.base import ServerType
from media_preview_generator.servers.plex import PlexServer
from tests.markers.fakes import FakeRegistry, server_config
from tests.markers.pipeline_helpers import DUR, _ctx
from tests.markers.plex_db_fixture import PLEX_VERSION, _make_db, _rows
from tests.markers.plex_db_fixture import _served as _plex_served

NO_ONLINE = {"sources": [{"id": s, "enabled": s == "chapters"} for s in ("theintrodb", "introdb", "skipdb")]}


def chapters(intro: tuple[int, int] | None = None, credits: int | None = None) -> tuple[Chapter, ...]:
    """Chapters with an optional "Intro" (start, end) and a "Credits" chapter from ``credits`` to the end."""
    out, t = [], 0
    if intro:
        out += [Chapter(0, intro[0], "Chapter 1"), Chapter(intro[0], intro[1], "Intro")]
        t = intro[1]
    if credits is None:
        return (*out, Chapter(t, None, "Chapter 2"))
    return (*out, Chapter(t, credits, "Chapter 2"), Chapter(credits, None, "Credits"))


class PlexItem:
    """Versions of one episode as parts of Plex item 7 in a temp database, published through the real pipeline.

    Each version's chapters and duration are set per path; ``commits`` counts writes that changed Plex's database.
    """

    def __init__(self, tmp_path, monkeypatch, *, versions=("1080p", "2160p"), in_item=None):
        folder = tmp_path / "media" / "Show (2020) {tvdb-1}" / "Season 01"
        folder.mkdir(parents=True)
        self.paths = {}
        for version in versions:
            path = folder / f"Show (2020) - S01E01 - {version}.mkv"
            path.write_bytes(b"x" * 100)
            self.paths[version] = str(path)
        plex_folder = tmp_path / "Plex Media Server"
        in_item = versions if in_item is None else in_item
        self.db = _make_db(plex_folder, parts=tuple((self.paths[v], None) for v in in_item))
        self.cfg = server_config("plex-1", ServerType.PLEX, root=str(tmp_path / "media"))
        self.cfg.output = {"plex_config_folder": str(plex_folder)}
        server = create_autospec(PlexServer, instance=True)
        self.item_ids = dict.fromkeys(self.paths.values(), "7")
        server.find_item_id.side_effect = lambda path, *, library_ids: self.item_ids.get(path)
        server.get_external_ids.return_value = None
        server.get_server_status.return_value = {"plex_pass": True, "version": PLEX_VERSION}
        server.get_marker_detection_prefs.return_value = {"intro": "never", "credits": "never"}
        server.get_markers.return_value = []
        self.server = server
        self.registry = FakeRegistry({"plex-1": self.cfg}, servers_by_id={"plex-1": server})
        self.store = MarkerStore(str(tmp_path / "markers.db"))
        self.chapters: dict[str, tuple[Chapter, ...]] = {}
        self.durations: dict[str, int] = {}
        self.commits = 0
        real_write_item = plex_db.LocalPlexDb._write_item
        commit_guard = threading.Lock()

        def counting_write_item(publisher, *args, **kwargs):
            changed, *planned = real_write_item(publisher, *args, **kwargs)
            with commit_guard:
                self.commits += int(changed)
            return changed, *planned

        # Patched once for the whole test: runs on several threads must not patch and unpatch over each other.
        monkeypatch.setattr(plex_db, "shm_lock_held_elsewhere", lambda _db, **_kw: True)
        monkeypatch.setattr(plex_db, "filesystem_type", lambda *_a, **_kw: "ext4")
        monkeypatch.setattr(plex_db.LocalPlexDb, "_write_item", counting_write_item)
        monkeypatch.setattr(
            pipeline,
            "probe_media",
            lambda path, *, ffprobe: MediaProbe(self.durations.get(path, DUR), self.chapters.get(path, ())),
        )

    def run(
        self,
        version: str,
        *,
        force: bool = False,
        detectors=(),
        busy_writes_retried: bool = False,
        redo_older: bool = False,
    ):
        item = ProcessableItem(canonical_path=self.paths[version], server_id="plex-1")
        ctx = _ctx(
            self.store, self.registry, settings_raw=NO_ONLINE, force=force, detectors=detectors, redo_older=redo_older
        )
        ctx.busy_writes_retried = busy_writes_retried
        # A registered detector needs a worker; none of these touch the file, so the worker stage runs them here.
        return (pipeline.process_item if detectors else pipeline.check_item)(item, ctx=ctx)

    def touch(self, version: str, ns: int) -> None:
        """A replaced file: same path, new identity."""
        os.utime(self.paths[version], ns=(ns, ns))

    def _sql(self, *statements: tuple) -> None:
        conn = sqlite3.connect(self.db)
        try:
            for statement in statements:
                conn.execute(*statement)
            conn.commit()
        finally:
            conn.close()

    def add_part(self, version: str, item: int = 7) -> None:
        (n,) = _rows(self.db, "SELECT COALESCE(MAX(id), 0) + 1 FROM media_items")[0]
        self._sql(
            ("INSERT INTO media_items (id, metadata_item_id) VALUES (?, ?)", (n, item)),
            ("INSERT INTO media_parts (id, media_item_id, file) VALUES (?, ?, ?)", (n, n, self.paths[version])),
        )

    def delete_part(self, version: str) -> None:
        """What Plex does when a version's file is deleted and the library is scanned."""
        os.remove(self.paths[version])
        self._sql(
            ("UPDATE media_parts SET deleted_at=1 WHERE file=?", (self.paths[version],)),
            (
                "UPDATE media_items SET deleted_at=1 WHERE id IN (SELECT media_item_id FROM media_parts WHERE file=?)",
                (self.paths[version],),
            ),
        )

    def move_part(self, version: str, item: int) -> None:
        """A merge or split: the version's media item now belongs to ``item`` (created if needed)."""
        self._sql(
            ("INSERT OR IGNORE INTO metadata_items (id, metadata_type, title) VALUES (?, 4, 'Ep')", (item,)),
            (
                "UPDATE media_items SET metadata_item_id=? WHERE id IN "
                "(SELECT media_item_id FROM media_parts WHERE file=?)",
                (item, self.paths[version]),
            ),
        )
        self.item_ids[self.paths[version]] = str(item)

    def served(self, item: int = 7) -> list[tuple[str, int, int]]:
        return [(mtype.value, start, end) for mtype, start, end in _plex_served(self.db, item)]

    def kept(self, item: int = 7) -> set[str] | None:
        row = self.store.get_item_publish_state("plex-1", str(item))
        return None if row is None else {t.value for t in row.kept_types}

    def recorded(self, item: int = 7) -> list[tuple[str, int, int]] | None:
        row = self.store.get_item_publish_state("plex-1", str(item))
        return None if row is None else [(m.type.value, m.start_ms, m.end_ms) for m in row.markers]

    def part_types(self) -> dict[str, list[str]]:
        """The ``pv:`` marker keys on each version's part."""
        rows = _rows(self.db, "SELECT file, extra_data FROM media_parts ORDER BY id")
        return {
            os.path.basename(file): sorted(k for k in json.loads(extra or "{}") if k in ("pv:intros", "pv:credits"))
            for file, extra in rows
        }


INTRO_X = (126_771, 157_068)

CREDITS_AT = 1_295_324
