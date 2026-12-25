"""Check servers' read back: what it keeps when a read fails, what it asks the Plex publisher for, and the names it
logs."""

from __future__ import annotations

from unittest.mock import patch

from media_preview_generator.markers import reconcile
from media_preview_generator.markers.outcomes import NOT_IN_LIBRARY, ServerStatus
from media_preview_generator.markers.publishers.base import Shown
from media_preview_generator.processing.types import ProcessableItem
from media_preview_generator.servers.base import ServerType

from .fakes import FakeRegistry, ready_publisher, server_config
from .test_publisher_contract import CREDITS_AT, INTRO_X, chapters, plex_item  # noqa: F401 - fixture
from .test_reconcile import _published


def _file(tmp_path, name: str) -> str:
    path = tmp_path / "media" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    return str(path)


def test_drift_read_before_a_batch_that_fails_is_still_listed(store, tmp_path, monkeypatch, loguru_caplog):
    monkeypatch.setattr(reconcile, "READ_BACK_BATCH", 1)
    cfg = server_config("plex-1", ServerType.PLEX, root=str(tmp_path / "media"))
    first, second = _file(tmp_path, "a.mkv"), _file(tmp_path, "b.mkv")
    _published(store, "plex-1", "1", first)
    _published(store, "plex-1", "2", second)
    pub = ready_publisher()
    pub.shows_many.side_effect = [{"1": Shown.REPLACED}, KeyError("no such column")]

    with patch.object(reconcile, "publisher_for", return_value=pub):
        drifts, warnings = reconcile.find_drift(registry=FakeRegistry({"plex-1": cfg}), store=store)

    assert [(d.item_id, d.files) for d in drifts] == [("1", (first,))]
    assert warnings == ["Couldn't check PLEX-1"]
    assert "KeyError('no such column')" in loguru_caplog.text


def test_the_publisher_can_look_up_this_servers_item_records(store, tmp_path):
    cfg = server_config("plex-1", ServerType.PLEX, root=str(tmp_path / "media"))
    _published(store, "plex-1", "1", _file(tmp_path, "a.mkv"))
    pub = ready_publisher()
    pub.shows_many.return_value = {"1": Shown.OURS}

    with patch.object(reconcile, "publisher_for", return_value=pub) as factory:
        reconcile.find_drift(registry=FakeRegistry({"plex-1": cfg}), store=store)

    item_record = factory.call_args.kwargs["item_record"]
    assert [(m.type, m.start_ms, m.end_ms) for m in item_record("1").markers] == [
        (m.type, m.start_ms, m.end_ms) for m in store.get_item_publish_state("plex-1", "1").markers
    ]
    assert item_record("2") is None


def test_an_episode_of_a_shared_file_with_no_record_and_no_markers_is_drift(plex_item):  # noqa: F811
    """What a write from before episodes sharing a file were all written left: the first episode only."""
    item = plex_item(versions=("1080p",))
    path = item.paths["1080p"]
    item.chapters[path] = chapters(intro=INTRO_X, credits=CREDITS_AT)
    item.run("1080p")
    item._sql(
        ("UPDATE metadata_items SET library_section_id=1 WHERE id=7", ()),
        ("INSERT INTO metadata_items (id, metadata_type, title, library_section_id) VALUES (8, 4, 'Ep', 1)", ()),
        ("INSERT INTO media_items (id, metadata_item_id) VALUES (80, 8)", ()),
        ("INSERT INTO media_parts (id, media_item_id, file) VALUES (80, 80, ?)", (path,)),
    )

    drifts, warnings = reconcile.find_drift(registry=item.registry, store=item.store)

    assert warnings == []
    assert [(d.item_id, d.shown, d.files) for d in drifts] == [("7", Shown.MISSING, (path,))]


def test_the_gone_item_lines_name_the_server(loguru_caplog):
    cfg = server_config("plex-1", ServerType.PLEX, root="/tv")
    listing = reconcile.CheckServersListing(
        [ProcessableItem(canonical_path="/tv/a.mkv", server_id="")],
        [],
        {"/tv/a.mkv": frozenset({("plex-1", "9")})},
    )
    rows = [{"server_id": "plex-1", "status": ServerStatus.WAITING.value, "reason_code": NOT_IN_LIBRARY}]

    with patch.object(reconcile, "_confirmed_missing", side_effect=[True, False]):
        gone = listing.confirmed_gone_items(FakeRegistry({"plex-1": cfg}), "/tv/a.mkv", rows)
        kept = listing.confirmed_gone_items(FakeRegistry({"plex-1": cfg}), "/tv/a.mkv", rows)

    assert (gone, kept) == ({("plex-1", "9")}, set())
    assert "PLEX-1 no longer has item 9" in loguru_caplog.messages
    assert "PLEX-1 didn't confirm item 9 is gone; Check servers reads it back again" in loguru_caplog.messages
