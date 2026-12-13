"""What the pipeline relies on from every real publisher built by ``publisher_for`` (plex-item-publish-design.md).

``write`` returns what is ours on the server item afterwards; ``previous`` is what this app last left on that item (None
when unknown); ``atomic_writes`` says whether a failed write can have left anything behind. ``MagicMock`` publishers in
``test_pipeline.py`` never exercise that, so this runs the real Plex (temp database with Plex 1.43's schema), Jellyfin
and Emby (autospec'd servers) publishers.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import threading
import time
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, create_autospec, patch

import pytest

from media_preview_generator.markers import job_runner, pipeline, reconcile
from media_preview_generator.markers.decide import NO_EVIDENCE_REASON, DecisionStatus, TypeDecision
from media_preview_generator.markers.models import Candidate, FileIdentity, Marker, MarkerType, Source
from media_preview_generator.markers.outcomes import PLEX_DB_BUSY, FileOutcome, kept_own_reason
from media_preview_generator.markers.probe import Chapter, MediaProbe
from media_preview_generator.markers.publishers import plex_db
from media_preview_generator.markers.publishers.base import Capability, CapabilityReport, PublishError, Shown
from media_preview_generator.markers.publishers.factory import publisher_for
from media_preview_generator.markers.publishers.jellyfin import TICKS_PER_MS
from media_preview_generator.markers.store import MarkerStore
from media_preview_generator.processing.types import ProcessableItem
from media_preview_generator.servers.base import Library, ServerConfig, ServerType
from media_preview_generator.servers.jellyfin import JellyfinServer
from media_preview_generator.servers.plex import PlexServer
from tests.markers.fakes import FakeRegistry
from tests.markers.pipeline_helpers import CHAPTERS_BOTH, DUR, _ctx
from tests.markers.test_plex_db_publisher import PLEX_VERSION, _make_db, _rows, _writes
from tests.markers.test_plex_db_publisher import _served as _plex_served

T = MarkerType
INTRO = Marker(T.INTRO, 126_771, 157_068, ("chapters",))
CREDITS = Marker(T.CREDITS, 1_295_324, DUR, ("chapters",))


def _config(sid: str, stype: ServerType, root: str, **kwargs) -> ServerConfig:
    markers = {"enabled": True, "library_ids": None}
    if stype is ServerType.PLEX:
        markers["plex"] = {"db_write_confirmed_at": "2026-09-13T00:00:00+00:00", "on_plex_redetect": "restore"}
    return ServerConfig(
        id=sid,
        type=stype,
        name=sid.upper(),
        enabled=True,
        url=f"http://{sid}",
        auth={},
        libraries=[Library("1", "TV Shows", (root,))],
        markers=markers,
        **kwargs,
    )


def _media(tmp_path) -> str:
    folder = tmp_path / "media" / "Show (2020) {tvdb-1}" / "Season 01"
    folder.mkdir(parents=True)
    path = folder / "Show (2020) - S01E01.mkv"
    path.write_bytes(b"x" * 100)
    return str(path)


def _resp(status: int):
    return MagicMock(status_code=status, **{"json.return_value": {}})


@pytest.fixture
def plex(tmp_path, monkeypatch):
    # Plex holding its database and a local filesystem are proven by the lock tests; here they are given.
    monkeypatch.setattr(plex_db, "shm_lock_held_elsewhere", lambda _db, **_kw: True)
    monkeypatch.setattr(plex_db, "filesystem_type", lambda *_a, **_kw: "ext4")
    path = _media(tmp_path)
    folder = tmp_path / "Plex Media Server"
    db = _make_db(folder, parts=((path, None),))
    cfg = _config("plex-1", ServerType.PLEX, str(tmp_path / "media"), output={"plex_config_folder": str(folder)})
    server = create_autospec(PlexServer, instance=True)

    def shown():
        return [
            (text, start, end)
            for text, start, end in _rows(
                db, "SELECT text, time_offset, end_time_offset FROM taggings WHERE metadata_item_id=7 ORDER BY 2"
            )
        ]

    return SimpleNamespace(
        name="plex",
        server=server,
        cfg=cfg,
        item_id="7",
        path=path,
        shown=shown,
        # Plex stores credits 2 s before they are served.
        both=[("intro", INTRO.start_ms, INTRO.end_ms), ("credits", CREDITS.start_ms - 2_000, DUR)],
        # Nothing on the item is provably ours after a failed write, so nothing is removed.
        after_unknown_clear="kept",
        # One transaction: a write that raises leaves nothing behind.
        failure_leaves_markers=False,
        atomic_writes=True,
    )


@pytest.fixture
def jellyfin(tmp_path):
    path = _media(tmp_path)
    cfg = _config("jellyfin-1", ServerType.JELLYFIN, str(tmp_path / "media"))
    server = create_autospec(JellyfinServer, instance=True)
    stored: list[dict] = []
    stored_size: list[int | None] = [None]

    def put(item_id, segments, *, file_size=None):
        stored[:] = segments
        stored_size[0] = file_size
        return _resp(200)

    def delete(item_id):
        stored.clear()
        stored_size[0] = None
        return _resp(204)

    def state(item_id):
        # The plugin marks what it stores stale once the file on disk has another size, and serves nothing then.
        size = stored_size[0]
        return {"segments": list(stored), "fileSize": size, "stale": size is not None and size != os.path.getsize(path)}

    server.put_bridge_markers.side_effect = put
    server.delete_bridge_markers.side_effect = delete
    server.get_media_segments.side_effect = lambda item_id, **_kw: [
        {"Id": f"s{i}", "ItemId": item_id, "Type": s["type"], "StartTicks": s["startTicks"], "EndTicks": s["endTicks"]}
        for i, s in enumerate(stored)
    ]
    server.get_bridge_marker_state.side_effect = state
    server.get_bridge_markers.side_effect = lambda item_id: list(stored)

    def shown():
        return [(s["type"], s["startTicks"] // TICKS_PER_MS, s["endTicks"] // TICKS_PER_MS) for s in stored]

    return SimpleNamespace(
        name="jellyfin",
        server=server,
        cfg=cfg,
        item_id="abc",
        path=path,
        shown=shown,
        both=[("Intro", INTRO.start_ms, INTRO.end_ms), ("Outro", CREDITS.start_ms, DUR)],
        # The plugin may still hold what a failed write stored, so an unknown previous clears it.
        after_unknown_clear="cleared",
        # Stored before the confirmation failed, and the best-effort DELETE failed too.
        failure_leaves_markers=True,
        atomic_writes=False,
    )


@pytest.fixture
def emby(tmp_path):
    from tests.markers.test_emby_publisher import FakeEmby

    path = _media(tmp_path)
    fake = FakeEmby(path, item_id="4242")
    cfg = _config("emby-1", ServerType.EMBY, str(tmp_path / "media"))

    def shown():
        return fake.markers_shown()

    return SimpleNamespace(
        name="emby",
        fake=fake,
        server=fake.server,
        cfg=cfg,
        item_id="4242",
        path=path,
        shown=shown,
        both=[("IntroStart", INTRO.start_ms), ("IntroEnd", INTRO.end_ms), ("CreditsStart", CREDITS.start_ms)],
        # The plugin may still hold what a failed write stored, so an unknown previous clears it.
        after_unknown_clear="cleared",
        # Stored before the confirmation failed, and the best-effort DELETE failed too.
        failure_leaves_markers=True,
        atomic_writes=False,
    )


VENDORS = ["plex", "jellyfin", "emby"]


def _publisher(target):
    return publisher_for(target.server, target.cfg, sibling_markers=lambda _path: None)


def _served(markers):
    return [(m.type, m.start_ms, m.end_ms) for m in markers]


@pytest.mark.parametrize("vendor", VENDORS)
def test_atomic_writes_is_declared(request, vendor):
    target = request.getfixturevalue(vendor)
    assert _publisher(target).atomic_writes is target.atomic_writes


@pytest.mark.parametrize("vendor", VENDORS)
def test_markers_with_unknown_previous_are_written(request, vendor):
    target = request.getfixturevalue(vendor)
    ours = _publisher(target).write(
        target.item_id, [INTRO, CREDITS], previous=None, duration_ms=DUR, canonical_path=target.path
    )
    assert _served(ours) == _served([INTRO, CREDITS])
    assert target.shown() == target.both


@pytest.mark.parametrize("vendor", VENDORS)
def test_nothing_to_show_with_unknown_previous_is_accepted(request, vendor):
    target = request.getfixturevalue(vendor)
    publisher = _publisher(target)
    assert publisher.write(target.item_id, [], previous=None, duration_ms=DUR, canonical_path=target.path) == []
    assert target.shown() == []
    publisher.write(target.item_id, [INTRO, CREDITS], previous=[], duration_ms=DUR, canonical_path=target.path)
    assert publisher.write(target.item_id, [], previous=None, duration_ms=DUR, canonical_path=target.path) == []
    assert target.shown() == (target.both if target.after_unknown_clear == "kept" else [])


@pytest.mark.parametrize("vendor", VENDORS)
def test_known_previous_removes_what_we_published(request, vendor):
    target = request.getfixturevalue(vendor)
    publisher = _publisher(target)
    publisher.write(target.item_id, [INTRO, CREDITS], previous=[], duration_ms=DUR, canonical_path=target.path)
    ours = publisher.write(target.item_id, [], previous=[INTRO, CREDITS], duration_ms=DUR, canonical_path=target.path)
    assert ours == [] and target.shown() == []


@pytest.mark.parametrize("vendor", VENDORS)
def test_pipeline_after_a_failed_write_uses_the_real_publisher(request, tmp_path, vendor):
    # The first write fails (Jellyfin: after the plugin stored it); the next run has nothing to show. Jellyfin gets
    # previous=None and clears the plugin store; Plex's atomic failure left nothing, so there's nothing to write.
    target = request.getfixturevalue(vendor)
    target.server.resolve_remote_path_to_item_id.return_value = target.item_id
    reg = FakeRegistry({target.cfg.id: target.cfg}, servers_by_id={target.cfg.id: target.server})
    store = MarkerStore(str(tmp_path / "markers.db"))
    no_online = {"sources": [{"id": s, "enabled": s == "chapters"} for s in ("theintrodb", "introdb", "skipdb")]}
    item = ProcessableItem(canonical_path=target.path, server_id=target.cfg.id)
    real_write = type(_publisher(target)).write
    calls = []

    def failing_once(self, *args, **kwargs):
        calls.append(kwargs["previous"])
        if len(calls) == 1:
            if target.failure_leaves_markers:
                real_write(self, *args, **kwargs)
            raise PublishError("Stored on Jellyfin but couldn't confirm it is shown")
        return real_write(self, *args, **kwargs)

    with (
        patch.object(pipeline, "probe_media", return_value=MediaProbe(DUR, CHAPTERS_BOTH)),
        patch.object(
            type(_publisher(target)),
            "capability",
            return_value=CapabilityReport(Capability.READY, "ok"),
        ),
        patch.object(type(_publisher(target)), "write", failing_once),
    ):
        first = pipeline.check_item(item, ctx=_ctx(store, reg, settings_raw=no_online))
        off = {**no_online, "detect": {"intro": False, "credits": False}}
        second = pipeline.check_item(item, ctx=_ctx(store, reg, settings_raw=off))
    store.close()
    assert first.outcome_key == FileOutcome.FAILED.value
    target.server.resolve_remote_path_to_item_id.assert_called_with(target.path, library_ids=["1"])
    if target.atomic_writes:
        # A failed Plex write changed nothing, so the item row's (empty) record stays exact: nothing to clear.
        assert calls == [[]]
        assert second.publisher_rows[0]["status"] == "markers_none"
    else:
        assert calls == [[], None]
        assert second.publisher_rows[0]["status"] == "markers_written"
    assert target.shown() == []


@pytest.mark.parametrize("vendor", VENDORS)
def test_own_previous_is_accepted(request, vendor):
    # The pipeline passes what the calling file last published on another item (a merge or split since); a publisher
    # either removes its own copy of those (Plex's part keys) or ignores it.
    target = request.getfixturevalue(vendor)
    ours = _publisher(target).write(
        target.item_id,
        [INTRO, CREDITS],
        previous=[],
        duration_ms=DUR,
        canonical_path=target.path,
        own_previous=[INTRO],
    )
    assert _served(ours) == _served([INTRO, CREDITS])
    assert target.shown() == target.both


@pytest.mark.parametrize("vendor", VENDORS)
def test_read_back_accepts_the_recorded_item_files(request, vendor):
    target = request.getfixturevalue(vendor)
    publisher = _publisher(target)
    ours = publisher.write(target.item_id, [INTRO, CREDITS], previous=[], duration_ms=DUR, canonical_path=target.path)
    files = publisher.last_item_files
    assert publisher.shows(target.item_id, ours, item_files=files) is Shown.OURS
    if vendor == "plex":  # one marker set for every version of an item
        assert files == (target.path,)
        assert publisher.shows(target.item_id, ours, item_files=("/other.mkv",)) is Shown.VERSIONS_CHANGED
        assert publisher.shows(target.item_id, ours, item_files=None) is Shown.OURS
    else:
        assert files is None  # Jellyfin and Emby item ids are per version: nothing to track
        assert publisher.shows(target.item_id, ours, item_files=("/other.mkv",)) is Shown.OURS


# --- Multi-version Plex items: the real pipeline and PlexMarkerPublisher on one item (plex-item-publish-design.md) ---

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
        self.cfg = _config(
            "plex-1", ServerType.PLEX, str(tmp_path / "media"), output={"plex_config_folder": str(plex_folder)}
        )
        server = create_autospec(PlexServer, instance=True)
        self.item_ids = dict.fromkeys(self.paths.values(), "7")
        server.resolve_remote_path_to_item_id.side_effect = lambda path, *, library_ids: self.item_ids.get(path)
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


@pytest.fixture
def plex_item(tmp_path, monkeypatch):
    items = []

    def make(**kwargs) -> PlexItem:
        item = PlexItem(tmp_path, monkeypatch, **kwargs)
        items.append(item)
        return item

    yield make
    for item in items:
        item.store.close()


INTRO_X = (126_771, 157_068)
CREDITS_AT = 1_295_324
SHOWN_INTRO = ("intro", *INTRO_X)
SHOWN_CREDITS = ("credits", CREDITS_AT, DUR)
# A replaced file of another length: nothing of the file it replaced carries over.
NEW_CUT = DUR + 2_000


def _outcomes(*outs) -> list[str]:
    return [o.outcome_key.removeprefix("markers_") for o in outs]


def test_single_version_publishes_once_then_is_up_to_date(plex_item):
    item = plex_item(versions=("1080p",))
    item.chapters[item.paths["1080p"]] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    assert _outcomes(item.run("1080p"), item.run("1080p")) == ["published", "up_to_date"]
    assert item.served() == item.recorded() == [SHOWN_INTRO, SHOWN_CREDITS] and item.commits == 1

    item.touch("1080p", 5)  # replaced by a file with the same chapters: checked again, nothing changes on Plex
    assert _outcomes(item.run("1080p"), item.run("1080p")) == ["up_to_date", "up_to_date"]
    assert item.commits == 1

    item.chapters[item.paths["1080p"]] = chapters(intro=INTRO_X)
    item.durations[item.paths["1080p"]] = NEW_CUT  # a new cut without credits: nothing carries over
    item.touch("1080p", 6)
    assert _outcomes(item.run("1080p"), item.run("1080p")) == ["published", "up_to_date"]
    assert item.served() == item.recorded() == [SHOWN_INTRO] and item.commits == 2


def test_a_same_length_replacement_without_chapters_keeps_what_the_item_shows(plex_item):
    # The new file has no evidence at all, and the same length.
    item = plex_item(versions=("1080p",))
    path = item.paths["1080p"]
    item.chapters[path] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    assert _outcomes(item.run("1080p")) == ["published"]
    item.chapters[path] = chapters()
    item.touch("1080p", 5)
    assert _outcomes(item.run("1080p"), item.run("1080p")) == ["up_to_date", "up_to_date"]
    assert item.served() == item.recorded() == [SHOWN_INTRO, SHOWN_CREDITS] and item.commits == 1
    markers = item.store.get_markers(item.store.get_file(path).id)
    assert {m.decided_by for spans in markers.values() for m in spans} == {("carried_over",)}


def test_a_version_added_later_that_disagrees_keeps_the_first_versions_credits(plex_item):
    item = plex_item(in_item=("1080p",))
    a, b = item.paths["1080p"], item.paths["2160p"]
    item.chapters[a] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    assert _outcomes(item.run("1080p")) == ["published"]
    item.add_part("2160p")
    item.chapters[b] = chapters(intro=INTRO_X, credits=CREDITS_AT - 19_000)
    out = item.run("2160p")  # the 1080p version comes first in Plex's order: its credits stay; B's part gets the keys
    assert _outcomes(out) == ["published"] and "reason_code" not in out.publisher_rows[0]
    assert item.served() == item.recorded() == [SHOWN_INTRO, SHOWN_CREDITS] and item.commits == 2
    assert _outcomes(item.run("1080p"), item.run("2160p"), item.run("1080p")) == ["up_to_date"] * 3
    assert item.served() == item.recorded() == [SHOWN_INTRO, SHOWN_CREDITS] and item.commits == 2
    both = ["pv:credits", "pv:intros"]
    assert item.part_types() == {os.path.basename(a): both, os.path.basename(b): both}


def test_the_first_version_in_plex_s_order_decides_a_type_the_versions_disagree_on(plex_item):
    item = plex_item(in_item=("2160p",))  # Plex numbered the 2160p version first
    a, b = item.paths["1080p"], item.paths["2160p"]
    item.chapters[b] = chapters(intro=INTRO_X, credits=CREDITS_AT - 19_000)
    item.chapters[a] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    assert _outcomes(item.run("2160p")) == ["published"]
    item.add_part("1080p")
    out = item.run("1080p")
    assert "reason_code" not in out.publisher_rows[0]
    first = [SHOWN_INTRO, ("credits", CREDITS_AT - 19_000, DUR)]
    assert item.served() == item.recorded() == first
    # Alternating runs settle: the same version wins every time.
    commits = item.commits
    assert _outcomes(item.run("2160p"), item.run("1080p"), item.run("2160p")) == ["up_to_date"] * 3
    assert item.served() == first and item.commits == commits


def test_partial_disagreement_then_agreeing_credits_with_different_times(plex_item):
    item = plex_item()
    a, b = item.paths["1080p"], item.paths["2160p"]
    item.chapters[a] = chapters(intro=(11_000, 37_000), credits=CREDITS_AT)
    item.chapters[b] = chapters(intro=(11_000, 37_000), credits=CREDITS_AT - 19_000)
    outs = _outcomes(item.run("1080p"), item.run("2160p"), item.run("1080p"))
    assert outs == ["published", "up_to_date", "up_to_date"]  # A is first: its credits, B's run changes nothing
    assert item.served() == item.recorded() == [("intro", 11_000, 37_000), SHOWN_CREDITS] and item.commits == 1

    # Both re-cut without an intro chapter (a new length each: nothing carries over); the credits now agree 576 ms
    # apart.
    item.chapters[a] = chapters(credits=CREDITS_AT)
    item.chapters[b] = chapters(credits=CREDITS_AT + 576)
    item.durations[a] = item.durations[b] = NEW_CUT
    item.touch("1080p", 11)
    item.touch("2160p", 12)
    assert _outcomes(item.run("1080p")) == ["published"]  # B not decided again yet: our intro comes off
    new_credits = [("credits", CREDITS_AT, NEW_CUT)]
    assert item.served() == item.recorded() == new_credits and item.commits == 2
    # B's run keeps A's credits: A is first, and what the item shows is within 2 s of B's own reading anyway.
    assert _outcomes(item.run("2160p"), item.run("1080p"), item.run("2160p")) == ["up_to_date"] * 3
    assert item.served() == new_credits and item.commits == 2


def test_a_version_added_later_but_never_decided_leaves_the_items_markers(plex_item):
    item = plex_item(in_item=("1080p",))
    item.chapters[item.paths["1080p"]] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    assert _outcomes(item.run("1080p")) == ["published"]
    assert item.store.get_item_publish_state("plex-1", "7").item_files == (item.paths["1080p"],)
    item.add_part("2160p")  # its disk isn't mapped into the container: never decided
    out = item.run("1080p")
    assert _outcomes(out) == ["published"] and "reason_code" not in out.publisher_rows[0]  # the new part gets the keys
    assert item.served() == item.recorded() == [SHOWN_INTRO, SHOWN_CREDITS] and item.commits == 2
    assert item.store.get_item_publish_state("plex-1", "7").item_files == tuple(sorted(item.paths.values()))
    assert _outcomes(item.run("1080p")) == ["up_to_date"] and item.commits == 2


def test_a_version_with_nothing_to_show_leaves_what_the_first_version_decided(plex_item):
    item = plex_item(in_item=("1080p",))
    item.chapters[item.paths["1080p"]] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    assert _outcomes(item.run("1080p")) == ["published"]
    item.add_part("2160p")
    out = item.run("2160p")  # no chapters and no online answers: nothing decided for it
    assert _outcomes(out) == ["published"] and "reason_code" not in out.publisher_rows[0]  # the new part gets the keys
    assert item.served() == item.recorded() == [SHOWN_INTRO, SHOWN_CREDITS]


def test_a_version_decided_without_markers_hands_its_types_to_the_next_that_has_them(plex_item):
    item = plex_item(in_item=("2160p", "1080p"))  # the 2160p version is first in Plex's order
    item.chapters[item.paths["1080p"]] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    assert _outcomes(item.run("2160p")) == ["none"]
    assert _outcomes(item.run("1080p")) == ["published"]
    assert item.served() == item.recorded() == [SHOWN_INTRO, SHOWN_CREDITS]


def test_an_item_that_comes_back_is_written_again_not_reported_from_an_old_basis(plex_item):
    item = plex_item(versions=("1080p",))
    path = item.paths["1080p"]
    item.chapters[path] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    assert _outcomes(item.run("1080p")) == ["published"]
    item.item_ids[path] = None  # the library no longer lists the file
    assert _outcomes(item.run("1080p")) == ["waiting"]
    item.item_ids[path] = "7"
    item._sql(("DELETE FROM taggings WHERE metadata_item_id=7",))  # Plex rebuilt the item without our markers
    assert _outcomes(item.run("1080p")) == ["published"]
    assert item.served() == [SHOWN_INTRO, SHOWN_CREDITS] and item.commits == 2


def test_a_moved_file_with_nothing_to_show_still_writes_to_take_its_copy_off(plex_item):
    item = plex_item(versions=("1080p",))
    path = item.paths["1080p"]
    item.chapters[path] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    assert _outcomes(item.run("1080p")) == ["published"]
    item.move_part("1080p", 8)
    item.chapters[path] = chapters()
    item.durations[path] = NEW_CUT  # replaced by a cut without chapters: nothing decided, and item 8 has no row
    item.touch("1080p", 4)
    assert _outcomes(item.run("1080p")) == ["published"]
    assert item.part_types() == {os.path.basename(path): []}
    assert item.served(8) == []


def test_a_move_whose_write_fails_takes_the_old_copy_off_on_the_retry(plex_item):
    item = plex_item(versions=("1080p",))
    path = item.paths["1080p"]
    item.chapters[path] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    assert _outcomes(item.run("1080p")) == ["published"]
    item.move_part("1080p", 8)
    item.chapters[path] = chapters()
    item.durations[path] = NEW_CUT
    item.touch("1080p", 4)
    real_database = plex_db.LocalPlexDb._database

    def busy(publisher, *, read_only, deadline):
        if not read_only:
            raise PublishError("Plex is busy", state=Capability.UNREACHABLE)
        return real_database(publisher, read_only=read_only, deadline=deadline)

    with patch.object(plex_db.LocalPlexDb, "_database", busy):
        assert _outcomes(item.run("1080p")) == ["failed"]
    # The part still carries what was published on item 7, so the retry takes it off.
    assert item.part_types() == {os.path.basename(path): ["pv:credits", "pv:intros"]}
    assert _outcomes(item.run("1080p")) == ["published"]
    assert item.part_types() == {os.path.basename(path): []}


def _spy(monkeypatch, name: str) -> list[dict]:
    """Record the keyword arguments of every call to one ``PlexMarkerPublisher`` method."""
    calls: list[dict] = []
    real = getattr(plex_db.PlexMarkerPublisher, name)

    def spy(publisher, *args, **kwargs):
        calls.append(kwargs)
        return real(publisher, *args, **kwargs)

    monkeypatch.setattr(plex_db.PlexMarkerPublisher, name, spy)
    return calls


def test_a_write_that_changes_nothing_still_records_the_versions_it_saw(plex_item, monkeypatch):
    item = plex_item()
    a, b = item.paths["1080p"], item.paths["2160p"]
    item.chapters[a] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    item.chapters[b] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    assert _outcomes(item.run("1080p"), item.run("2160p"), item.run("1080p")) == ["published"] + ["up_to_date"] * 2
    assert item.store.get_item_publish_state("plex-1", "7").item_files == (a, b)
    commits = item.commits
    item._sql(("UPDATE media_parts SET deleted_at=1 WHERE file=?", (b,)))  # B's version removed from the item
    writes = _spy(monkeypatch, "write")
    assert _outcomes(item.run("1080p"), item.run("1080p")) == ["up_to_date", "up_to_date"]
    assert len(writes) == 1 and item.commits == commits
    assert item.store.get_item_publish_state("plex-1", "7").item_files == (a,)


def test_a_version_replaced_by_a_file_never_run_gets_that_files_markers_through_check_servers(plex_item):
    # An upgrade deleted the published file and Plex's scan pointed the part at the new one.
    item = plex_item(versions=("720p", "1080p"), in_item=("720p",))
    old, new = item.paths["720p"], item.paths["1080p"]
    item.chapters[old] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    item.chapters[new] = chapters(intro=INTRO_Y)
    item.durations[new] = NEW_CUT  # another cut: the old file's credits don't carry over to it
    assert _outcomes(item.run("720p")) == ["published"]
    assert item.served() == [SHOWN_INTRO, SHOWN_CREDITS]
    os.remove(old)
    item._sql(("UPDATE media_parts SET file=? WHERE file=?", (new, old)))

    assert _check_servers(item) == [("7", (new,))]
    assert _outcomes(item.run("1080p")) == ["published"]

    assert item.served() == item.recorded() == [("intro", *INTRO_Y)]
    assert item.store.get_item_publish_state("plex-1", "7").item_files == (new,)
    assert _check_servers(item) == []


@pytest.mark.parametrize("version_added", [False, True], ids=["same-versions", "version-added-before-upgrade"])
def test_an_item_recorded_without_its_versions_is_written_once_to_record_them(plex_item, monkeypatch, version_added):
    # A markers.db from before item versions were recorded: the next normal run writes the item once.
    item = plex_item(in_item=("1080p",))
    a = item.paths["1080p"]
    item.chapters[a] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    assert _outcomes(item.run("1080p")) == ["published"]
    item.store._conn.execute("DELETE FROM item_versions")
    assert item.store.get_item_publish_state("plex-1", "7").item_files is None
    if version_added:
        item.add_part("2160p")  # never decided
    writes = _spy(monkeypatch, "write")
    write_locks = []
    real_database = plex_db.LocalPlexDb._database

    def database(publisher, *, read_only, deadline):
        write_locks.append(not read_only)
        return real_database(publisher, read_only=read_only, deadline=deadline)

    monkeypatch.setattr(plex_db.LocalPlexDb, "_database", database)
    first, second = item.run("1080p"), item.run("1080p")
    if version_added:
        assert _outcomes(first, second) == ["published", "up_to_date"]  # the new part gets the item's keys
        assert item.served() == item.recorded() == [SHOWN_INTRO, SHOWN_CREDITS] and item.commits == 2
        assert item.store.get_item_publish_state("plex-1", "7").item_files == tuple(sorted(item.paths.values()))
    else:
        assert _outcomes(first, second) == ["up_to_date", "up_to_date"]
        assert len(writes) == 1 and item.commits == 1 and not any(write_locks)
        assert item.served() == item.recorded() == [SHOWN_INTRO, SHOWN_CREDITS]
        assert item.store.get_item_publish_state("plex-1", "7").item_files == (a,)


def test_an_item_whose_files_are_all_deleted_waits_for_the_library(plex_item):
    item = plex_item(versions=("1080p",))
    item.chapters[item.paths["1080p"]] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    assert _outcomes(item.run("1080p")) == ["published"]
    item._sql(("UPDATE media_parts SET deleted_at=1",))  # in Plex's trash; the item id still resolves
    row = item.run("1080p").publisher_rows[0]
    assert (row["status"], row["reason_code"]) == ("markers_waiting", "not_in_library")
    assert "Plex has no live files for this item" in row["message"]


@pytest.mark.parametrize("trigger", ["forced", "file-changed"])
def test_a_new_version_that_is_never_decided_leaves_our_markers_at_the_next_publish(plex_item, trigger):
    item = plex_item(in_item=("1080p",))
    item.chapters[item.paths["1080p"]] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    item.run("1080p")
    item.add_part("2160p")  # its disk isn't mapped into the container: never decided
    if trigger == "file-changed":
        item.touch("1080p", 9)
    out = item.run("1080p", force=trigger == "forced")
    assert _outcomes(out) == ["published"] and "reason_code" not in out.publisher_rows[0]  # the new part gets the keys
    assert item.served() == item.recorded() == [SHOWN_INTRO, SHOWN_CREDITS] and item.commits == 2
    assert _outcomes(item.run("1080p", force=trigger == "forced"), item.run("1080p")) == ["up_to_date"] * 2
    assert item.commits == 2
    both = ["pv:credits", "pv:intros"]
    assert item.part_types() == {os.path.basename(p): both for p in item.paths.values()}


def test_a_deleted_first_version_hands_its_types_to_the_next(plex_item):
    item = plex_item(in_item=("2160p",))  # Plex numbered the 2160p version first
    a, b = item.paths["1080p"], item.paths["2160p"]
    item.chapters[b] = chapters(intro=INTRO_X, credits=CREDITS_AT - 19_000)
    item.chapters[a] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    assert _outcomes(item.run("2160p")) == ["published"]
    item.add_part("1080p")
    item.run("1080p")
    assert item.served() == [SHOWN_INTRO, ("credits", CREDITS_AT - 19_000, DUR)]
    item.delete_part("2160p")
    assert _outcomes(item.run("1080p"), item.run("1080p")) == ["published", "up_to_date"]
    assert item.served() == item.recorded() == [SHOWN_INTRO, SHOWN_CREDITS]


def test_a_version_plex_still_lists_but_that_is_gone_from_disk_doesnt_hold_the_item_back(plex_item):
    # Sonarr deleted the Bluray copy at 17:25, and Plex still listed it when the WEBDL copy
    # was decided at 18:01; the item waited for the deleted copy forever.
    item = plex_item()
    item.chapters[item.paths["1080p"]] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    os.remove(item.paths["2160p"])  # Plex hasn't scanned since: its part is still live
    out = item.run("1080p")
    assert _outcomes(out) == ["published"] and "reason_code" not in out.publisher_rows[0]
    assert item.served() == item.recorded() == [SHOWN_INTRO, SHOWN_CREDITS] and item.commits == 1
    assert _outcomes(item.run("1080p")) == ["up_to_date"] and item.commits == 1


def test_a_version_behind_a_dangling_symlink_doesnt_hold_the_item_back(plex_item, tmp_path):
    # The version check counts a dangling link as gone (a symlinked 2160p whose remote mount
    # dropped can't be decided), unlike marking a file missing, which keeps the file.
    item = plex_item()
    item.chapters[item.paths["1080p"]] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    os.remove(item.paths["2160p"])
    os.symlink(tmp_path / "rclone" / "gone.mkv", item.paths["2160p"])
    out = item.run("1080p")
    assert _outcomes(out) == ["published"] and "reason_code" not in out.publisher_rows[0]
    assert item.served() == item.recorded() == [SHOWN_INTRO, SHOWN_CREDITS]


def test_a_replaced_version_whose_season_folder_went_with_it_doesnt_hold_the_item_back(plex_item, tmp_path):
    # Production (Plex items 695225, 694136, 694966): the replaced file was the only one in its season folder on that
    # disk, so the folder went with it; Plex still listed it, and the item waited for it with no markers.
    item = plex_item(in_item=("1080p",))
    item.chapters[item.paths["1080p"]] = chapters(credits=CREDITS_AT)
    replaced = str(tmp_path / "media" / "Show (2020) {tvdb-1}" / "Season 05" / "Show (2020) - S01E01 - HULU.mkv")
    item._sql(
        ("INSERT INTO media_items (id, metadata_item_id) VALUES (2, 7)",),
        ("INSERT INTO media_parts (id, media_item_id, file) VALUES (2, 2, ?)", (replaced,)),
    )
    out = item.run("1080p")
    assert _outcomes(out) == ["published"] and "reason_code" not in out.publisher_rows[0]
    assert item.served() == item.recorded() == [SHOWN_CREDITS]
    assert _outcomes(item.run("1080p")) == ["up_to_date"] and item.commits == 1


def test_a_version_on_disk_but_never_checked_is_not_waited_for(plex_item):
    # Production (Hawaii Five-0 S07E05): the h265 version was in no job, so the h264 one waited through every retry.
    # Nothing waits now: the decided version is written, and nothing is queued for the other.
    item = plex_item()
    item.chapters[item.paths["1080p"]] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    out = item.run("1080p")
    row = out.publisher_rows[0]
    assert _outcomes(out) == ["published"] and row["status"] == "markers_written"
    assert "reason_code" not in row and "unchecked_files" not in row
    assert job_runner.retry_reason(row) is None
    assert item.served() == item.recorded() == [SHOWN_INTRO, SHOWN_CREDITS]


@pytest.mark.parametrize("agree", [True, False], ids=["same-cut", "another-cut"])
def test_a_sibling_decided_later_settles_on_the_first_versions_times_without_flapping(plex_item, agree):
    item = plex_item()
    item.chapters[item.paths["1080p"]] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    item.chapters[item.paths["2160p"]] = chapters(intro=INTRO_X, credits=CREDITS_AT - (0 if agree else 19_000))
    assert _outcomes(item.run("1080p")) == ["published"]

    later = item.run("2160p").publisher_rows[0]

    assert "unchecked_files" not in later and "reason_code" not in later
    assert item.served() == [SHOWN_INTRO, SHOWN_CREDITS]  # the 1080p version is first in Plex's order
    commits = item.commits
    assert _outcomes(item.run("1080p"), item.run("2160p"), item.run("1080p")) == ["up_to_date"] * 3
    assert item.served() == item.recorded() == [SHOWN_INTRO, SHOWN_CREDITS] and item.commits == commits


def test_a_version_on_a_disk_that_isnt_mounted_is_not_waited_for(plex_item, tmp_path):
    item = plex_item(in_item=("1080p",))
    item.chapters[item.paths["1080p"]] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    unmounted = str(tmp_path / "unmounted" / "Show (2020) {tvdb-1}" / "Season 01" / "Show (2020) - S01E01 - 2160p.mkv")
    item._sql(
        ("INSERT INTO media_items (id, metadata_item_id) VALUES (2, 7)",),
        ("INSERT INTO media_parts (id, media_item_id, file) VALUES (2, 2, ?)", (unmounted,)),
    )
    row = item.run("1080p").publisher_rows[0]
    assert row["status"] == "markers_written" and "reason_code" not in row
    assert item.served() == [SHOWN_INTRO, SHOWN_CREDITS]


@contextlib.contextmanager
def _another_program_writing(db: str):
    """Another program holding Plex's database write lock (production: a Kometa-style tool, 30.8 s)."""
    locker = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
    locker.execute("BEGIN IMMEDIATE")
    try:
        yield locker
    finally:
        if locker.in_transaction:
            locker.execute("ROLLBACK")
        locker.close()


def test_a_publish_waits_out_another_program_holding_plex_s_database_past_the_old_wait(plex_item, monkeypatch):
    # Scaled 1:60: the job's wait (120 s -> 2 s) outlasts a hold twice production's 30.8 s, which beat the old 30 s.
    monkeypatch.setattr(plex_db, "BUSY_TIMEOUT_S", plex_db.BUSY_TIMEOUT_S / 60)
    item = plex_item(versions=("1080p",))
    item.chapters[item.paths["1080p"]] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    with _another_program_writing(item.db) as locker:
        let_go = threading.Timer(2 * 30.8 / 60, lambda: locker.execute("ROLLBACK"))
        let_go.start()
        out = item.run("1080p")
        let_go.join(5)
    assert _outcomes(out) == ["published"] and "reason_code" not in out.publisher_rows[0]
    assert item.served() == item.recorded() == [SHOWN_INTRO, SHOWN_CREDITS] and item.commits == 1


@pytest.mark.parametrize(
    ("retried", "then"),
    [(True, "this job tries again in a few minutes"), (False, "trying again on the next job")],
    ids=["job-retries-it", "no-retry-follows"],
)
def test_a_publish_plex_s_busy_database_refuses_fails_with_the_cause_and_its_retry_writes_it(
    plex_item, monkeypatch, retried, then
):
    monkeypatch.setattr(plex_db, "BUSY_TIMEOUT_S", 0.3)
    item = plex_item(versions=("1080p",))
    item.chapters[item.paths["1080p"]] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    with _another_program_writing(item.db):
        out = item.run("1080p", busy_writes_retried=retried)
    row = out.publisher_rows[0]
    assert _outcomes(out) == ["failed"]
    assert (row["status"], row["reason_code"]) == ("failed", PLEX_DB_BUSY)
    # "Tries again in a few minutes" only where the job does queue the retry; otherwise the accurate "next run".
    assert row["message"] == f"Plex's database was busy (held by another program) for 1 s; {then}"
    assert item.store.get_publish_state(item.store.get_file(item.paths["1080p"]).id, "plex-1").message == row["message"]
    assert job_runner.retry_reason(row) == PLEX_DB_BUSY  # the job queues the file's retry, minutes away
    assert item.store.get_item_publish_state("plex-1", "7").status == "failed"
    assert item.served() == [] and item.commits == 0
    # The retry, once the other program let go, writes what a publish never refused writes.
    assert _outcomes(item.run("1080p")) == ["published"]
    assert item.served() == item.recorded() == [SHOWN_INTRO, SHOWN_CREDITS] and item.commits == 1
    assert item.part_types() == {os.path.basename(item.paths["1080p"]): ["pv:credits", "pv:intros"]}


def test_a_busy_database_during_the_capability_check_fails_the_file_for_a_retry_and_isnt_reused(plex_item, monkeypatch):
    # The check's lock wait gave up, the file was Skipped with no retry, and the UNREACHABLE
    # answer was reused for 5 minutes, skipping the job's next files too.
    monkeypatch.setattr(plex_db, "BUSY_TIMEOUT_S", 0.3)
    item = plex_item(versions=("1080p",))
    item.chapters[item.paths["1080p"]] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    ctx = _ctx(item.store, item.registry, settings_raw=NO_ONLINE)
    ctx.busy_writes_retried = True
    run = ProcessableItem(canonical_path=item.paths["1080p"], server_id="plex-1")
    lock = plex_db._db_lock(item.db)
    lock.acquire()  # another task of ours holds Plex's database through the whole check
    try:
        out = pipeline.check_item(run, ctx=ctx)
    finally:
        lock.release()
    row = out.publisher_rows[0]
    assert _outcomes(out) == ["failed"]
    assert (row["status"], row["reason_code"]) == ("failed", PLEX_DB_BUSY)
    assert row["message"] == "Another task is still using this Plex database; this job tries again in a few minutes"
    assert job_runner.retry_reason(row) == PLEX_DB_BUSY
    assert ctx.busy_promised() == {item.paths["1080p"]}
    # The same job's next file asks again, and publishes once the database is free.
    assert _outcomes(pipeline.check_item(run, ctx=ctx)) == ["published"]
    assert item.served() == [SHOWN_INTRO, SHOWN_CREDITS]


@pytest.mark.parametrize("retried", [True, False], ids=["job-retries", "no-retry-follows"])
def test_no_more_files_are_promised_a_busy_retry_than_one_retry_job_takes(plex_item, retried):
    item = plex_item(versions=("1080p",))
    ctx = _ctx(item.store, item.registry, settings_raw=NO_ONLINE)
    ctx.busy_writes_retried, ctx.retry_file_cap = retried, 2
    promised = [ctx.promise_busy_retry(path) for path in ("/m/a.mkv", "/m/b.mkv", "/m/c.mkv", "/m/a.mkv")]
    assert promised == ([True, True, False, True] if retried else [False] * 4)
    assert ctx.busy_promised() == ({"/m/a.mkv", "/m/b.mkv"} if retried else set())


def test_a_cancelled_job_stops_waiting_for_plex_s_busy_database_within_a_slice(plex_item, monkeypatch):
    # A job's wait is 120 s; its threads must not sit it out once the user cancels the job.
    monkeypatch.setattr(plex_db, "BUSY_TIMEOUT_S", 30.0)
    item = plex_item(versions=("1080p",))
    item.chapters[item.paths["1080p"]] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    cancelled = threading.Event()
    threading.Timer(0.3, cancelled.set).start()
    ctx = _ctx(item.store, item.registry, settings_raw=NO_ONLINE)
    start = time.monotonic()
    with _another_program_writing(item.db):
        out = pipeline.check_item(
            ProcessableItem(canonical_path=item.paths["1080p"], server_id="plex-1"),
            ctx=ctx,
            cancel_check=cancelled.is_set,
        )
    assert time.monotonic() - start < 0.3 + plex_db.WAIT_SLICE_S + 1.0
    assert _outcomes(out) == ["failed"] and item.served() == [] and item.commits == 0


def test_a_transient_failure_keeps_the_item_row_so_the_next_run_removes_the_credits(plex_item):
    item = plex_item(versions=("1080p",))
    path = item.paths["1080p"]
    item.chapters[path] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    item.run("1080p")
    item.chapters[path] = chapters(intro=INTRO_X)
    item.durations[path] = NEW_CUT  # a new cut without credits: nothing carries over
    item.touch("1080p", 3)
    real_database = plex_db.LocalPlexDb._database

    def busy(publisher, *, read_only, deadline):
        if not read_only:
            raise PublishError("Plex is busy", state=Capability.UNREACHABLE)
        return real_database(publisher, read_only=read_only, deadline=deadline)

    with patch.object(plex_db.LocalPlexDb, "_database", busy):
        out = item.run("1080p")
    assert _outcomes(out) == ["failed"]
    # Only a wait for the database that ran out is retried by the job; any other failure waits for the next run.
    assert "reason_code" not in out.publisher_rows[0] and job_runner.retry_reason(out.publisher_rows[0]) is None
    assert item.store.get_item_publish_state("plex-1", "7").status == "failed"
    assert item.served() == item.recorded() == [SHOWN_INTRO, SHOWN_CREDITS]
    assert _outcomes(item.run("1080p"), item.run("1080p")) == ["published", "up_to_date"]
    assert item.served() == item.recorded() == [SHOWN_INTRO] and item.commits == 2


def test_agreeing_versions_with_different_runtimes_commit_once(plex_item):
    # Credits that run to the end differ by the runtimes (800 ms here); each version must not rewrite the other's.
    item = plex_item()
    a, b = item.paths["1080p"], item.paths["2160p"]
    item.durations[b] = DUR + 800
    item.chapters[a] = chapters(credits=CREDITS_AT)
    item.chapters[b] = chapters(credits=CREDITS_AT)
    assert _outcomes(item.run("1080p"), item.run("2160p")) == ["published", "up_to_date"]
    assert _outcomes(item.run("1080p")) == ["up_to_date"]  # 1080p's publish already shows what 2160p agrees with
    outs = [item.run(v) for _ in range(3) for v in ("2160p", "1080p")]
    assert _outcomes(*outs) == ["up_to_date"] * 6
    assert item.commits == 1 and item.served() == item.recorded()


def test_a_merge_takes_the_moved_versions_credits_off_its_part(plex_item):
    item = plex_item(in_item=("1080p",))
    a, b = item.paths["1080p"], item.paths["2160p"]
    item.move_part("1080p", 7)
    item.add_part("2160p", item=8)
    item.move_part("2160p", 8)
    item.chapters[a] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    item.chapters[b] = chapters(intro=INTRO_X, credits=CREDITS_AT - 19_000)
    assert _outcomes(item.run("1080p"), item.run("2160p")) == ["published", "published"]

    item.move_part("2160p", 7)  # the user merges item 8 into 7
    item._sql(("DELETE FROM taggings WHERE metadata_item_id=8",), ("DELETE FROM metadata_items WHERE id=8",))
    # A's decision and item 7's row are unchanged, but its read-back sees the part that joined: A is first in Plex's
    # order, so the moved part gets A's credits in place of its own.
    assert _outcomes(item.run("1080p"), item.run("2160p"), item.run("1080p")) == ["published"] + ["up_to_date"] * 2
    assert item.served() == item.recorded() == [SHOWN_INTRO, SHOWN_CREDITS]
    both = ["pv:credits", "pv:intros"]
    assert item.part_types() == {os.path.basename(a): both, os.path.basename(b): both}
    commits = item.commits
    assert _outcomes(item.run("1080p"), item.run("2160p")) == ["up_to_date"] * 2 and item.commits == commits


def test_a_split_takes_the_credits_that_went_to_review_off_the_moved_part(plex_item):
    item = plex_item()
    a, b = item.paths["1080p"], item.paths["2160p"]
    item.chapters[a] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    item.chapters[b] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    assert _outcomes(item.run("1080p"), item.run("2160p"), item.run("1080p"))[-1] in ("published", "up_to_date")
    assert item.served() == [SHOWN_INTRO, SHOWN_CREDITS]

    item.move_part("2160p", 8)  # the user splits B off into its own item
    item.chapters[b] = chapters(intro=INTRO_X)  # and B's credits chapter is gone in a new cut
    item.durations[b] = NEW_CUT
    item.touch("2160p", 31)
    assert _outcomes(item.run("2160p")) == ["published"]
    assert item.served(8) == item.recorded(8) == [SHOWN_INTRO]
    assert _outcomes(item.run("1080p")) == ["up_to_date"]
    assert item.served(7) == item.recorded(7) == [SHOWN_INTRO, SHOWN_CREDITS]
    assert item.part_types() == {os.path.basename(a): ["pv:credits", "pv:intros"], os.path.basename(b): ["pv:intros"]}


def test_concurrent_versions_leave_the_item_row_matching_what_plex_serves(plex_item, monkeypatch):
    # B's new cut adds credits and B's publish commits them while A's run, whose new cut has no markers at all, holds
    # the item row it read before that commit. A must not record the item as empty while Plex serves B's credits.
    item = plex_item()
    a, b = item.paths["1080p"], item.paths["2160p"]
    item.chapters[a] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    item.chapters[b] = chapters(intro=INTRO_X)
    assert _outcomes(item.run("1080p"), item.run("2160p"), item.run("1080p")) == ["published"] + ["up_to_date"] * 2
    assert item.served() == item.recorded() == [SHOWN_INTRO, SHOWN_CREDITS]

    item.chapters[b] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    item.touch("2160p", 21)
    item.chapters[a] = chapters()
    item.durations[a] = NEW_CUT
    item.touch("1080p", 22)

    b_decided_what_to_show = threading.Event()
    a_reached_the_item = threading.Event()
    b_done = threading.Event()
    real_desired = plex_db.PlexMarkerPublisher._desired
    real_previous = pipeline._previous_on_item

    def desired(publisher, *args, **kwargs):
        out = real_desired(publisher, *args, **kwargs)
        if threading.current_thread().name == "B":
            b_decided_what_to_show.set()  # B has read A's old decision and is about to write
            assert a_reached_the_item.wait(10)
        return out

    def previous(item_row, publisher):
        out = real_previous(item_row, publisher)
        if threading.current_thread().name == "A":
            a_reached_the_item.set()
            b_done.wait(10)  # without the item lock: A holds this row while B commits
        return out

    class Arrival:
        """The item lock, noticing A queueing behind B."""

        def __init__(self):
            self._lock = threading.Lock()

        def __enter__(self):
            if threading.current_thread().name == "A":
                a_reached_the_item.set()
            self._lock.acquire()

        def __exit__(self, *exc):
            self._lock.release()

    monkeypatch.setattr(plex_db.PlexMarkerPublisher, "_desired", desired)
    monkeypatch.setattr(pipeline, "_previous_on_item", previous)
    monkeypatch.setattr(pipeline, "_ITEM_LOCKS", pipeline._KeyedLocks(lock_factory=Arrival))
    results = {}

    def run_b():
        results["B"] = item.run("2160p")
        b_done.set()

    def run_a():
        b_decided_what_to_show.wait(10)
        results["A"] = item.run("1080p")

    threads = [threading.Thread(target=run_b, name="B"), threading.Thread(target=run_a, name="A")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert set(results) == {"A", "B"}
    # A's new cut holds nothing, so the item shows B's decision; A's record must say so too.
    assert item.served() == item.recorded() == [SHOWN_INTRO, SHOWN_CREDITS]
    for _ in range(2):
        item.run("2160p")
        item.run("1080p")
        assert item.served() == item.recorded() == [SHOWN_INTRO, SHOWN_CREDITS]


@pytest.mark.parametrize(
    ("served", "others_alongside", "shown"),
    [
        ({T.INTRO: [(1, 2)], T.CREDITS: [(5, 9)]}, False, "ours"),
        ({T.INTRO: [(1, 2)]}, False, "missing"),
        ({T.INTRO: [(1, 2)], T.CREDITS: [(4, 9)]}, False, "replaced"),
        ({T.INTRO: [(1, 2)], T.CREDITS: [(5, 9), (7, 8)]}, False, "replaced"),  # Plex: a row beside ours
        ({T.INTRO: [(1, 2)], T.CREDITS: [(5, 9), (7, 8)]}, True, "ours"),  # Jellyfin: another provider beside ours
        ({T.INTRO: [(1, 2)], T.CREDITS: [(7, 8)]}, True, "replaced"),
        ({}, True, "missing"),
    ],
)
def test_compare_shown_matrix(served, others_alongside, shown):
    from media_preview_generator.markers.publishers.base import compare_shown

    ours = [Marker(T.INTRO, 1, 2, ("a",)), Marker(T.CREDITS, 5, 9, ("a",))]
    assert compare_shown(ours, served, others_alongside=others_alongside).value == shown


# --- Read-back verify: a file whose decision and item row are unchanged is only "Up to date" when the server still
# --- shows what this app left there (lab: Plex re-detection and rescans wiped markers while jobs said up to date).


# Plex numbers an item's marker rows by text, then start, whenever it adds its own (see _plan).
PLEX_NUMBERING = (
    "UPDATE taggings SET [index]=(SELECT n FROM (SELECT id, ROW_NUMBER() OVER (ORDER BY text, time_offset, "
    "end_time_offset) - 1 AS n FROM taggings WHERE metadata_item_id=7) AS r WHERE r.id=taggings.id) "
    "WHERE metadata_item_id=7",
)


def _plex_native_credits(item: PlexItem, start: int, end: int) -> None:
    """What Plex's own credits detection leaves: our credits rows gone, one of its own (no pv: keys) in their place."""
    item._sql(
        ("DELETE FROM taggings WHERE metadata_item_id=7 AND text='credits'",),
        (
            "INSERT INTO taggings (metadata_item_id, tag_id, [index], text, time_offset, end_time_offset, thumb_url, "
            "created_at, extra_data) VALUES (7, 563, 9, 'credits', ?, ?, '', 0, '')",
            (start, end),
        ),
        PLEX_NUMBERING,
    )


class TestReadBackVerify:
    def test_plex_wiped_by_a_rescan_is_written_again(self, plex_item):
        item = plex_item(versions=("1080p",))
        item.chapters[item.paths["1080p"]] = chapters(intro=INTRO_X, credits=CREDITS_AT)
        assert _outcomes(item.run("1080p")) == ["published"]
        item._sql(("DELETE FROM taggings WHERE metadata_item_id=7",))
        assert item.served() == []

        out = item.run("1080p")

        assert _outcomes(out) == ["published"]
        assert (out.publisher_rows[0]["status"], out.publisher_rows[0]["message"]) == ("markers_written", "2 marker(s)")
        assert item.served() == item.recorded() == [SHOWN_INTRO, SHOWN_CREDITS] and item.commits == 2
        assert _outcomes(item.run("1080p")) == ["up_to_date"] and item.commits == 2

    @pytest.mark.parametrize(
        ("setting", "outcome", "served_credits", "message"),
        [
            ("restore", "published", SHOWN_CREDITS, "2 marker(s)"),
            ("keep_plex", "up_to_date", ("credits", 1_282_000, 1_300_000), "Keeping Plex's credits"),
        ],
        ids=["restore", "keep_plex"],
    )
    def test_plex_own_detection_replacing_ours_follows_on_plex_redetect(
        self, plex_item, setting, outcome, served_credits, message
    ):
        item = plex_item(versions=("1080p",))
        item.cfg.markers["plex"]["on_plex_redetect"] = setting
        item.chapters[item.paths["1080p"]] = chapters(intro=INTRO_X, credits=CREDITS_AT)
        item.run("1080p")
        _plex_native_credits(item, 1_280_000, 1_302_000)  # served 1:21:20–1:21:40 (Plex's non-final shift)

        outs = [item.run("1080p"), item.run("1080p")]

        assert _outcomes(*outs) == [outcome, "up_to_date"]
        assert [o.publisher_rows[0]["message"] for o in outs] == [
            message,
            "Up to date" if setting == "restore" else message,
        ]
        assert item.served() == [SHOWN_INTRO, served_credits]
        # Kept credits are Plex's, not ours: the item record holds only the intro and remembers the kept type.
        assert item.recorded() == ([SHOWN_INTRO, SHOWN_CREDITS] if setting == "restore" else [SHOWN_INTRO])
        assert item.kept() == (set() if setting == "restore" else {"credits"})
        assert item.commits == (2 if setting == "restore" else 1)

    @pytest.mark.parametrize(
        ("setting", "stored", "outcome", "plex_shown"),
        [
            ("restore", (600_000, 660_000), "published", None),
            ("keep_plex", (600_000, 660_000), "up_to_date", ("credits", 602_000, 658_000)),
            # Credits after the end of the 22-minute file can't be right: Plex hasn't processed it, so ours go back.
            ("keep_plex", (1_330_000, 1_340_000), "published", None),
        ],
        ids=["restore", "keep-plexs", "keep-plexs-cant-be-right"],
    )
    def test_a_plex_row_next_to_ours_counts_as_replaced(self, plex_item, setting, stored, outcome, plex_shown):
        # Plex added its own credits beside ours: two credits markers show, so ours no longer stand alone.
        item = plex_item(versions=("1080p",))
        item.cfg.markers["plex"]["on_plex_redetect"] = setting
        item.chapters[item.paths["1080p"]] = chapters(intro=INTRO_X, credits=CREDITS_AT)
        item.run("1080p")
        item._sql(
            (
                "INSERT INTO taggings (metadata_item_id, tag_id, [index], text, time_offset, end_time_offset, "
                "thumb_url, created_at, extra_data) "
                f"VALUES (7, 563, 9, 'credits', {stored[0]}, {stored[1]}, '', 0, '')",
            ),
            PLEX_NUMBERING,
        )
        assert _outcomes(item.run("1080p")) == [outcome]
        expected = [SHOWN_INTRO, SHOWN_CREDITS] if plex_shown is None else [SHOWN_INTRO, plex_shown, SHOWN_CREDITS]
        assert sorted(item.served(), key=lambda s: s[1]) == sorted(expected, key=lambda s: s[1])
        # Kept per type: the credits rows (Plex's, and ours beside it) are left alone; the intro stays ours.
        assert item.kept() == (set() if plex_shown is None else {"credits"})

    def test_keep_plex_still_restores_markers_that_are_simply_gone(self, plex_item):
        item = plex_item(versions=("1080p",))
        item.cfg.markers["plex"]["on_plex_redetect"] = "keep_plex"
        item.chapters[item.paths["1080p"]] = chapters(intro=INTRO_X, credits=CREDITS_AT)
        item.run("1080p")
        item._sql(("DELETE FROM taggings WHERE metadata_item_id=7 AND text='credits'",))
        assert _outcomes(item.run("1080p")) == ["published"]
        assert item.served() == [SHOWN_INTRO, SHOWN_CREDITS] and item.kept() == set()

    def test_plex_read_failure_keeps_up_to_date_and_writes_nothing(self, plex_item, monkeypatch):
        item = plex_item(versions=("1080p",))
        item.chapters[item.paths["1080p"]] = chapters(intro=INTRO_X, credits=CREDITS_AT)
        ctx = _ctx(item.store, item.registry, settings_raw=NO_ONLINE)
        path = ProcessableItem(canonical_path=item.paths["1080p"], server_id="plex-1")
        assert pipeline.check_item(path, ctx=ctx).outcome_key == "markers_published"  # capability cached READY
        item._sql(("DELETE FROM taggings WHERE metadata_item_id=7",))
        # Plex stopped holding its database over a minute ago: the read-back can't be trusted, so nothing is decided
        # from it.
        monkeypatch.setattr(plex_db, "shm_lock_held_elsewhere", lambda _db, **_kw: False)
        plex_db._ready_file_checks.clear()

        out = pipeline.check_item(path, ctx=ctx)

        assert (out.outcome_key, out.publisher_rows[0]["message"]) == ("markers_up_to_date", "Up to date")
        assert item.commits == 1

    def test_plex_stopping_within_the_trusted_minute_is_caught_by_the_write(self, plex_item, monkeypatch):
        item = plex_item(versions=("1080p",))
        item.chapters[item.paths["1080p"]] = chapters(intro=INTRO_X, credits=CREDITS_AT)
        ctx = _ctx(item.store, item.registry, settings_raw=NO_ONLINE)
        path = ProcessableItem(canonical_path=item.paths["1080p"], server_id="plex-1")
        assert pipeline.check_item(path, ctx=ctx).outcome_key == "markers_published"
        item._sql(("DELETE FROM taggings WHERE metadata_item_id=7",))
        # Reads trust the READY check for a minute; the write proves Plex holds the database again and refuses.
        monkeypatch.setattr(plex_db, "shm_lock_held_elsewhere", lambda _db, **_kw: False)

        out = pipeline.check_item(path, ctx=ctx)

        assert out.outcome_key == "failed"
        assert "Markers are only written while Plex is running" in out.publisher_rows[0]["message"]
        assert item.commits == 1

    def test_a_write_that_finds_nothing_left_to_do_under_the_lock_is_up_to_date(self, plex_item, monkeypatch):
        # Another version's publish wrote the same rows between the snapshot plan and the write lock.
        item = plex_item(versions=("1080p",))
        item.chapters[item.paths["1080p"]] = chapters(intro=INTRO_X, credits=CREDITS_AT)
        item.run("1080p")
        real = plex_db._nothing_to_write
        calls = []

        def stale_snapshot(plan):
            calls.append(plan)
            return False if len(calls) == 1 else real(plan)

        monkeypatch.setattr(plex_db, "_nothing_to_write", stale_snapshot)
        assert _outcomes(item.run("1080p", force=True)) == ["up_to_date"]
        assert len(calls) == 2 and item.commits == 1

    def test_forced_run_that_restores_plex_markers_is_labelled_written(self, plex_item):
        item = plex_item(versions=("1080p",))
        item.chapters[item.paths["1080p"]] = chapters(intro=INTRO_X, credits=CREDITS_AT)
        item.run("1080p")
        assert _outcomes(item.run("1080p", force=True)) == ["up_to_date"] and item.commits == 1  # a true no-op
        item._sql(("DELETE FROM taggings WHERE metadata_item_id=7",))
        assert _outcomes(item.run("1080p", force=True)) == ["published"] and item.commits == 2


@pytest.fixture
def jf_run(jellyfin, tmp_path):
    jellyfin.server.resolve_remote_path_to_item_id.return_value = jellyfin.item_id
    jellyfin.server.get_external_ids.return_value = None
    reg = FakeRegistry({jellyfin.cfg.id: jellyfin.cfg}, servers_by_id={jellyfin.cfg.id: jellyfin.server})
    store = MarkerStore(str(tmp_path / "markers.db"))
    item = ProcessableItem(canonical_path=jellyfin.path, server_id=jellyfin.cfg.id)

    def run(*, force=False):
        with (
            patch.object(pipeline, "probe_media", return_value=MediaProbe(DUR, CHAPTERS_BOTH)),
            patch.object(
                type(_publisher(jellyfin)), "capability", return_value=CapabilityReport(Capability.READY, "ok")
            ),
        ):
            return pipeline.check_item(item, ctx=_ctx(store, reg, settings_raw=NO_ONLINE, force=force))

    yield run
    store.close()


class TestJellyfinReadBackVerify:
    def test_markers_the_plugin_lost_are_written_again(self, jellyfin, jf_run):
        assert jf_run().outcome_key == "markers_published"
        jellyfin.server.put_bridge_markers.reset_mock()
        assert jf_run().outcome_key == "markers_up_to_date"
        jellyfin.server.put_bridge_markers.assert_not_called()

        jellyfin.server.delete_bridge_markers("abc")  # the plugin's cleanup after a remove and re-add
        out = jf_run()

        assert (out.outcome_key, out.publisher_rows[0]["message"]) == ("markers_published", "2 marker(s)")
        assert jellyfin.shown() == jellyfin.both
        assert jellyfin.server.put_bridge_markers.call_count == 1

    def test_another_providers_segment_beside_ours_is_still_up_to_date(self, jellyfin, jf_run):
        jf_run()
        jellyfin.server.put_bridge_markers.reset_mock()
        served = jellyfin.server.get_media_segments.side_effect
        other = {"Id": "x", "ItemId": "abc", "Type": "Intro", "StartTicks": 50_000_000, "EndTicks": 400_000_000}
        jellyfin.server.get_media_segments.side_effect = lambda item_id, **_kw: [*served(item_id), other]
        assert jf_run().outcome_key == "markers_up_to_date"
        assert jf_run(force=True).outcome_key == "markers_up_to_date"
        jellyfin.server.put_bridge_markers.assert_not_called()

    @pytest.mark.parametrize("first_read", ["replaced", "unreadable"])
    def test_forced_run_posts_unless_jellyfin_is_known_to_serve_ours(self, jellyfin, jf_run, first_read):
        jf_run()
        served = jellyfin.server.get_media_segments.side_effect
        # The plugin still holds ours for this file; only Jellyfin's own list differs (or can't be read).
        answers = []

        def segments(item_id, **_kw):
            answers.append(item_id)
            if len(answers) > 1:
                return served(item_id)
            if first_read == "unreadable":
                return None
            return [{"Id": "x", "ItemId": item_id, "Type": "Intro", "StartTicks": 1, "EndTicks": 300_000_000}]

        jellyfin.server.get_media_segments.side_effect = segments
        jellyfin.server.put_bridge_markers.reset_mock()
        assert jf_run(force=True).outcome_key == "markers_published"
        assert jellyfin.server.put_bridge_markers.call_count == 1 and jellyfin.shown() == jellyfin.both

    def test_a_replaced_file_with_the_same_markers_sends_the_new_file_size(self, jellyfin, jf_run):
        # A Tdarr in-place transcode keeps the chapters; Jellyfin still lists the old segments.
        jf_run()
        assert jellyfin.server.put_bridge_markers.call_args.kwargs == {"file_size": 100}
        with open(jellyfin.path, "wb") as fh:
            fh.write(b"y" * 250)
        os.utime(jellyfin.path, ns=(9, 9))
        jellyfin.server.put_bridge_markers.reset_mock()

        out = jf_run()

        jellyfin.server.put_bridge_markers.assert_called_once_with("abc", ANY, file_size=250)
        assert (out.outcome_key, out.publisher_rows[0]["message"]) == ("markers_published", "2 marker(s)")
        jellyfin.server.put_bridge_markers.reset_mock()
        assert jf_run(force=True).outcome_key == "markers_up_to_date"  # the plugin now holds this file's size
        jellyfin.server.put_bridge_markers.assert_not_called()

    def test_read_failure_keeps_up_to_date_without_writing(self, jellyfin, jf_run):
        jf_run()
        jellyfin.server.delete_bridge_markers("abc")
        jellyfin.server.put_bridge_markers.reset_mock()
        jellyfin.server.get_media_segments.side_effect = lambda item_id, **_kw: None  # Jellyfin didn't answer
        out = jf_run()
        assert (out.outcome_key, out.publisher_rows[0]["message"]) == ("markers_up_to_date", "Up to date")
        jellyfin.server.put_bridge_markers.assert_not_called()

    def test_forced_run_is_written_only_when_it_restores_something(self, jellyfin, jf_run):
        jf_run()
        jellyfin.server.put_bridge_markers.reset_mock()
        assert jf_run(force=True).outcome_key == "markers_up_to_date"  # still shown: no POST, a true no-op
        jellyfin.server.put_bridge_markers.assert_not_called()
        jellyfin.server.delete_bridge_markers("abc")
        assert jf_run(force=True).outcome_key == "markers_published"
        assert jellyfin.shown() == jellyfin.both and jellyfin.server.put_bridge_markers.call_count == 1


# --- "Keep Plex's" per type (read-back review HIGH-1/MED-1): once Plex's own detection replaced our marker of a type
# --- on a server set to keep them, no path deletes Plex's rows of that type.

PLEX_INTRO = ("intro", 60_000, 90_000)
INTRO_Y = (200_000, 230_000)


def _native_intro(item: PlexItem, start: int = 60_000, end: int = 90_000) -> None:
    """Plex's own intro detection: our intro row gone, one of its own in its place."""
    item._sql(
        ("DELETE FROM taggings WHERE metadata_item_id=7 AND text='intro'",),
        (
            "INSERT INTO taggings (metadata_item_id, tag_id, [index], text, time_offset, end_time_offset, thumb_url, "
            "created_at, extra_data) VALUES (7, 563, 0, 'intro', ?, ?, '', 0, '')",
            (start, end),
        ),
        PLEX_NUMBERING,
    )


PLEX_CREDITS = ("credits", 1_295_324, DUR - 2_000)  # Plex's own, stored 2 s earlier and not flagged final
TEXT_CREDITS_SHOWN = ("credits", 1_296_000, DUR - 2_000)  # its end taken from the agreeing Plex marker (rule 7)


def _native_credits(item: PlexItem) -> None:
    """Plex's own credits detection, in its database and in what its API serves for the item."""
    item._sql(
        (
            "INSERT INTO taggings (metadata_item_id, tag_id, [index], text, time_offset, end_time_offset, thumb_url, "
            "created_at, extra_data) VALUES (7, 563, 0, 'credits', ?, ?, '', 0, '')",
            (PLEX_CREDITS[1] - 2_000, DUR),
        ),
        PLEX_NUMBERING,
    )
    item.server.get_markers.return_value = [
        {"type": "credits", "start_ms": PLEX_CREDITS[1], "end_ms": PLEX_CREDITS[2], "final": False}
    ]
    item.server.get_part_durations.return_value = [DUR]


def _credit_text() -> tuple[MagicMock, tuple]:
    """A credit text detector answering 0.7 s after Plex's credits start (they agree), and its registration."""
    text = MagicMock(return_value=[Candidate(MarkerType.CREDITS, TEXT_CREDITS_SHOWN[1], None, Source.CREDITS_TEXT)])
    return text, (pipeline.LocalDetectorSpec(Source.CREDITS_TEXT, frozenset({MarkerType.CREDITS}), text),)


def _published_then_replaced(plex_item, setting: str, versions=("1080p",)) -> PlexItem:
    item = plex_item(versions=versions)
    item.cfg.markers["plex"]["on_plex_redetect"] = setting
    for version in versions:
        item.chapters[item.paths[version]] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    for version in versions:
        item.run(version)
    assert item.served() == [SHOWN_INTRO, SHOWN_CREDITS]
    _native_intro(item)
    return item


def _plex_restarting(item: PlexItem, monkeypatch) -> None:
    monkeypatch.setattr(plex_db, "shm_lock_held_elsewhere", lambda _db, **_kw: False)
    item.server.get_server_status.return_value = None


def _plex_back(item: PlexItem, monkeypatch) -> None:
    monkeypatch.setattr(plex_db, "shm_lock_held_elsewhere", lambda _db, **_kw: True)
    item.server.get_server_status.return_value = {"plex_pass": True, "version": PLEX_VERSION}


def _plex_statements(monkeypatch) -> list[str]:
    """Every statement run on Plex's database from now on."""
    log: list[str] = []
    original = plex_db.LocalPlexDb._connect

    def connect(publisher, *, read_only, **kwargs):
        conn = original(publisher, read_only=read_only, **kwargs)
        conn.set_trace_callback(log.append)
        return conn

    monkeypatch.setattr(plex_db.LocalPlexDb, "_connect", connect)
    return log


def _check_servers(item: PlexItem) -> list[tuple[str, tuple[str, ...]]]:
    """The drifted items Check servers reads back on the item's server, with the files it lists."""
    drifts, warnings = reconcile.find_drift(registry=item.registry, store=item.store)
    assert warnings == []
    return [(drift.item_id, drift.files) for drift in drifts]


class TestKeepPlexsPerType:
    @staticmethod
    def _expect(item: PlexItem, setting: str) -> None:
        if setting == "keep_plex":
            assert item.served() == [PLEX_INTRO, SHOWN_CREDITS]
            assert item.recorded() == [SHOWN_CREDITS] and item.kept() == {"intro"}
        else:
            assert item.served() == [SHOWN_INTRO, SHOWN_CREDITS]
            assert item.recorded() == [SHOWN_INTRO, SHOWN_CREDITS] and item.kept() == set()

    @pytest.mark.parametrize("setting", ["keep_plex", "restore"])
    def test_kept_after_plex_restarted_during_a_job_and_skipped_the_file(self, plex_item, monkeypatch, setting):
        # The SKIPPED row clears the file's basis, so the next run goes straight to the write.
        item = _published_then_replaced(plex_item, setting)
        first = item.run("1080p")
        _plex_restarting(item, monkeypatch)
        assert _outcomes(item.run("1080p")) == ["skipped"]
        _plex_back(item, monkeypatch)
        last = item.run("1080p")
        self._expect(item, setting)
        if setting == "keep_plex":
            assert [o.publisher_rows[0]["message"] for o in (first, last)] == ["Keeping Plex's intro"] * 2
            assert _outcomes(first, last) == ["up_to_date", "up_to_date"] and item.commits == 1
        else:
            assert _outcomes(first, last) == ["published", "up_to_date"] and item.commits == 2

    @pytest.mark.parametrize("setting", ["keep_plex", "restore"])
    def test_kept_after_a_failed_write_while_plex_filled_in_its_own_intro(self, plex_item, monkeypatch, setting):
        # A rescan wiped the item, the write failed (Plex busy), then Plex's own detection ran.
        item = plex_item(versions=("1080p",))
        item.cfg.markers["plex"]["on_plex_redetect"] = setting
        item.chapters[item.paths["1080p"]] = chapters(intro=INTRO_X, credits=CREDITS_AT)
        item.run("1080p")
        item._sql(("DELETE FROM taggings WHERE metadata_item_id=7",))
        real_database = plex_db.LocalPlexDb._database

        def busy(publisher, *, read_only, deadline):
            if not read_only:
                raise PublishError("Plex is busy", state=Capability.UNREACHABLE)
            return real_database(publisher, read_only=read_only, deadline=deadline)

        with patch.object(plex_db.LocalPlexDb, "_database", busy):
            assert _outcomes(item.run("1080p")) == ["failed"]
        _native_intro(item)
        out = item.run("1080p")
        self._expect(item, setting)
        assert _outcomes(out) == ["published"]  # the wiped credits come back either way
        expected = "1 marker(s); keeping Plex's intro" if setting == "keep_plex" else "2 marker(s)"
        assert out.publisher_rows[0]["message"] == expected

    @pytest.mark.parametrize("setting", ["keep_plex", "restore"])
    def test_kept_after_a_plex_pass_waiting_row(self, plex_item, setting):
        item = _published_then_replaced(plex_item, setting)
        item.server.get_server_status.return_value = {"plex_pass": None, "version": PLEX_VERSION}
        assert _outcomes(item.run("1080p")) == ["waiting"]
        item.server.get_server_status.return_value = {"plex_pass": True, "version": PLEX_VERSION}
        item.run("1080p")
        self._expect(item, setting)

    @pytest.mark.parametrize("setting", ["keep_plex", "restore"])
    def test_forced_run_and_re_detect_respect_the_setting(self, plex_item, setting):
        # The Inspector's Re-detect is a forced single-file run.
        item = _published_then_replaced(plex_item, setting)
        out = item.run("1080p", force=True)
        self._expect(item, setting)
        assert item.run("1080p", force=True).publisher_rows[0]["message"] == (
            "Keeping Plex's intro" if setting == "keep_plex" else "Up to date"
        )
        assert _outcomes(out) == (["up_to_date"] if setting == "keep_plex" else ["published"])

    @pytest.mark.parametrize("setting", ["keep_plex", "restore"])
    def test_a_version_holding_a_type_alone_respects_the_setting(self, plex_item, setting):
        # 2160p has no credits chapter, so the credits are 1080p's alone; the read-back and the setting
        # apply to the item all the same.
        item = plex_item(versions=("1080p", "2160p"))
        item.cfg.markers["plex"]["on_plex_redetect"] = setting
        item.chapters[item.paths["1080p"]] = chapters(intro=INTRO_X, credits=CREDITS_AT)
        item.chapters[item.paths["2160p"]] = chapters(intro=INTRO_X)
        outs = [item.run("1080p"), item.run("2160p"), item.run("1080p")]
        assert _outcomes(*outs) == ["published", "up_to_date", "up_to_date"]
        assert item.served() == [SHOWN_INTRO, SHOWN_CREDITS]
        _native_intro(item)
        o2160, o1080 = item.run("2160p"), item.run("1080p")
        self._expect(item, setting)
        if setting == "keep_plex":
            assert o1080.publisher_rows[0]["message"] == "Keeping Plex's intro"
        else:
            assert _outcomes(o2160, o1080) == ["published", "up_to_date"]

    @pytest.mark.parametrize("setting", ["keep_plex", "restore"])
    def test_a_sibling_versions_publish_doesnt_undo_the_setting(self, plex_item, setting):
        item = _published_then_replaced(plex_item, setting, versions=("1080p", "2160p"))
        item.run("1080p")  # the item record changes (kept, or restored): 2160p's basis no longer matches
        item.run("2160p")
        item.run("1080p", force=True)
        self._expect(item, setting)

    def test_mixed_replaced_and_wiped_restores_the_wiped_type(self, plex_item):
        # Plex's intro replaced ours and a rescan dropped the credits rows.
        item = _published_then_replaced(plex_item, "keep_plex")
        item._sql(("DELETE FROM taggings WHERE metadata_item_id=7 AND text='credits'",))
        outs = [item.run("1080p") for _ in range(3)]
        assert _outcomes(*outs) == ["published", "up_to_date", "up_to_date"]
        assert outs[0].publisher_rows[0]["message"] == "1 marker(s); keeping Plex's intro"
        assert item.served() == [PLEX_INTRO, SHOWN_CREDITS] and item.kept() == {"intro"}
        assert item.commits == 2

    def test_switching_to_restore_puts_ours_back_on_the_next_run(self, plex_item):
        item = _published_then_replaced(plex_item, "keep_plex")
        item.run("1080p")
        assert item.kept() == {"intro"}
        item.cfg.markers["plex"]["on_plex_redetect"] = "restore"
        out = item.run("1080p")
        assert _outcomes(out) == ["published"] and out.publisher_rows[0]["message"] == "2 marker(s)"
        assert item.served() == [SHOWN_INTRO, SHOWN_CREDITS] and item.kept() == set()

    def test_kept_ends_when_plexs_own_rows_go_away(self, plex_item):
        item = _published_then_replaced(plex_item, "keep_plex")
        item.run("1080p")
        item._sql(("DELETE FROM taggings WHERE metadata_item_id=7 AND text='intro'",))  # Plex dropped its intro
        out = item.run("1080p")
        assert _outcomes(out) == ["published"]
        assert item.served() == [SHOWN_INTRO, SHOWN_CREDITS] and item.kept() == set()
        assert item.recorded() == [SHOWN_INTRO, SHOWN_CREDITS]

    def test_kept_ends_when_plexs_rows_go_away_with_nothing_else_of_ours_there(self, plex_item):
        # The intro was the only marker: the item record holds nothing of ours, only the kept type.
        item = plex_item(versions=("1080p",))
        item.cfg.markers["plex"]["on_plex_redetect"] = "keep_plex"
        item.chapters[item.paths["1080p"]] = chapters(intro=INTRO_X)
        item.run("1080p")
        _native_intro(item)
        assert item.run("1080p").publisher_rows[0]["message"] == "Keeping Plex's intro"
        assert (item.recorded(), item.kept()) == ([], {"intro"})
        item._sql(("DELETE FROM taggings WHERE metadata_item_id=7 AND text='intro'",))
        out = item.run("1080p")
        assert _outcomes(out) == ["published"]
        assert item.served() == [SHOWN_INTRO] and item.kept() == set()

    @pytest.mark.parametrize("setting", ["keep_plex", "restore"])
    def test_plexs_own_rows_on_a_first_publish_follow_the_setting(self, plex_item, setting):
        # Nothing of ours is recorded for the intro, so Plex's intro can't be told from one we lost track of (a
        # markers.db reset, a re-added server): "Keep Plex's" keeps it.
        item = plex_item(versions=("1080p",))
        item.cfg.markers["plex"]["on_plex_redetect"] = setting
        _native_intro(item)
        item.chapters[item.paths["1080p"]] = chapters(intro=INTRO_X, credits=CREDITS_AT)
        out = item.run("1080p")
        assert _outcomes(out) == ["published"]
        self._expect(item, setting)
        assert out.publisher_rows[0]["message"] == (
            "1 marker(s); keeping Plex's intro" if setting == "keep_plex" else "2 marker(s)"
        )

    def test_rows_that_already_show_our_decision_on_a_first_publish_are_ours(self, plex_item):
        item = plex_item(versions=("1080p",))
        item.cfg.markers["plex"]["on_plex_redetect"] = "keep_plex"
        _native_intro(item, *INTRO_X)
        item.chapters[item.paths["1080p"]] = chapters(intro=INTRO_X, credits=CREDITS_AT)
        assert _outcomes(item.run("1080p")) == ["published"]
        assert item.served() == item.recorded() == [SHOWN_INTRO, SHOWN_CREDITS] and item.kept() == set()

    def test_a_kept_type_plex_dropped_is_released_while_the_versions_disagree(self, plex_item):
        # Nothing of ours was recorded and the versions disagreed, so write returned before
        # reading Plex's rows and carried the kept intro forward.
        item = plex_item(versions=("1080p", "2160p"))
        item.cfg.markers["plex"]["on_plex_redetect"] = "keep_plex"
        for version in ("1080p", "2160p"):
            item.chapters[item.paths[version]] = chapters(intro=INTRO_X)
        for version in ("1080p", "2160p", "1080p"):
            item.run(version)
        _native_intro(item)
        assert item.run("2160p").publisher_rows[0]["message"] == "Keeping Plex's intro"
        item._sql(("DELETE FROM taggings WHERE metadata_item_id=7 AND text='intro'",))  # Plex dropped its intro
        item.chapters[item.paths["2160p"]] = chapters(intro=INTRO_Y)
        item.touch("2160p", 77)

        outs = [item.run("2160p"), item.run("1080p"), item.run("1080p")]

        # Plex's intro is gone and nothing is kept: the first version's intro (1080p's) is written back.
        assert _outcomes(*outs) == ["published", "up_to_date", "up_to_date"]
        assert item.served() == item.recorded() == [SHOWN_INTRO] and item.kept() == set()

    def test_plex_filling_a_type_we_removed_ourselves_is_kept(self, plex_item):
        # Our intro went when no version held it any more, then Plex's own detection filled
        # the gap; the next version to hold an intro mustn't delete Plex's.
        item = plex_item(versions=("1080p", "2160p"))
        item.cfg.markers["plex"]["on_plex_redetect"] = "keep_plex"
        for version in ("1080p", "2160p"):
            item.chapters[item.paths[version]] = chapters(intro=INTRO_X, credits=CREDITS_AT)
        for version in ("1080p", "2160p", "1080p"):
            item.run(version)
        for version, ns in (("1080p", 76), ("2160p", 77)):
            # New cuts of another length without an intro chapter (a same-length cut would carry the intro over).
            item.chapters[item.paths[version]] = chapters(credits=CREDITS_AT)
            item.durations[item.paths[version]] = NEW_CUT
            item.touch(version, ns)
        new_credits = ("credits", CREDITS_AT, NEW_CUT)
        assert _outcomes(item.run("1080p"), item.run("2160p")) == ["published", "up_to_date"]
        assert item.served() == [new_credits]
        _native_intro(item)
        item.run("1080p")
        item.chapters[item.paths["2160p"]] = chapters(intro=INTRO_X, credits=CREDITS_AT)
        item.touch("2160p", 99)

        out = item.run("2160p")

        assert item.served() == [PLEX_INTRO, new_credits] and item.kept() == {"intro"}
        assert (_outcomes(out), out.publisher_rows[0]["message"]) == (["up_to_date"], "Keeping Plex's intro")

    @pytest.mark.parametrize("setting", ["keep_plex", "restore"])
    def test_kept_is_found_again_after_markers_db_is_reset(self, plex_item, tmp_path, setting):
        # A reset markers.db (or a re-added server, or a new Plex item id) forgets the kept
        # intro; Plex's intro still differs from our decision, so it is kept again rather than deleted.
        item = _published_then_replaced(plex_item, setting)
        item.run("1080p")
        item.store.close()
        item.store = MarkerStore(str(tmp_path / "fresh-markers.db"))
        item.run("1080p")
        self._expect(item, setting)

    def test_our_own_new_rows_arent_taken_for_plexs_when_their_record_was_lost(self, plex_item, monkeypatch):
        # Plex committed our new intro but recording it failed; the rows equal what the next
        # run would write, so they are ours.
        item = plex_item(versions=("1080p",))
        item.cfg.markers["plex"]["on_plex_redetect"] = "keep_plex"
        item.chapters[item.paths["1080p"]] = chapters(intro=INTRO_X, credits=CREDITS_AT)
        item.run("1080p")
        real = MarkerStore.set_item_publish_state
        failures = []

        def fails_once(store, server_id, item_id, markers, status, **kwargs):
            if status == "written" and not failures:
                failures.append(item_id)
                raise sqlite3.OperationalError("disk I/O error")
            return real(store, server_id, item_id, markers, status, **kwargs)

        monkeypatch.setattr(MarkerStore, "set_item_publish_state", fails_once)
        item.chapters[item.paths["1080p"]] = chapters(intro=INTRO_Y, credits=CREDITS_AT)
        item.touch("1080p", 55)
        with contextlib.suppress(sqlite3.OperationalError):
            item.run("1080p")
        assert failures and item.served()[0] == ("intro", *INTRO_Y) and item.recorded()[0] == SHOWN_INTRO

        out = item.run("1080p")

        assert (_outcomes(out), out.publisher_rows[0]["message"]) == (["up_to_date"], "Up to date")
        assert item.served() == item.recorded() == [("intro", *INTRO_Y), SHOWN_CREDITS] and item.kept() == set()

    def test_an_item_whose_types_are_all_kept_isnt_read_back_as_a_second_opinion(self, plex_item):
        # A forced run reads server markers only for items this app never published to.
        item = plex_item(versions=("1080p",))
        item.cfg.markers["plex"]["on_plex_redetect"] = "keep_plex"
        item.chapters[item.paths["1080p"]] = chapters(intro=INTRO_X)
        item.run("1080p")
        _native_intro(item)
        item.run("1080p")
        assert (item.recorded(), item.kept()) == ([], {"intro"})
        rec = item.store.get_file(item.paths["1080p"])

        def plex_evidence():
            return [r for r in item.store.evidence_rows(rec.id) if r.origin == "plex-1"]

        evidence = plex_evidence()
        before = item.server.get_markers.call_count
        item.run("1080p", force=True)
        # Nothing Plex shows on the item became evidence. The one read allowed is the check of which types Plex keeps
        # its own of, which a type left undecided under Keep Plex's makes on every run and never
        # stores.
        assert plex_evidence() == evidence
        assert item.server.get_markers.call_count - before == 1

    @pytest.mark.parametrize("trigger", ["switched-to-use-ours", "plex-dropped-its-rows"])
    def test_a_kept_only_item_with_nothing_decided_any_more_leaves_check_servers_after_one_run(
        self, plex_item, monkeypatch, trigger
    ):
        # The record kept its kept type, so every Check servers run listed the file again.
        item = plex_item(versions=("1080p",))
        path = item.paths["1080p"]
        item.cfg.markers["plex"]["on_plex_redetect"] = "keep_plex"
        item.chapters[path] = chapters(intro=INTRO_X)
        item.run("1080p")
        _native_intro(item)
        item.run("1080p")
        assert (item.recorded(), item.kept()) == ([], {"intro"})
        statements = _plex_statements(monkeypatch)
        item.chapters[path] = chapters()  # re-cut without its intro chapter: nothing decided any more
        item.durations[path] = NEW_CUT  # another length: nothing carries over
        item.touch("1080p", 9)
        item.run("1080p")
        assert item.kept() == {"intro"} and item.served() == [PLEX_INTRO]  # Plex's own intro, still kept
        if trigger == "switched-to-use-ours":
            item.cfg.markers["plex"]["on_plex_redetect"] = "restore"
        else:
            item._sql(("DELETE FROM taggings WHERE metadata_item_id=7 AND text='intro'",))

        assert _check_servers(item) == [("7", (path,))]
        out = item.run("1080p")
        assert _check_servers(item) == []

        assert out.publisher_rows[0]["status"] == "markers_up_to_date"
        assert (item.recorded(), item.kept()) == ([], set())
        assert _writes(statements) == [] and item.commits == 1
        assert item.served() == ([PLEX_INTRO] if trigger == "switched-to-use-ours" else [])

    @pytest.mark.parametrize("trigger", ["switched-to-use-ours", "plex-dropped-its-rows"])
    def test_a_type_left_to_plexs_own_marker_is_read_back_and_run_again_once_ours_could_show(
        self, plex_item, monkeypatch, trigger
    ):
        # A type every server keeps its own of is never decided, so
        # nothing of ours is on the item. Check servers still reads Plex's marker back and runs the file once Plex
        # lost it or the server uses ours, as it did when the type was decided and kept.
        item = plex_item(versions=("1080p",))
        path = item.paths["1080p"]
        item.cfg.markers["plex"]["on_plex_redetect"] = "keep_plex"
        _native_credits(item)
        text, detectors = _credit_text()
        statements = _plex_statements(monkeypatch)

        out = item.run("1080p", detectors=detectors)

        assert text.call_count == 0
        assert (out.publisher_rows[0]["status"], out.publisher_rows[0]["message"]) == (
            "markers_up_to_date",
            "Keeping Plex's credits",
        )
        assert _writes(statements) == [] and item.commits == 0
        assert (item.recorded(), item.kept(), item.served()) == ([], set(), [PLEX_CREDITS])
        assert _check_servers(item) == []  # Plex still shows its own credits
        if trigger == "switched-to-use-ours":
            item.cfg.markers["plex"]["on_plex_redetect"] = "restore"
        else:
            item._sql(("DELETE FROM taggings WHERE metadata_item_id=7 AND text='credits'",))
            item.server.get_markers.return_value = []

        assert _check_servers(item) == [("7", (path,))]
        item.run("1080p", detectors=detectors)
        assert _check_servers(item) == []

        assert text.call_count == 1
        assert item.recorded() == item.served() == [TEXT_CREDITS_SHOWN] and item.commits == 1

    @pytest.mark.parametrize("order", [("1080p", "2160p"), ("2160p", "1080p")], ids=["1080p-first", "2160p-first"])
    def test_a_plex_item_with_two_versions_is_read_as_before_in_either_order(self, plex_item, order):
        # An item with several versions is read as before whichever version runs first (three review findings in a
        # row when a version left undecided kept the others waiting).
        item = plex_item(versions=("1080p", "2160p"))
        item.cfg.markers["plex"]["on_plex_redetect"] = "keep_plex"
        _native_credits(item)
        item.server.get_part_durations.return_value = [DUR, DUR]
        for path in item.paths.values():
            item.chapters[path] = chapters(intro=INTRO_X)
        text, detectors = _credit_text()

        outs = [item.run(version, detectors=detectors) for version in (*order, order[0])]

        assert [call.args[0].canonical_path for call in text.call_args_list] == [item.paths[v] for v in order]
        assert _outcomes(*outs) == ["published", "up_to_date", "up_to_date"]
        assert outs[2].publisher_rows[0]["message"] == "Keeping Plex's credits"
        assert item.served() == [SHOWN_INTRO, PLEX_CREDITS] and item.kept() == {"credits"}

    def test_a_kept_status_stored_on_a_two_version_item_is_read_again(self, plex_item):
        # An earlier build could leave a version of a multi-version item kept; its next run reads it as before.
        item = plex_item(versions=("1080p", "2160p"))
        path = item.paths["1080p"]
        item.cfg.markers["plex"]["on_plex_redetect"] = "keep_plex"
        _native_credits(item)
        item.server.get_part_durations.return_value = [DUR, DUR]
        st = os.stat(path)
        rec = item.store.upsert_file(
            FileIdentity(path, st.st_size, st.st_mtime_ns), duration_ms=DUR, season_key=None, is_movie=False
        )
        kept = TypeDecision(MarkerType.CREDITS, DecisionStatus.DISABLED, (), None, kept_own_reason(["Plex"]))
        item.store.save_decisions(rec.id, {MarkerType.CREDITS: kept}, settings_fingerprint="x")
        text, detectors = _credit_text()

        item.run("1080p", detectors=detectors)

        assert text.call_count == 1
        assert item.store.get_decisions(rec.id)[MarkerType.CREDITS].status is DecisionStatus.DECIDED

    def test_an_item_with_nothing_of_ours_isnt_listed_for_versions_forever(self, plex_item):
        # An item row with nothing of ours and nothing kept keeps the version files of its last
        # write, and a write with nothing to send never reads the item, so a version added since read as "versions
        # changed" on every Check servers run. Such a row has no versions to agree on and isn't compared.
        item = plex_item(versions=("1080p", "2160p"), in_item=("1080p",))
        first = item.paths["1080p"]
        item.cfg.markers["plex"]["on_plex_redetect"] = "keep_plex"
        _native_credits(item)
        text, detectors = _credit_text()
        item.chapters[first] = chapters(intro=INTRO_X)
        item.run("1080p", detectors=detectors)  # our intro written, Plex's credits left to it
        item.chapters[first] = chapters()  # re-cut without its intro chapter: ours goes, the versions stay recorded
        item.durations[first] = NEW_CUT  # another length: nothing carries over
        item.touch("1080p", 9)
        item.run("1080p", detectors=detectors)
        assert (item.recorded(), item.kept(), item.served()) == ([], set(), [PLEX_CREDITS])
        assert text.call_count == 0

        item.add_part("2160p")  # a version added since

        assert _check_servers(item) == []

    def test_a_deleted_version_left_to_plex_doesnt_list_its_item_forever(self, plex_item):
        # The kept status of a file gone from disk says nothing about the item now.
        item = plex_item(versions=("1080p", "2160p"), in_item=("1080p",))
        item.cfg.markers["plex"]["on_plex_redetect"] = "keep_plex"
        _native_credits(item)
        text, detectors = _credit_text()
        item.run("1080p", detectors=detectors)
        item.add_part("2160p")
        item.delete_part("1080p")
        item._sql(("DELETE FROM taggings WHERE metadata_item_id=7 AND text='credits'",))
        item.server.get_markers.return_value = []

        assert _check_servers(item) == []

    def test_kept_types_keep_the_parts_own_key(self, plex_item):
        # Plex rebuilds its rows from the part's pv: keys when it re-detects: a kept type's key isn't ours to change.
        item = _published_then_replaced(plex_item, "keep_plex")
        plex_own = json.dumps(
            {
                "MediaPartMarkersArray": {
                    "attributeName": "intros",
                    "version": plex_db.INTRO_JSON_VERSION,
                    "MediaPartMarker": [{"startTimeOffset": 60_000, "endTimeOffset": 90_000}],
                }
            }
        )
        item._sql(("UPDATE media_parts SET extra_data=? WHERE id=1", (json.dumps({"pv:intros": plex_own}),)))
        item.run("1080p")
        assert item.part_types() == {os.path.basename(item.paths["1080p"]): ["pv:credits", "pv:intros"]}
        (extra,) = _rows(item.db, "SELECT extra_data FROM media_parts WHERE id=1")[0]
        assert json.loads(extra)["pv:intros"] == plex_own


# --- Emby through the real pipeline and EmbyMarkerPublisher (the plugin modelled by FakeEmby) ---

EMBY_OWN_INTRO = [("IntroStart", 600_000_000, "Intro"), ("IntroEnd", 900_000_000, "Intro End")]
SHOWN_EMBY_BOTH = [("IntroStart", INTRO.start_ms), ("IntroEnd", INTRO.end_ms), ("CreditsStart", CREDITS.start_ms)]
# Credits followed by a scene: a "Credits" chapter 30 s before the end.
CHAPTERS_EARLY_CREDITS = (
    Chapter(0, 126_771, "Chapter 1"),
    Chapter(126_771, 157_068, "Intro"),
    Chapter(157_068, 1_250_000, "Chapter 2"),
    Chapter(1_250_000, 1_290_000, "Credits"),
    Chapter(1_290_000, None, "Stinger"),
)


@pytest.fixture
def emby_run(emby, tmp_path):
    emby.server.resolve_remote_path_to_item_id.return_value = emby.item_id
    emby.server.get_external_ids.return_value = None
    emby.server.get_plugin_names.return_value = []
    reg = FakeRegistry({emby.cfg.id: emby.cfg}, servers_by_id={emby.cfg.id: emby.server})
    store = MarkerStore(str(tmp_path / "markers.db"))
    item = ProcessableItem(canonical_path=emby.path, server_id=emby.cfg.id)
    publisher_class = type(_publisher(emby))

    def run(*, force=False, chapters=CHAPTERS_BOTH, settings_raw=NO_ONLINE):
        with (
            patch.object(pipeline, "probe_media", return_value=MediaProbe(DUR, chapters)),
            patch.object(publisher_class, "capability", return_value=CapabilityReport(Capability.READY, "ok")),
        ):
            return pipeline.check_item(item, ctx=_ctx(store, reg, settings_raw=settings_raw, force=force))

    def kept():
        row = store.get_item_publish_state(emby.cfg.id, emby.item_id)
        return None if row is None else {t.value for t in row.kept_types}

    run.kept = kept
    yield run
    store.close()


def _row_of(out) -> tuple[str, str]:
    return out.publisher_rows[0]["status"], out.publisher_rows[0]["message"]


class TestEmbyThroughThePipeline:
    def test_markers_emby_lost_are_written_again(self, emby, emby_run):
        assert _row_of(emby_run()) == ("markers_written", "2 marker(s)")
        emby.server.put_emby_markers.reset_mock()
        assert _row_of(emby_run()) == ("markers_up_to_date", "Up to date")
        emby.server.put_emby_markers.assert_not_called()

        emby.fake.rows = [r for r in emby.fake.rows if r[0] == "Chapter"]  # a refresh dropped every marker row
        assert _row_of(emby_run()) == ("markers_written", "2 marker(s)")
        assert emby.shown() == SHOWN_EMBY_BOTH and emby.server.put_emby_markers.call_count == 1

    def test_forced_run_is_written_only_when_it_restores_something(self, emby, emby_run):
        emby_run()
        emby.server.put_emby_markers.reset_mock()
        assert emby_run(force=True).outcome_key == "markers_up_to_date"
        emby.server.put_emby_markers.assert_not_called()
        emby.fake.rows = [r for r in emby.fake.rows if r[0] != "CreditsStart"]
        assert emby_run(force=True).outcome_key == "markers_published"
        assert emby.shown() == SHOWN_EMBY_BOTH and emby.server.put_emby_markers.call_count == 1

    def test_a_replaced_file_with_the_same_markers_sends_the_new_file_size(self, emby, emby_run):
        emby_run()
        assert emby.server.put_emby_markers.call_args.kwargs["file_size"] == 100
        with open(emby.path, "wb") as fh:
            fh.write(b"y" * 250)
        os.utime(emby.path, ns=(9, 9))
        emby.server.put_emby_markers.reset_mock()
        assert _row_of(emby_run()) == ("markers_written", "2 marker(s)")
        assert emby.server.put_emby_markers.call_args.kwargs["file_size"] == 250
        emby.server.put_emby_markers.reset_mock()
        assert emby_run(force=True).outcome_key == "markers_up_to_date"
        emby.server.put_emby_markers.assert_not_called()

    def test_credits_that_end_before_the_file_are_sent_and_the_row_says_emby_skips_to_the_end(self, emby, emby_run):
        first, second = emby_run(chapters=CHAPTERS_EARLY_CREDITS), emby_run(chapters=CHAPTERS_EARLY_CREDITS)
        assert _row_of(first) == ("markers_written", "2 marker(s); Emby skips to the end of the file")
        assert _row_of(second) == ("markers_up_to_date", "Up to date; Emby skips to the end of the file")
        assert emby.shown()[-1] == ("CreditsStart", 1_250_000)

    @pytest.mark.parametrize(
        ("setting", "row", "kept"),
        [
            ("restore", ("markers_written", "2 marker(s)"), set()),
            ("keep_emby", ("markers_up_to_date", "Keeping Emby's intro"), {"intro"}),
        ],
    )
    def test_emby_own_intro_replacing_ours_follows_the_setting(self, emby, emby_run, setting, row, kept):
        emby.cfg.markers["emby"] = {"on_emby_redetect": setting}
        emby_run()
        emby.fake.rows = [r for r in emby.fake.rows if r[0] not in ("IntroStart", "IntroEnd")] + EMBY_OWN_INTRO
        outs = [emby_run(), emby_run()]
        assert _row_of(outs[0]) == row
        assert _row_of(outs[1])[1] == ("Up to date" if setting == "restore" else "Keeping Emby's intro")
        assert emby_run.kept() == kept
        own_intro_shown = ("IntroStart", 60_000) in emby.shown()
        assert own_intro_shown is (setting == "keep_emby")

    def test_keep_emby_on_a_first_publish_then_emby_drops_its_intro(self, emby, emby_run):
        emby.cfg.markers["emby"] = {"on_emby_redetect": "keep_emby"}
        emby.fake.rows += EMBY_OWN_INTRO
        assert _row_of(emby_run()) == ("markers_written", "1 marker(s); keeping Emby's intro")
        assert emby_run.kept() == {"intro"}
        emby.fake.rows = [r for r in emby.fake.rows if r not in EMBY_OWN_INTRO]
        assert _row_of(emby_run()) == ("markers_written", "2 marker(s)")
        assert emby.shown() == SHOWN_EMBY_BOTH and emby_run.kept() == set()

    def test_a_first_publish_that_keeps_every_type_is_up_to_date_and_clears_nothing(self, emby, emby_run):
        emby.cfg.markers["emby"] = {"on_emby_redetect": "keep_emby"}
        emby.fake.rows += [*EMBY_OWN_INTRO, ("CreditsStart", 11_000_000_000, "Credits")]
        assert _row_of(emby_run()) == ("markers_up_to_date", "Keeping Emby's intro and credits")
        assert emby_run.kept() == {"intro", "credits"}
        assert _row_of(emby_run()) == ("markers_up_to_date", "Keeping Emby's intro and credits")

    def test_ours_written_back_for_a_kept_intro_stop_being_reported_as_embys(self, emby, emby_run, tmp_path):
        emby.cfg.markers["emby"] = {"on_emby_redetect": "keep_emby"}
        emby.fake.rows += EMBY_OWN_INTRO
        emby_run()
        assert emby_run.kept() == {"intro"}
        # "Replace all metadata" deletes every marker row; the plugin's healer writes back what it stores.
        from tests.markers.test_emby_publisher import _rows_for

        emby.fake.rows = [("Chapter", 0, "Chapter 1"), *_rows_for(emby.fake.stored)]
        emby.server.put_emby_markers.reset_mock()
        first, second = emby_run(), emby_run()
        assert _row_of(first)[1] == _row_of(second)[1] == "Up to date"
        assert emby_run.kept() == set() and emby.shown() == SHOWN_EMBY_BOTH
        emby.server.put_emby_markers.assert_not_called()

    def test_switching_to_use_ours_replaces_the_kept_intro(self, emby, emby_run):
        emby.cfg.markers["emby"] = {"on_emby_redetect": "keep_emby"}
        emby.fake.rows += EMBY_OWN_INTRO
        emby_run()
        emby.cfg.markers["emby"] = {"on_emby_redetect": "restore"}
        assert _row_of(emby_run()) == ("markers_written", "2 marker(s)")
        assert emby.shown() == SHOWN_EMBY_BOTH and emby_run.kept() == set()

    def test_a_kept_only_item_with_nothing_decided_any_more_clears_the_plugin_store(self, emby, emby_run):
        # The plugin still stores our intro under Keep Emby's; left there, it would show once Emby's intro is gone.
        emby.cfg.markers["emby"] = {"on_emby_redetect": "keep_emby"}
        emby.fake.rows += EMBY_OWN_INTRO
        intro_only = (Chapter(0, 126_771, "Chapter 1"), Chapter(126_771, 157_068, "Intro"), Chapter(157_068, None, "B"))
        emby_run(chapters=intro_only)
        assert emby_run.kept() == {"intro"} and emby.fake.stored is not None
        off = {**NO_ONLINE, "detect": {"intro": False, "credits": False}}
        out = emby_run(chapters=intro_only, settings_raw=off)
        assert out.publisher_rows[0]["status"] == "markers_written"
        emby.server.delete_emby_markers.assert_called_once_with(emby.item_id)
        assert emby.fake.stored is None and emby_run.kept() == set()
        assert emby.fake.markers_shown() == [("IntroStart", 60_000), ("IntroEnd", 90_000)]  # Emby's own stay


# --- Emby versions: each version is its own item with its own chapters, and Emby plays each with its own ---


class EmbyVersions:
    """Two versions of one episode on Emby (items ``a`` and ``b``, 2160p listed first on both) through the real pipeline
    and publisher."""

    def __init__(self, tmp_path, monkeypatch):
        from media_preview_generator.markers.publishers.emby import EmbyMarkerPublisher
        from tests.markers.test_emby_publisher import FakeEmbyItems

        folder = tmp_path / "media" / "Show (2020) {tvdb-1}" / "Season 01"
        folder.mkdir(parents=True)
        self.paths = {}
        for version, size in (("2160p", 250), ("1080p", 100)):
            path = folder / f"Show (2020) - S01E01 - {version}.mkv"
            path.write_bytes(b"x" * size)
            self.paths[version] = str(path)
        self.items = {"1080p": "a", "2160p": "b"}
        self.fake = FakeEmbyItems({"b": self.paths["2160p"], "a": self.paths["1080p"]})
        server = self.fake.server
        by_path = {path: self.items[version] for version, path in self.paths.items()}
        server.resolve_remote_path_to_item_id.side_effect = lambda path, *, library_ids: by_path.get(path)
        server.get_external_ids.return_value = None
        server.get_plugin_names.return_value = []
        self.cfg = _config("emby-1", ServerType.EMBY, str(tmp_path / "media"))
        self.registry = FakeRegistry({"emby-1": self.cfg}, servers_by_id={"emby-1": server})
        self.store = MarkerStore(str(tmp_path / "markers.db"))
        self.chapters: dict[str, tuple[Chapter, ...]] = {}
        monkeypatch.setattr(
            pipeline, "probe_media", lambda path, *, ffprobe: MediaProbe(DUR, self.chapters.get(path, ()))
        )
        monkeypatch.setattr(EmbyMarkerPublisher, "capability", lambda self: CapabilityReport(Capability.READY, "ok"))

    def run(self, version: str, *, force: bool = False):
        item = ProcessableItem(canonical_path=self.paths[version], server_id="emby-1")
        return pipeline.check_item(item, ctx=_ctx(self.store, self.registry, settings_raw=NO_ONLINE, force=force))

    def shown(self, version: str) -> list[tuple[str, int]]:
        return self.fake.items[self.items[version]].markers_shown()

    def posts(self) -> list[tuple[str, int | None]]:
        return [(c.args[0], c.kwargs["file_size"]) for c in self.fake.server.put_emby_markers.call_args_list]


@pytest.fixture
def emby_versions(tmp_path, monkeypatch):
    item = EmbyVersions(tmp_path, monkeypatch)
    yield item
    item.store.close()


EMBY_BOTH = [("IntroStart", INTRO_X[0]), ("IntroEnd", INTRO_X[1]), ("CreditsStart", CREDITS_AT)]


class TestEmbyVersions:
    def test_each_version_publishes_its_own_markers_on_its_own_item(self, emby_versions):
        item = emby_versions
        item.chapters[item.paths["1080p"]] = chapters(intro=INTRO_X, credits=CREDITS_AT)
        item.chapters[item.paths["2160p"]] = chapters(intro=INTRO_X, credits=CREDITS_AT - 19_000)
        first = item.run("1080p")  # 2160p was never decided: it doesn't hold 1080p back
        assert _outcomes(first) == ["published"] and first.publisher_rows[0]["message"] == "2 marker(s)"
        assert item.shown("1080p") == EMBY_BOTH and item.shown("2160p") == []
        assert _outcomes(item.run("2160p")) == ["published"]
        assert item.shown("2160p") == [*EMBY_BOTH[:2], ("CreditsStart", CREDITS_AT - 19_000)]
        assert item.shown("1080p") == EMBY_BOTH
        assert item.posts() == [("a", 100), ("b", 250)]  # each item with its own file's size
        assert item.store.get_item_publish_state("emby-1", "a").item_files is None
        assert _outcomes(item.run("1080p"), item.run("2160p"), item.run("1080p", force=True)) == ["up_to_date"] * 3
        assert len(item.posts()) == 2

    def test_a_version_re_decided_leaves_the_other_versions_item_alone(self, emby_versions):
        item = emby_versions
        for version in ("1080p", "2160p"):
            item.chapters[item.paths[version]] = chapters(intro=INTRO_X, credits=CREDITS_AT)
        item.run("1080p"), item.run("2160p")
        assert item.shown("1080p") == item.shown("2160p") == EMBY_BOTH
        item.chapters[item.paths["2160p"]] = chapters(intro=INTRO_X, credits=CREDITS_AT - 19_000)
        os.utime(item.paths["2160p"], ns=(5, 5))  # a new cut of 2160p
        assert _outcomes(item.run("2160p"), item.run("1080p")) == ["published", "up_to_date"]
        assert item.shown("2160p")[-1] == ("CreditsStart", CREDITS_AT - 19_000)
        assert item.shown("1080p") == EMBY_BOTH
        assert [post[0] for post in item.posts()] == ["a", "b", "b"]


# --- Settings v17: season audio's guards change its answers; the decide-again job takes a lost intro off Plex ---

LOGO_INTRO = Candidate(T.INTRO, 0, 9_400, Source.SEASON_AUDIO, confidence=1.0, origin="4/4")  # the A&E ident
TITLE_HINT = Candidate(T.INTRO, 70_000, 82_000, Source.SEASON_AUDIO_PREVIOUS, confidence=1.0, origin="4/4")
PLEX_OWN_CREDITS = ("credits", 1_282_000, 1_300_000)  # served from Plex's own row at 1_280_000-1_302_000


def _season_audio(version: int, *candidates: Candidate) -> pipeline.LocalDetectorSpec:
    """Season audio as the pipeline registers it, at ``version``, answering ``candidates``."""
    return pipeline.LocalDetectorSpec(
        Source.SEASON_AUDIO,
        frozenset({T.INTRO}),
        MagicMock(return_value=list(candidates)),
        stores=frozenset({Source.SEASON_AUDIO, Source.SEASON_AUDIO_PREVIOUS}),
        version=version,
    )


class TestSeasonAudioAnswerLost:
    """A file whose intro was decided with a season audio answer (ours on Plex) is decided again with version 5; when
    the intro no longer holds, our intro rows and its ``pv:intros`` key come off Plex. Plex's own markers and a user's
    locked intro are never touched."""

    @pytest.mark.parametrize(
        ("now", "reason", "proposed"),
        [
            ((), NO_EVIDENCE_REASON, (None, None)),
            # A previous season's hint never decides alone (``decide._AGREEMENT_ONLY``); it stays the proposal.
            (
                (TITLE_HINT,),
                "only the previous season's audio found the intro; matching audio needs another source to agree",
                (70_000, 82_000),
            ),
        ],
        ids=["no-intro-now", "hint-alone-now"],
    )
    def test_the_intro_comes_off_plex_and_plexs_own_credits_stay(self, plex_item, now, reason, proposed):
        item = plex_item(versions=("1080p",))
        path, name = item.paths["1080p"], os.path.basename(item.paths["1080p"])
        _plex_native_credits(item, 1_280_000, 1_302_000)
        assert _outcomes(item.run("1080p", detectors=(_season_audio(4, LOGO_INTRO),))) == ["published"]
        assert item.served() == [("intro", 0, 9_400), PLEX_OWN_CREDITS]
        assert item.part_types() == {name: ["pv:intros"]} and item.recorded() == [("intro", 0, 9_400)]
        assert item.store.files_with_season_audio_intro() == [path]

        out = item.run("1080p", detectors=(_season_audio(5, *now),), redo_older=True)

        rec = item.store.get_file(path)
        row = item.store.get_decisions(rec.id)[T.INTRO]
        assert (row.status, row.reason, row.proposed_start_ms, row.proposed_end_ms) == (
            DecisionStatus.NO_EVIDENCE,
            reason,
            *proposed,
        )
        assert T.INTRO not in item.store.get_markers(rec.id)
        assert out.publisher_rows[0]["status"] == "markers_written"  # the removal is a write
        assert item.served() == [PLEX_OWN_CREDITS]
        assert item.part_types() == {name: []} and item.recorded() == []
        assert item.store.files_with_season_audio_intro() == []
        assert _outcomes(item.run("1080p", detectors=(_season_audio(5, *now),), redo_older=True))[0] != "published"
        assert item.served() == [PLEX_OWN_CREDITS] and item.commits == 2

    def test_a_locked_intro_stays_on_plex_whatever_season_audio_answers_now(self, plex_item):
        item = plex_item(versions=("1080p",))
        path, name = item.paths["1080p"], os.path.basename(item.paths["1080p"])
        item.run("1080p", detectors=(_season_audio(4, LOGO_INTRO),))
        rec = item.store.get_file(path)
        item.store.lock_marker(rec.id, (Marker(T.INTRO, 0, 9_400, (Source.USER.value,), locked=True),))
        assert item.store.files_with_season_audio_intro() == []  # the decide-again job doesn't list it

        item.run("1080p", detectors=(_season_audio(5),))

        assert item.served() == [("intro", 0, 9_400)] and item.part_types() == {name: ["pv:intros"]}
        assert item.store.get_markers(rec.id)[T.INTRO][0].locked is True
