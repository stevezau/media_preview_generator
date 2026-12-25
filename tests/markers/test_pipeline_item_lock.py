"""A publish that isn't sent: another publish holds the server item's lock, or the file changed under it.

Matrix for the item lock's wait: who waits (the Inspector's publish, a worker's brief wait, a cancelled job) x server
type (only Plex's busy row is retried by the job).
"""

from __future__ import annotations

import os
import threading
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from media_preview_generator.markers import pipeline
from media_preview_generator.markers.models import FileIdentity, Marker, MarkerType, Source
from media_preview_generator.markers.outcomes import PLEX_DB_BUSY, ServerStatus
from media_preview_generator.markers.publishers.base import (
    NEXT_RUN,
    RETRY_SOON,
    Capability,
    CapabilityReport,
)
from media_preview_generator.markers.settings import load_global, validate_global
from media_preview_generator.servers.base import ServerType
from tests.markers import pipeline_helpers
from tests.markers.fakes import ready_publisher
from tests.markers.pipeline_helpers import CHAPTERS_BOTH, _ctx, _probe, _registry, _rows, _run

INTRO = Marker(MarkerType.INTRO, 5_000, 35_000, (Source.USER.value,))
BUSY = "Another Intro & Credits task is still publishing this item; "
media = pipeline_helpers.media
# Long enough that a publish which waits for the lock without a bound is told apart from one that gave up.
HELD_S = 5.0


@contextmanager
def _held_item(sid):
    """Another publish holding the server's item for the block (let go after ``HELD_S``, so a wait can't hang)."""
    held, done = threading.Event(), threading.Event()

    def hold() -> None:
        with pipeline._ITEM_LOCKS.hold((sid, f"item-{sid}")):
            held.set()
            done.wait(HELD_S)

    thread = threading.Thread(target=hold)
    thread.start()
    assert held.wait(5)
    try:
        yield
    finally:
        done.set()
        thread.join(5)


def _known(store, media):
    st = os.stat(media)
    rec = store.upsert_file(
        FileIdentity(media, st.st_size, st.st_mtime_ns), duration_ms=1_320_000, season_key=None, is_movie=False
    )
    store.save_user_markers(rec.id, [INTRO], settings_fingerprint="fp")
    return rec


def _publish_now(monkeypatch, store, registry, publishers, media):
    settings = load_global(validate_global({"sources": [{"id": "chapters", "enabled": True}]}, None)[0])
    monkeypatch.setattr(pipeline, "get_marker_store", lambda: store)
    monkeypatch.setattr(pipeline, "get_global_settings", lambda: settings)
    with patch.object(pipeline, "publisher_for", side_effect=lambda server, cfg, **kw: publishers.get(cfg.id)):
        return pipeline.publish_now(media, registry=registry, live_config=registry.get_config)


class TestItemLockWait:
    @pytest.mark.parametrize(
        ("server_type", "reason_code"),
        [(ServerType.PLEX, PLEX_DB_BUSY), (ServerType.JELLYFIN, None), (ServerType.EMBY, None)],
        ids=["plex", "jellyfin", "emby"],
    )
    def test_the_inspectors_publish_gives_up_on_a_held_item(self, store, media, monkeypatch, server_type, reason_code):
        monkeypatch.setattr(pipeline, "PUBLISH_NOW_DB_WAIT_S", 0.2)
        rec = _known(store, media)
        sid = f"{server_type.value}-1"
        pub = ready_publisher()
        store.set_publish_basis(rec.id, sid, decided_hash="old", item_version=1)
        with _held_item(sid):
            rows = _publish_now(monkeypatch, store, _registry(media, server_type), {sid: pub}, media)
        assert rows[0]["status"] == ServerStatus.FAILED.value
        assert rows[0]["message"] == BUSY + NEXT_RUN
        assert rows[0].get("reason_code") == reason_code
        pub.write.assert_not_called()
        assert store.get_publish_basis(rec.id, sid) is None
        assert pipeline._ITEM_LOCKS._locks == {}

    def test_a_workers_brief_wait_gives_up_on_a_busy_plex_item_and_the_job_retries_it(self, store, media, monkeypatch):
        monkeypatch.setattr(pipeline, "WORKER_BUSY_TIMEOUT_S", 0.2)
        ctx = _ctx(store, _registry(media, ServerType.PLEX))
        ctx.busy_writes_retried = True
        pub = ready_publisher()
        with _held_item("plex-1"):
            out, _ = _run(ctx, media, {"plex-1": pub}, probe=_probe(CHAPTERS_BOTH), stage="process")
        row = _rows(out)["plex-1"]
        assert row["status"] == ServerStatus.FAILED.value
        assert row["message"] == BUSY + RETRY_SOON
        assert row["reason_code"] == PLEX_DB_BUSY
        pub.write.assert_not_called()

    @pytest.mark.parametrize("server_type", [ServerType.PLEX, ServerType.JELLYFIN], ids=["plex", "jellyfin"])
    def test_a_cancelled_job_stops_waiting_for_a_held_item(self, store, media, server_type):
        sid = f"{server_type.value}-1"
        cancelled = threading.Event()
        pub = ready_publisher()

        def capability(*_args, **_kwargs):
            cancelled.set()  # the last step before the item's lock is taken
            return CapabilityReport(Capability.READY, "ok")

        pub.capability.side_effect = capability
        ctx = _ctx(store, _registry(media, server_type))
        with _held_item(sid):
            out, _ = _run(ctx, media, {sid: pub}, probe=_probe(CHAPTERS_BOTH), cancel_check=cancelled.is_set)
            assert pipeline._ITEM_LOCKS._locks[(sid, f"item-{sid}")][1] == 1  # given up while still held
        row = _rows(out)[sid]
        assert (row["status"], row["message"]) == (ServerStatus.FAILED.value, pipeline.ITEM_WAIT_CANCELLED)
        pub.write.assert_not_called()


def test_a_file_replaced_while_the_inspector_publishes_it_is_left_for_the_next_run(store, media, monkeypatch):
    rec = _known(store, media)
    pub = ready_publisher()

    def replace_the_file(*_args, **_kwargs):
        with open(media, "wb") as fh:
            fh.write(b"y" * 200)
        return CapabilityReport(Capability.READY, "ok")

    pub.capability.side_effect = replace_the_file
    store.set_publish_basis(rec.id, "plex-1", decided_hash="old", item_version=1)
    rows = _publish_now(monkeypatch, store, _registry(media, ServerType.PLEX), {"plex-1": pub}, media)
    assert rows[0]["status"] == ServerStatus.FAILED.value
    assert rows[0]["message"] == "The file changed while it was being published"
    pub.write.assert_not_called()
    assert store.get_publish_basis(rec.id, "plex-1") is None


def test_items_sharing_a_file_are_never_published_at_the_same_time(store, media, monkeypatch):
    # One write to a multi-episode file's item writes and records the other episodes too, so another version's publish
    # through one of those has to wait for it.
    _known(store, media)
    inside, overlapped, release = threading.Event(), threading.Event(), threading.Event()
    registry = _registry(media, ServerType.PLEX)
    first = ready_publisher()
    first.items_sharing_files.return_value = ("item-second",)

    def write_first(item_id, markers, **kwargs):
        inside.set()
        release.wait(HELD_S)
        return first.succeed(item_id, markers, **kwargs)

    first.write.side_effect = write_first
    holding = threading.Thread(target=_publish_now, args=(monkeypatch, store, registry, {"plex-1": first}, media))
    holding.start()
    assert inside.wait(5)
    other = threading.Thread(target=lambda: _hold_the_item("plex-1", "item-second", overlapped, release))
    other.start()
    reached = overlapped.wait(0.5)
    release.set()
    holding.join(5)
    other.join(5)
    assert not reached
    assert pipeline._ITEM_LOCKS._locks == {}


def _hold_the_item(sid, item_id, overlapped, release):
    """What another publish of ``item_id`` does first: take its lock."""
    with pipeline._ITEM_LOCKS.hold((sid, item_id)):
        if not release.is_set():
            overlapped.set()
