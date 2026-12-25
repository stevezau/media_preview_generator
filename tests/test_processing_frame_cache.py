"""Tests for the multi-server frame cache."""

from __future__ import annotations

import contextlib
import dataclasses
import errno
import os
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from media_preview_generator.bif_reader import read_bif_metadata
from media_preview_generator.output.plex_hash import get_source_fingerprint
from media_preview_generator.processing import CodecNotSupportedError
from media_preview_generator.processing.frame_cache import (
    FrameCache,
    get_frame_cache,
    reset_frame_cache,
)
from media_preview_generator.processing.generator import CancellationError, WorkingFolderError
from media_preview_generator.processing.multi_server import (
    MultiServerStatus,
    process_canonical_path,
)
from media_preview_generator.servers import ServerRegistry
from tests.conftest import CTIME_ONLY_CHANGES, change_ctime_only

_DURATION_S = 100  # length of the fake video the FFmpeg stand-ins "extract" from
_SETTING_LABEL = {"plex_bif_frame_interval": "interval", "thumbnail_quality": "quality", "tonemap_algorithm": "tonemap"}
# (interval seconds, JPEG quality, tone-map algorithm) — the settings that change the extracted frames.
_EXTRACTION_KEY = (10, 4, "hable")


@pytest.fixture(autouse=True)
def _reset_singleton_cache():
    reset_frame_cache()
    yield
    reset_frame_cache()


def _populate_real_jpgs(directory: Path, count: int) -> None:
    """Write real Pillow-encoded JPGs (Jellyfin adapter requires decodable input)."""
    from PIL import Image

    directory.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (320, 180), (10, 20, 30))
    for i in range(count):
        img.save(directory / f"{i:05d}.jpg", "JPEG", quality=70)


def _seed_canonical_file(path: Path) -> None:
    """Create a fake media file so os.path.isfile passes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"placeholder")


class TestFrameCacheBasics:
    def test_get_returns_none_when_empty(self, tmp_path):
        cache = FrameCache(tmp_path / "cache")
        assert cache.get("/some/file.mkv", extraction_key=_EXTRACTION_KEY) is None
        assert len(cache) == 0

    def test_put_and_get_roundtrip(self, tmp_path):
        cache = FrameCache(tmp_path / "cache")
        media = tmp_path / "media.mkv"
        media.write_bytes(b"x")

        # Pre-populate the cache slot with real frames the way the
        # dispatcher will (write directly into frame_dir_for).
        slot = cache.frame_dir_for(str(media))
        _populate_real_jpgs(slot, count=5)
        cache.put(str(media), frame_dir=slot, frame_count=5, extraction_key=_EXTRACTION_KEY)

        entry = cache.get(str(media), extraction_key=_EXTRACTION_KEY)
        assert entry is not None
        assert entry.frame_count == 5
        assert entry.frame_dir == slot

    def test_frame_dir_for_is_deterministic(self, tmp_path):
        cache = FrameCache(tmp_path / "cache")
        a = cache.frame_dir_for("/m/foo.mkv")
        b = cache.frame_dir_for("/m/foo.mkv")
        assert a == b

    def test_invalidate_removes_entry(self, tmp_path):
        cache = FrameCache(tmp_path / "cache")
        media = tmp_path / "m.mkv"
        media.write_bytes(b"x")
        slot = cache.frame_dir_for(str(media))
        _populate_real_jpgs(slot, count=2)
        cache.put(str(media), frame_dir=slot, frame_count=2, extraction_key=_EXTRACTION_KEY)

        cache.invalidate(str(media))

        assert cache.get(str(media), extraction_key=_EXTRACTION_KEY) is None
        # On-disk dir is gone too.
        assert not slot.exists()

    def test_invalidate_removes_a_slot_no_entry_owns(self, tmp_path):
        """An extraction stopped part-way leaves frames in the slot before any entry is stored for them."""
        cache = FrameCache(tmp_path / "cache")
        slot = cache.frame_dir_for(str(tmp_path / "m.mkv"))
        _populate_real_jpgs(slot, count=2)

        cache.invalidate(str(tmp_path / "m.mkv"))

        assert not slot.exists()

    def test_clear_drops_everything(self, tmp_path):
        cache = FrameCache(tmp_path / "cache")
        for i in range(3):
            media = tmp_path / f"m{i}.mkv"
            media.write_bytes(b"x")
            slot = cache.frame_dir_for(str(media))
            _populate_real_jpgs(slot, count=1)
            cache.put(str(media), frame_dir=slot, frame_count=1, extraction_key=_EXTRACTION_KEY)
        assert len(cache) == 3
        cache.clear()
        assert len(cache) == 0


class TestCacheValidity:
    def test_mtime_change_invalidates(self, tmp_path):
        cache = FrameCache(tmp_path / "cache")
        media = tmp_path / "m.mkv"
        media.write_bytes(b"original")
        slot = cache.frame_dir_for(str(media))
        _populate_real_jpgs(slot, count=2)
        cache.put(str(media), frame_dir=slot, frame_count=2, extraction_key=_EXTRACTION_KEY)

        media.write_bytes(b"newer-bigger-content")
        stamped = media.stat().st_mtime
        os.utime(media, (stamped + 10, stamped + 10))

        assert cache.get(str(media), extraction_key=_EXTRACTION_KEY) is None

    def test_ttl_expiry(self, tmp_path):
        cache = FrameCache(tmp_path / "cache", ttl_seconds=0)
        media = tmp_path / "m.mkv"
        media.write_bytes(b"x")
        slot = cache.frame_dir_for(str(media))
        _populate_real_jpgs(slot, count=1)
        cache.put(str(media), frame_dir=slot, frame_count=1, extraction_key=_EXTRACTION_KEY)

        # ttl=0 so any subsequent get is past the deadline.
        time.sleep(0.01)
        assert cache.get(str(media), extraction_key=_EXTRACTION_KEY) is None

    def test_missing_frame_dir_invalidates(self, tmp_path):
        cache = FrameCache(tmp_path / "cache")
        media = tmp_path / "m.mkv"
        media.write_bytes(b"x")
        slot = cache.frame_dir_for(str(media))
        _populate_real_jpgs(slot, count=1)
        cache.put(str(media), frame_dir=slot, frame_count=1, extraction_key=_EXTRACTION_KEY)

        # Out-of-band rmtree (e.g. someone cleaned working_tmp).
        import shutil

        shutil.rmtree(slot)

        assert cache.get(str(media), extraction_key=_EXTRACTION_KEY) is None
        assert len(cache) == 0  # entry was evicted on lookup

    @pytest.mark.parametrize("left", [0, 1], ids=["emptied", "partly-emptied"])
    def test_a_slot_that_lost_frames_since_they_were_stored_misses(self, tmp_path, left):
        """A regenerate empties the slot before extracting into it; the entry mustn't send a BIF writer to what's left."""
        cache = FrameCache(tmp_path / "cache")
        media = tmp_path / "m.mkv"
        media.write_bytes(b"x")
        slot = cache.frame_dir_for(str(media))
        _populate_real_jpgs(slot, count=3)
        cache.put(str(media), frame_dir=slot, frame_count=3, extraction_key=_EXTRACTION_KEY)

        for jpg in sorted(slot.glob("*.jpg"))[left:]:
            jpg.unlink()

        assert cache.get(str(media), extraction_key=_EXTRACTION_KEY) is None
        assert len(cache) == 0

    def test_missing_source_file_invalidates(self, tmp_path):
        cache = FrameCache(tmp_path / "cache")
        media = tmp_path / "m.mkv"
        media.write_bytes(b"x")
        slot = cache.frame_dir_for(str(media))
        _populate_real_jpgs(slot, count=1)
        cache.put(str(media), frame_dir=slot, frame_count=1, extraction_key=_EXTRACTION_KEY)

        media.unlink()
        assert cache.get(str(media), extraction_key=_EXTRACTION_KEY) is None

    @pytest.mark.parametrize("change", ["replace_preserving_mtime", "grow_preserving_mtime", "sub_second_mtime"])
    def test_source_changes_invalidate_even_with_matching_or_similar_mtime(self, tmp_path, change):
        cache = FrameCache(tmp_path / "cache")
        media = tmp_path / "media.mkv"
        media.write_bytes(b"x")
        slot = cache.frame_dir_for(str(media))
        _populate_real_jpgs(slot, count=1)
        cache.put(str(media), frame_dir=slot, frame_count=1, extraction_key=_EXTRACTION_KEY)
        before = media.stat()

        if change == "replace_preserving_mtime":
            replacement = tmp_path / "replacement.mkv"
            replacement.write_bytes(b"y")
            os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
            os.replace(replacement, media)
        elif change == "grow_preserving_mtime":
            media.write_bytes(b"larger source")
            os.utime(media, ns=(before.st_atime_ns, before.st_mtime_ns))
        else:
            os.utime(media, ns=(before.st_atime_ns, before.st_mtime_ns + 500_000_000))

        assert cache.get(str(media), extraction_key=_EXTRACTION_KEY) is None
        assert not slot.exists()

    @pytest.mark.parametrize("how", CTIME_ONLY_CHANGES)
    def test_metadata_only_source_change_keeps_the_entry(self, tmp_path, how):
        """A hard link, chmod or *arr re-import moves the change time, not the frames' source content."""
        cache = FrameCache(tmp_path / "cache")
        media = tmp_path / "media.mkv"
        media.write_bytes(b"x")
        slot = cache.frame_dir_for(str(media))
        _populate_real_jpgs(slot, count=1)
        cache.put(str(media), frame_dir=slot, frame_count=1, extraction_key=_EXTRACTION_KEY)

        change_ctime_only(media, how)

        assert cache.get(str(media), extraction_key=_EXTRACTION_KEY) is not None
        assert slot.exists()

    def test_old_entry_without_fingerprint_is_not_reused(self, tmp_path):
        cache = FrameCache(tmp_path / "cache")
        media = tmp_path / "media.mkv"
        media.write_bytes(b"x")
        slot = cache.frame_dir_for(str(media))
        _populate_real_jpgs(slot, count=1)
        entry = cache.put(str(media), frame_dir=slot, frame_count=1, extraction_key=_EXTRACTION_KEY)
        cache._entries[cache._key(str(media))] = replace(entry, source_fingerprint=None)

        assert cache.get(str(media), extraction_key=_EXTRACTION_KEY) is None

    def test_put_preserves_extraction_fingerprint_when_source_was_replaced(self, tmp_path):
        cache = FrameCache(tmp_path / "cache")
        media = tmp_path / "media.mkv"
        media.write_bytes(b"x")
        expected = get_source_fingerprint(media)
        slot = cache.frame_dir_for(str(media))
        _populate_real_jpgs(slot, count=1)
        replacement = tmp_path / "replacement.mkv"
        replacement.write_bytes(b"y")
        os.replace(replacement, media)

        entry = cache.put(
            str(media), frame_dir=slot, frame_count=1, extraction_key=_EXTRACTION_KEY, source_fingerprint=expected
        )

        assert entry.source_fingerprint == expected
        assert cache.get(str(media), extraction_key=_EXTRACTION_KEY) is None


class TestExtractionSettings:
    """Frames extracted under one interval / quality / tone map must not serve a lookup for another."""

    @staticmethod
    def _cache_with_entry(tmp_path: Path) -> tuple[FrameCache, Path, Path]:
        cache = FrameCache(tmp_path / "cache")
        media = tmp_path / "m.mkv"
        media.write_bytes(b"x")
        slot = cache.frame_dir_for(str(media))
        _populate_real_jpgs(slot, count=2)
        cache.put(str(media), frame_dir=slot, frame_count=2, extraction_key=_EXTRACTION_KEY)
        return cache, media, slot

    @pytest.mark.parametrize(
        "lookup_key",
        [
            pytest.param((5, 4, "hable"), id="interval"),
            pytest.param((10, 2, "hable"), id="quality"),
            pytest.param((10, 4, "mobius"), id="tonemap"),
        ],
    )
    def test_get_misses_and_evicts_when_extraction_settings_differ(self, tmp_path, lookup_key):
        cache, media, slot = self._cache_with_entry(tmp_path)

        assert cache.get(str(media), extraction_key=lookup_key) is None
        assert len(cache) == 0
        assert not slot.exists(), "stale frames must be removed so the next extraction starts from an empty slot"

    @pytest.mark.parametrize(
        "call",
        [
            pytest.param(lambda cache, media, slot: cache.get(str(media)), id="get"),
            pytest.param(lambda cache, media, slot: cache.put(str(media), frame_dir=slot, frame_count=2), id="put"),
        ],
    )
    def test_raises_type_error_when_extraction_key_omitted(self, tmp_path, call):
        """A caller that forgets the settings would silently bring the stale-frames bug back."""
        cache, media, slot = self._cache_with_entry(tmp_path)

        with pytest.raises(TypeError, match="extraction_key"):
            call(cache, media, slot)

    def test_get_hits_when_extraction_settings_match(self, tmp_path):
        cache, media, slot = self._cache_with_entry(tmp_path)

        entry = cache.get(str(media), extraction_key=(10, 4, "hable"))

        assert entry is not None
        assert entry.extraction_key == _EXTRACTION_KEY
        assert entry.frame_dir == slot
        assert entry.frame_count == 2

    def test_get_misses_when_entry_has_no_extraction_settings(self, tmp_path):
        """An entry without settings (the pre-fix shape) can't be matched, so it's dropped, not guessed."""
        cache, media, slot = self._cache_with_entry(tmp_path)
        key = next(iter(cache._entries))
        cache._entries[key] = dataclasses.replace(cache._entries[key], extraction_key=None)

        assert cache.get(str(media), extraction_key=_EXTRACTION_KEY) is None
        assert len(cache) == 0
        assert not slot.exists()


class TestLruEviction:
    def test_oldest_entry_evicted_when_full(self, tmp_path):
        cache = FrameCache(tmp_path / "cache", max_entries=2)
        for path in ("a.mkv", "b.mkv", "c.mkv"):
            media = tmp_path / path
            media.write_bytes(b"x")
            slot = cache.frame_dir_for(str(media))
            _populate_real_jpgs(slot, count=1)
            cache.put(str(media), frame_dir=slot, frame_count=1, extraction_key=_EXTRACTION_KEY)
        assert len(cache) == 2
        # 'a' was the first put → evicted; b and c remain.
        assert cache.get(str(tmp_path / "a.mkv"), extraction_key=_EXTRACTION_KEY) is None
        assert cache.get(str(tmp_path / "b.mkv"), extraction_key=_EXTRACTION_KEY) is not None

    def test_get_promotes_entry_to_most_recently_used(self, tmp_path):
        cache = FrameCache(tmp_path / "cache", max_entries=2)
        for path in ["a.mkv", "b.mkv"]:
            media = tmp_path / path
            media.write_bytes(b"x")
            slot = cache.frame_dir_for(str(media))
            _populate_real_jpgs(slot, count=1)
            cache.put(str(media), frame_dir=slot, frame_count=1, extraction_key=_EXTRACTION_KEY)

        # Access 'a' so it's most recently used.
        cache.get(str(tmp_path / "a.mkv"), extraction_key=_EXTRACTION_KEY)

        # Add 'c' — 'b' should now be the eviction victim.
        media_c = tmp_path / "c.mkv"
        media_c.write_bytes(b"x")
        slot_c = cache.frame_dir_for(str(media_c))
        _populate_real_jpgs(slot_c, count=1)
        cache.put(str(media_c), frame_dir=slot_c, frame_count=1, extraction_key=_EXTRACTION_KEY)

        assert cache.get(str(tmp_path / "b.mkv"), extraction_key=_EXTRACTION_KEY) is None
        assert cache.get(str(tmp_path / "a.mkv"), extraction_key=_EXTRACTION_KEY) is not None

    def test_eviction_removes_on_disk_frames(self, tmp_path):
        """Evicting an entry must clean up the on-disk frame dir too —
        otherwise a long-running process leaks disk space at the rate
        of one frame-dir per evicted file."""
        cache = FrameCache(tmp_path / "cache", max_entries=1)

        media_a = tmp_path / "a.mkv"
        media_a.write_bytes(b"x")
        slot_a = cache.frame_dir_for(str(media_a))
        _populate_real_jpgs(slot_a, count=2)
        cache.put(str(media_a), frame_dir=slot_a, frame_count=2, extraction_key=_EXTRACTION_KEY)
        assert slot_a.is_dir()

        # Adding 'b' evicts 'a' — slot_a should be removed from disk.
        media_b = tmp_path / "b.mkv"
        media_b.write_bytes(b"x")
        slot_b = cache.frame_dir_for(str(media_b))
        _populate_real_jpgs(slot_b, count=2)
        cache.put(str(media_b), frame_dir=slot_b, frame_count=2, extraction_key=_EXTRACTION_KEY)

        assert not slot_a.exists(), "evicted entry's frame dir should be deleted from disk"
        assert slot_b.is_dir()

    def test_max_entries_default_is_generous(self, tmp_path):
        """The entry-count cap is generous now (1024); the disk-size cap is
        the real backstop. Defends against a regression that would balloon
        disk usage when the TTL is set to many hours."""
        cache = FrameCache(tmp_path / "cache")
        # Push more than the legacy 32 cap to verify entries aren't being
        # evicted purely by count under the new defaults.
        for i in range(50):
            media = tmp_path / f"f{i:03d}.mkv"
            media.write_bytes(b"x")
            slot = cache.frame_dir_for(str(media))
            _populate_real_jpgs(slot, count=1)
            cache.put(str(media), frame_dir=slot, frame_count=1, extraction_key=_EXTRACTION_KEY)
        # All 50 should be retained; the disk-cap is what bounds growth now.
        assert len(cache) == 50

    def test_eviction_at_size_cap_does_not_strand_generation_locks(self, tmp_path):
        """``generation_locks`` are intentionally never evicted (per docstring),
        but we assert it: the LRU policy applies only to entries, not locks.
        A regression that started evicting locks could deadlock concurrent
        webhook fires for the same file."""
        cache = FrameCache(tmp_path / "cache", max_entries=2)
        # Touch the lock for "a" then fill the cache to evict "a".
        lock_a = cache.generation_lock("/a.mkv")
        for path in ("a.mkv", "b.mkv", "c.mkv"):
            media = tmp_path / path
            media.write_bytes(b"x")
            slot = cache.frame_dir_for(str(media))
            _populate_real_jpgs(slot, count=1)
            cache.put(str(media), frame_dir=slot, frame_count=1, extraction_key=_EXTRACTION_KEY)
        # 'a' is evicted from entries…
        assert cache.get(str(tmp_path / "a.mkv"), extraction_key=_EXTRACTION_KEY) is None
        # …but the lock for the same path is still the same object —
        # i.e. lock identity preserved across the eviction.
        assert cache.generation_lock("/a.mkv") is lock_a

    def test_generation_lock_actually_serializes_same_path(self, tmp_path):
        """Two threads asking for ``generation_lock(P)`` get the SAME lock so
        only one FFmpeg pass runs even when webhooks for path P arrive
        simultaneously.

        Why this matters: without serialisation, a Plex webhook + a Sonarr
        webhook arriving in the same 50 ms window both miss the cache,
        both call ``generate_images``, and the user pays 2x. The
        per-path lock in :meth:`generation_lock` is the only thing
        preventing that race. The existing eviction test proves lock
        IDENTITY survives, but never exercises the actual mutual-exclusion
        behaviour. This test does — thread B must block while A holds
        the lock, then enter once A releases.
        """
        import threading

        cache = FrameCache(tmp_path / "cache")
        lock = cache.generation_lock("/data/movies/x.mkv")

        a_acquired = threading.Event()
        a_release = threading.Event()
        b_acquired = threading.Event()

        def thread_a():
            with lock:
                a_acquired.set()
                # Hold the lock until the test releases us.
                a_release.wait(timeout=5)

        def thread_b():
            # B asks for the SAME canonical path → SAME lock.
            with cache.generation_lock("/data/movies/x.mkv"):
                b_acquired.set()

        ta = threading.Thread(target=thread_a)
        tb = threading.Thread(target=thread_b)
        ta.start()
        assert a_acquired.wait(timeout=2), "thread A must acquire its lock"
        # Start B AFTER A has the lock.
        tb.start()
        # Give B a generous chance to acquire — it MUST NOT, because A
        # is still holding the same lock object.
        assert not b_acquired.wait(timeout=0.3), (
            "thread B acquired the per-path generation lock while A still held it — "
            "concurrent FFmpeg passes would race; the lock isn't serialising"
        )
        # Release A; B should immediately enter.
        a_release.set()
        assert b_acquired.wait(timeout=2), "thread B never acquired after A released — lock didn't hand off"
        ta.join(timeout=2)
        tb.join(timeout=2)

    def test_generation_lock_distinct_paths_do_not_serialize(self, tmp_path):
        """Different canonical paths get DIFFERENT locks so two unrelated
        webhooks (one for /movies/A.mkv, one for /movies/B.mkv) can both
        run FFmpeg in parallel. A regression that returned a global lock
        would serialise the whole worker pool to one extraction at a
        time — devastating for throughput.
        """
        import threading

        cache = FrameCache(tmp_path / "cache")
        lock_a = cache.generation_lock("/data/movies/a.mkv")

        b_acquired = threading.Event()

        def thread_b():
            with cache.generation_lock("/data/movies/b.mkv"):
                b_acquired.set()

        with lock_a:
            tb = threading.Thread(target=thread_b)
            tb.start()
            # B is on a DIFFERENT path → must NOT block on A's lock.
            assert b_acquired.wait(timeout=2), (
                "thread B blocked even though it asked for a different path — locks aren't per-path"
            )
            tb.join(timeout=2)


def _store_frames(cache: FrameCache, media: Path, *, frame_bytes: int = 3) -> Path:
    """Extract "frames" for ``media`` into its slot and record them, as the dispatcher does."""
    media.write_bytes(b"x")
    slot = cache.frame_dir_for(str(media))
    slot.mkdir(parents=True, exist_ok=True)
    (slot / "0000000000.jpg").write_bytes(b"\xff" * frame_bytes)
    cache.put(str(media), frame_dir=slot, frame_count=1, extraction_key=_EXTRACTION_KEY)
    return slot


class TestCapEvictionSparesSlotsInUse:
    """A dispatcher holds a slot's generation lock while it writes or publishes from it; the caps must not delete it.

    Both caps (entry count, disk bytes) pick the oldest entries first, so a slot still being published from — or an
    old entry a regenerate is re-extracting into — is exactly what they would reach for.
    """

    def test_entry_cap_skips_the_slot_in_use_and_evicts_the_next_oldest(self, tmp_path):
        cache = FrameCache(tmp_path / "cache", max_entries=2)
        in_use = tmp_path / "in_use.mkv"
        in_use_slot = _store_frames(cache, in_use)
        idle_slot = _store_frames(cache, tmp_path / "idle.mkv")

        publishing = cache.generation_lock(str(in_use))
        publishing.acquire()
        try:
            newest_slot = _store_frames(cache, tmp_path / "newest.mkv")

            assert (in_use_slot / "0000000000.jpg").is_file()
            assert not idle_slot.exists(), "the oldest slot nobody is using goes instead"
            assert newest_slot.is_dir()
            assert len(cache) == 2
        finally:
            publishing.release()
        assert publishing.acquire(blocking=False), "eviction must release every lock it took"

    def test_disk_cap_skips_the_slot_in_use_and_evicts_the_next_oldest(self, tmp_path):
        cache = FrameCache(tmp_path / "cache", max_disk_mb=1)
        cache._max_disk_bytes = 250  # room for two 100-byte slots, not three
        in_use = tmp_path / "in_use.mkv"
        in_use_slot = _store_frames(cache, in_use, frame_bytes=100)
        idle_slot = _store_frames(cache, tmp_path / "idle.mkv", frame_bytes=100)

        publishing = cache.generation_lock(str(in_use))
        publishing.acquire()
        try:
            newest_slot = _store_frames(cache, tmp_path / "newest.mkv", frame_bytes=100)

            assert (in_use_slot / "0000000000.jpg").is_file()
            assert not idle_slot.exists(), "the oldest slot nobody is using goes instead"
            assert newest_slot.is_dir()
            assert len(cache) == 2
        finally:
            publishing.release()
        assert publishing.acquire(blocking=False), "eviction must release every lock it took"

    @pytest.mark.parametrize("cap", ["entries", "disk"])
    def test_cap_is_exceeded_rather_than_deleting_slots_in_use_then_enforced_once_they_are_free(self, tmp_path, cap):
        cache = FrameCache(tmp_path / "cache", max_entries=1 if cap == "entries" else 1024, max_disk_mb=1)
        if cap == "disk":
            cache._max_disk_bytes = 150  # room for one 100-byte slot
        first, second = tmp_path / "first.mkv", tmp_path / "second.mkv"
        first_slot = _store_frames(cache, first, frame_bytes=100)
        first_lock = cache.generation_lock(str(first))
        first_lock.acquire()
        second_lock = cache.generation_lock(str(second))
        second_lock.acquire()  # held across put, as the dispatcher does
        try:
            second_slot = _store_frames(cache, second, frame_bytes=100)
            assert (first_slot / "0000000000.jpg").is_file()
            assert second_slot.is_dir()
            assert len(cache) == 2, "over the cap while both slots are in use"
        finally:
            first_lock.release()
            second_lock.release()

        third_slot = _store_frames(cache, tmp_path / "third.mkv", frame_bytes=100)

        assert not first_slot.exists()
        assert not second_slot.exists()
        assert third_slot.is_dir()
        assert len(cache) == 1


class TestSingletonAccessor:
    def test_returns_same_instance_with_matching_args(self, tmp_path):
        a = get_frame_cache(base_dir=tmp_path / "cache")
        b = get_frame_cache(base_dir=tmp_path / "cache")
        assert a is b  # idempotent when args match

    def test_returns_same_instance_when_second_call_omits_args(self, tmp_path):
        a = get_frame_cache(base_dir=tmp_path / "cache")
        b = get_frame_cache()
        assert a is b  # ``base_dir=None`` means "use existing"

    def test_no_cache_is_created_without_a_folder(self, tmp_path):
        with pytest.raises(RuntimeError, match="base_dir"):
            get_frame_cache()
        get_frame_cache(base_dir=tmp_path / "cache")

    def test_deleting_a_preview_before_any_job_leaves_the_cache_to_the_first_job(self, tmp_path):
        from media_preview_generator.output.delete_preview import delete_file_previews

        delete_file_previews(str(tmp_path / "movie.mkv"), [], plex_config_folder=str(tmp_path))

        cache = get_frame_cache(base_dir=tmp_path / "frame_cache")
        assert cache.frame_dir_for("x").parent == tmp_path / "frame_cache"

    def test_reconfigure_with_different_base_dir_raises(self, tmp_path):
        get_frame_cache(base_dir=tmp_path / "cache")
        with pytest.raises(RuntimeError, match="already initialised"):
            get_frame_cache(base_dir=tmp_path / "different")

    def test_reset_clears_singleton(self, tmp_path):
        a = get_frame_cache(base_dir=tmp_path / "cache")
        reset_frame_cache()
        b = get_frame_cache(base_dir=tmp_path / "cache2")
        assert a is not b


# ---------------------------------------------------------------------------
# Dispatcher integration: cache hit skips FFmpeg
# ---------------------------------------------------------------------------


class TestDispatcherIntegration:
    def test_second_call_hits_cache_and_skips_ffmpeg(self, mock_config, tmp_path):
        mock_config.working_tmp_folder = str(tmp_path / "tmp")
        media = tmp_path / "data" / "movies" / "Test (2024)" / "Test (2024).mkv"
        _seed_canonical_file(media)

        registry = ServerRegistry.from_settings(
            [
                {
                    "id": "emby-1",
                    "type": "emby",
                    "name": "Emby",
                    "enabled": True,
                    "url": "http://emby:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                    "libraries": [
                        {
                            "id": "1",
                            "name": "Movies",
                            "remote_paths": [str(tmp_path / "data" / "movies")],
                            "enabled": True,
                        }
                    ],
                    "output": {"adapter": "emby_sidecar", "width": 320, "frame_interval": 10},
                }
            ],
        )

        def fake_generate_images(video_file, output_folder, *args, **kwargs):
            _populate_real_jpgs(Path(output_folder), count=5)
            return (True, 5, "h264", 1.0, 30.0, None)

        with patch(
            "media_preview_generator.processing.multi_server.generate_images",
            side_effect=fake_generate_images,
        ) as gen:
            # First call: cache miss → FFmpeg runs once.
            r1 = process_canonical_path(
                canonical_path=str(media),
                registry=registry,
                config=mock_config,
            )
            # Wipe published BIF so the second call's skip-if-exists doesn't
            # kick in (we want the cache to skip FFmpeg, not the publisher
            # to skip the publish).
            sidecar = media.parent / "Test (2024)-320-10.bif"
            sidecar.unlink()

            # Second call: cache hit → FFmpeg should NOT run again.
            r2 = process_canonical_path(
                canonical_path=str(media),
                registry=registry,
                config=mock_config,
            )

        assert r1.status is MultiServerStatus.PUBLISHED
        assert r2.status is MultiServerStatus.PUBLISHED
        # The cornerstone assertion: one FFmpeg invocation across both calls.
        assert gen.call_count == 1
        # Both calls produced a real BIF.
        assert sidecar.exists()

    def test_regenerate_bypasses_cache(self, mock_config, tmp_path):
        mock_config.working_tmp_folder = str(tmp_path / "tmp")
        media = tmp_path / "movies" / "Test.mkv"
        _seed_canonical_file(media)

        registry = ServerRegistry.from_settings(
            [
                {
                    "id": "emby-1",
                    "type": "emby",
                    "name": "Emby",
                    "enabled": True,
                    "url": "http://emby:8096",
                    "auth": {},
                    "libraries": [
                        {
                            "id": "1",
                            "name": "Movies",
                            "remote_paths": [str(tmp_path / "movies")],
                            "enabled": True,
                        }
                    ],
                    "output": {"adapter": "emby_sidecar", "width": 320, "frame_interval": 10},
                }
            ],
        )

        def fake_generate_images(video_file, output_folder, *args, **kwargs):
            _populate_real_jpgs(Path(output_folder), count=3)
            return (True, 3, "h264", 1.0, 30.0, None)

        with patch(
            "media_preview_generator.processing.multi_server.generate_images",
            side_effect=fake_generate_images,
        ) as gen:
            process_canonical_path(
                canonical_path=str(media),
                registry=registry,
                config=mock_config,
            )
            process_canonical_path(
                canonical_path=str(media),
                registry=registry,
                config=mock_config,
                regenerate=True,
            )

        # regenerate=True forces a fresh extraction, no cache shortcut.
        assert gen.call_count == 2

    @pytest.mark.parametrize("failure", ["no-frames", "cpu-hand-off", "folder-full", "error"])
    def test_a_failed_regenerate_leaves_no_entry_for_the_frames_it_deleted(self, mock_config, tmp_path, failure):
        """A regenerate skips the cache lookup but extracts into the same slot, emptying it first. When it fails, the
        next dispatch within the TTL extracts again instead of packing the emptied slot into an empty BIF."""
        mock_config.tmp_folder = str(tmp_path / "tmp")
        mock_config.working_tmp_folder = str(tmp_path / "tmp")
        media = tmp_path / "movies" / "Test.mkv"
        _seed_canonical_file(media)
        registry = ServerRegistry.from_settings(
            [
                {
                    "id": "emby-1",
                    "type": "emby",
                    "name": "Emby",
                    "enabled": True,
                    "url": "http://emby:8096",
                    "auth": {},
                    "libraries": [
                        {"id": "1", "name": "Movies", "remote_paths": [str(tmp_path / "movies")], "enabled": True}
                    ],
                    "output": {"adapter": "emby_sidecar", "width": 320, "frame_interval": 10},
                }
            ],
        )
        sidecar = media.parent / "Test-320-10.bif"
        runs: list[str] = []

        def fake_generate_images(video_file, output_folder, *args, **kwargs):
            # generate_images empties the slot first, so a run only counts the frames it made itself.
            for jpg in Path(output_folder).glob("*.jpg"):
                jpg.unlink()
            runs.append(output_folder)
            if len(runs) == 2:
                if failure == "cpu-hand-off":
                    raise CodecNotSupportedError("GPU processing failed (I/O error)", kind="io_error")
                if failure == "folder-full":
                    raise WorkingFolderError(errno.ENOSPC, "No space left on device", output_folder)
                if failure == "error":
                    raise RuntimeError("FFmpeg went away")
                return (False, 0, False, 1.0, "1x", "Error muxing a packet")
            _populate_real_jpgs(Path(output_folder), count=3)
            return (True, 3, False, 1.0, "30x", None)

        with patch("media_preview_generator.processing.multi_server.generate_images", side_effect=fake_generate_images):
            first = process_canonical_path(canonical_path=str(media), registry=registry, config=mock_config)
            with contextlib.suppress(CodecNotSupportedError):
                process_canonical_path(
                    canonical_path=str(media), registry=registry, config=mock_config, regenerate=True
                )
            sidecar.unlink(missing_ok=True)
            third = process_canonical_path(canonical_path=str(media), registry=registry, config=mock_config)

        assert first.status is MultiServerStatus.PUBLISHED
        assert len(runs) == 3, "the third dispatch reused the slot the failed regenerate emptied"
        assert third.status is MultiServerStatus.PUBLISHED
        assert read_bif_metadata(str(sidecar)).frame_count == 3

    @pytest.mark.parametrize("regenerate", [False, True], ids=["dispatch", "regenerate"])
    def test_an_extraction_cancelled_part_way_leaves_no_frames_in_the_slot(self, mock_config, tmp_path, regenerate):
        """With no entry for them, the frames would wait there for a sibling BIF to be unpacked beside them."""
        mock_config.tmp_folder = str(tmp_path / "tmp")
        mock_config.working_tmp_folder = str(tmp_path / "tmp")
        media = tmp_path / "movies" / "Test.mkv"
        _seed_canonical_file(media)
        registry = ServerRegistry.from_settings(
            [
                {
                    "id": "emby-1",
                    "type": "emby",
                    "name": "Emby",
                    "enabled": True,
                    "url": "http://emby:8096",
                    "auth": {},
                    "libraries": [
                        {"id": "1", "name": "Movies", "remote_paths": [str(tmp_path / "movies")], "enabled": True}
                    ],
                    "output": {"adapter": "emby_sidecar", "width": 320, "frame_interval": 10},
                }
            ],
        )
        slot = get_frame_cache(base_dir=str(tmp_path / "tmp" / "frame_cache")).frame_dir_for(str(media))

        def cancelled_part_way(video_file, output_folder, *args, **kwargs):
            assert output_folder == str(slot)
            _populate_real_jpgs(Path(output_folder), count=4)
            raise CancellationError(f"Processing cancelled for {video_file}")

        with (
            patch("media_preview_generator.processing.multi_server.generate_images", side_effect=cancelled_part_way),
            pytest.raises(CancellationError),
        ):
            process_canonical_path(
                canonical_path=str(media), registry=registry, config=mock_config, regenerate=regenerate
            )

        assert not slot.exists()

    def test_use_frame_cache_false_uses_adhoc_tmp(self, mock_config, tmp_path):
        mock_config.working_tmp_folder = str(tmp_path / "tmp")
        media = tmp_path / "movies" / "Test.mkv"
        _seed_canonical_file(media)

        registry = ServerRegistry.from_settings(
            [
                {
                    "id": "emby-1",
                    "type": "emby",
                    "name": "Emby",
                    "enabled": True,
                    "url": "http://emby:8096",
                    "auth": {},
                    "libraries": [
                        {
                            "id": "1",
                            "name": "Movies",
                            "remote_paths": [str(tmp_path / "movies")],
                            "enabled": True,
                        }
                    ],
                    "output": {"adapter": "emby_sidecar", "width": 320, "frame_interval": 10},
                }
            ],
        )

        def fake_generate_images(video_file, output_folder, *args, **kwargs):
            _populate_real_jpgs(Path(output_folder), count=3)
            return (True, 3, "h264", 1.0, 30.0, None)

        with patch(
            "media_preview_generator.processing.multi_server.generate_images",
            side_effect=fake_generate_images,
        ):
            process_canonical_path(
                canonical_path=str(media),
                registry=registry,
                config=mock_config,
                use_frame_cache=False,
            )

        # Cache directory was never populated.
        from media_preview_generator.processing.frame_cache import get_frame_cache as _gfc

        cache = _gfc()
        assert len(cache) == 0
        # The single publisher succeeded.
        assert (tmp_path / "movies" / "Test-320-10.bif").exists()

    @staticmethod
    def _emby_registry(media_root: Path, interval: int) -> ServerRegistry:
        return ServerRegistry.from_settings(
            [
                {
                    "id": "emby-1",
                    "type": "emby",
                    "name": "Emby",
                    "enabled": True,
                    "url": "http://emby:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                    "libraries": [{"id": "1", "name": "Movies", "remote_paths": [str(media_root)], "enabled": True}],
                    "output": {"adapter": "emby_sidecar", "width": 320, "frame_interval": interval},
                }
            ],
        )

    @staticmethod
    def _recording_generate_images(calls: list[dict]):
        """FFmpeg stand-in: writes one frame per interval of a 100 s video and records the settings it saw."""

        def _gen(video_file, output_folder, gpu, gpu_device_path, config, *args, **kwargs):
            calls.append(
                {
                    "interval": config.plex_bif_frame_interval,
                    "quality": config.thumbnail_quality,
                    "tonemap": config.tonemap_algorithm,
                }
            )
            count = _DURATION_S // config.plex_bif_frame_interval
            _populate_real_jpgs(Path(output_folder), count=count)
            return (True, count, "h264", 1.0, 30.0, None)

        return _gen

    @pytest.mark.parametrize(
        ("attr", "before", "after"),
        [
            pytest.param("plex_bif_frame_interval", 10, 5, id="interval"),
            pytest.param("thumbnail_quality", 4, 2, id="quality"),
            pytest.param("tonemap_algorithm", "hable", "mobius", id="tonemap"),
        ],
    )
    def test_cache_misses_when_extraction_setting_changes(self, mock_config, tmp_path, attr, before, after):
        mock_config.tmp_folder = str(tmp_path / "tmp")
        mock_config.working_tmp_folder = str(tmp_path / "tmp" / "job")
        mock_config.plex_bif_frame_interval = 10
        mock_config.thumbnail_quality = 4
        mock_config.tonemap_algorithm = "hable"
        setattr(mock_config, attr, before)
        media_root = tmp_path / "data" / "movies"
        media = media_root / "Test (2024)" / "Test (2024).mkv"
        _seed_canonical_file(media)

        calls: list[dict] = []
        with patch(
            "media_preview_generator.processing.multi_server.generate_images",
            side_effect=self._recording_generate_images(calls),
        ):
            r1 = process_canonical_path(
                canonical_path=str(media), registry=self._emby_registry(media_root, 10), config=mock_config
            )
            first_settings = dict(calls[0])

            # Settings save copies a new interval into every server's output.frame_interval, so the
            # Emby sidecar name changes with it. Quality and tone map aren't in the name, so drop the
            # published BIF to make the second dispatch publish again.
            setattr(mock_config, attr, after)
            new_interval = mock_config.plex_bif_frame_interval
            if attr != "plex_bif_frame_interval":
                (media.parent / "Test (2024)-320-10.bif").unlink()

            r2 = process_canonical_path(
                canonical_path=str(media), registry=self._emby_registry(media_root, new_interval), config=mock_config
            )

        assert r1.status is MultiServerStatus.PUBLISHED
        assert r2.status is MultiServerStatus.PUBLISHED
        assert calls == [first_settings, {**first_settings, _SETTING_LABEL[attr]: after}], (
            f"frames extracted with {attr}={before!r} were reused after it changed to {after!r}"
        )
        assert [p.frame_source for p in r2.publishers] == ["extracted"]
        bif = read_bif_metadata(str(media.parent / f"Test (2024)-320-{new_interval}.bif"))
        assert bif.frame_interval_ms == new_interval * 1000
        assert bif.frame_count == _DURATION_S // new_interval
        # The re-extraction replaced the entry, stamped with the settings now in force.
        stored = get_frame_cache().get(
            str(media),
            extraction_key=(new_interval, mock_config.thumbnail_quality, mock_config.tonemap_algorithm),
        )
        assert stored is not None
        assert stored.frame_count == _DURATION_S // new_interval

    def test_cache_hits_when_extraction_settings_unchanged(self, mock_config, tmp_path):
        mock_config.tmp_folder = str(tmp_path / "tmp")
        mock_config.working_tmp_folder = str(tmp_path / "tmp" / "job")
        mock_config.plex_bif_frame_interval = 10
        mock_config.thumbnail_quality = 4
        mock_config.tonemap_algorithm = "hable"
        media_root = tmp_path / "data" / "movies"
        media = media_root / "Test (2024)" / "Test (2024).mkv"
        _seed_canonical_file(media)
        registry = self._emby_registry(media_root, 10)

        calls: list[dict] = []
        with patch(
            "media_preview_generator.processing.multi_server.generate_images",
            side_effect=self._recording_generate_images(calls),
        ):
            process_canonical_path(canonical_path=str(media), registry=registry, config=mock_config)
            (media.parent / "Test (2024)-320-10.bif").unlink()
            r2 = process_canonical_path(canonical_path=str(media), registry=registry, config=mock_config)

        assert calls == [{"interval": 10, "quality": 4, "tonemap": "hable"}]
        assert r2.status is MultiServerStatus.PUBLISHED
        assert [p.frame_source for p in r2.publishers] == ["cache_hit"]
        # The dispatcher stamps the entry with exactly the settings it extracted under.
        assert get_frame_cache().get(str(media), extraction_key=(10, 4, "hable")) is not None


class TestConfigurableFrameReuse:
    """The user-facing ``frame_reuse`` settings block drives TTL + disk cap."""

    def test_default_ttl_covers_one_hour(self, tmp_path):
        """Default settings (no frame_reuse block) → 1-hour TTL.

        Covers the user's "added a Jellyfin server 30 min later, fired a
        webhook, expected reuse" scenario. The legacy 10-min TTL would
        have missed; the new 1-hour default catches it.
        """
        cache = FrameCache(tmp_path / "cache")  # uses _DEFAULT_TTL_SECONDS
        media = tmp_path / "media.mkv"
        media.write_bytes(b"x")
        slot = cache.frame_dir_for(str(media))
        _populate_real_jpgs(slot, count=2)
        cache.put(str(media), frame_dir=slot, frame_count=2, extraction_key=_EXTRACTION_KEY)

        # Simulate 45 min later: rewind cached_at by 45 min.
        key = list(cache._entries.keys())[0]
        old_entry = cache._entries[key]
        cache._entries[key] = type(old_entry)(
            canonical_path=old_entry.canonical_path,
            frame_dir=old_entry.frame_dir,
            frame_count=old_entry.frame_count,
            cached_at=time.time() - (45 * 60),
            extraction_key=old_entry.extraction_key,
            source_fingerprint=old_entry.source_fingerprint,
        )

        # 45 min < 60 min default TTL → still a hit.
        assert cache.get(str(media), extraction_key=_EXTRACTION_KEY) is not None

    def test_legacy_ten_minute_ttl_when_disabled(self):
        """When the user disables frame_reuse, TTL falls back to legacy 600s."""
        from unittest.mock import patch as _patch

        from media_preview_generator.processing.frame_cache import _read_frame_reuse_setting

        with _patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_sm:
            mock_sm.return_value.get.return_value = {"enabled": False}
            ttl, _disk = _read_frame_reuse_setting()
        assert ttl == 600

    def test_settings_block_drives_ttl(self):
        """ttl_minutes from settings is honoured when enabled=True."""
        from unittest.mock import patch as _patch

        from media_preview_generator.processing.frame_cache import _read_frame_reuse_setting

        with _patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_sm:
            mock_sm.return_value.get.return_value = {
                "enabled": True,
                "ttl_minutes": 120,
                "max_cache_disk_mb": 4096,
            }
            ttl, disk = _read_frame_reuse_setting()
        assert ttl == 120 * 60
        assert disk == 4096

    def test_settings_treats_zero_ttl_as_missing_and_uses_default(self):
        """0, like a missing value, means the default. Taken literally it would make every lookup a miss."""
        from unittest.mock import patch as _patch

        from media_preview_generator.processing.frame_cache import (
            _DEFAULT_TTL_SECONDS,
            _read_frame_reuse_setting,
        )

        with _patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_sm:
            mock_sm.return_value.get.return_value = {"enabled": True, "ttl_minutes": 0}
            ttl, _ = _read_frame_reuse_setting()
        assert ttl == _DEFAULT_TTL_SECONDS, (
            f"ttl_minutes=0 must produce default TTL ({_DEFAULT_TTL_SECONDS}s), got {ttl}s — "
            f"a regression that returned 0s would silently disable the cache"
        )

        # Same contract for None and "" — anything falsy goes to default.
        for falsy in (None, ""):
            with _patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_sm:
                mock_sm.return_value.get.return_value = {"enabled": True, "ttl_minutes": falsy}
                ttl, _ = _read_frame_reuse_setting()
            assert ttl == _DEFAULT_TTL_SECONDS, f"ttl_minutes={falsy!r} should fall back to default; got {ttl}s"

    def test_settings_clamps_pathological_small_disk_cap(self):
        """max_cache_disk_mb < 64 is clamped to 64 MB — protects users
        from accidentally setting a sub-1-frame disk cap that would
        evict every entry on every put. Mirrors the TTL clamp; same
        rationale.
        """
        from unittest.mock import patch as _patch

        from media_preview_generator.processing.frame_cache import _read_frame_reuse_setting

        with _patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_sm:
            mock_sm.return_value.get.return_value = {
                "enabled": True,
                "ttl_minutes": 60,
                "max_cache_disk_mb": 1,
            }
            _, disk = _read_frame_reuse_setting()
        assert disk == 64, f"max_cache_disk_mb=1 must be clamped to floor of 64, got {disk}"

    @pytest.mark.parametrize(
        ("block", "expected"),
        [
            ({"ttl_minutes": "soon", "max_cache_disk_mb": "lots"}, (3600, 2048)),
            ({"ttl_minutes": [5], "max_cache_disk_mb": float("inf")}, (3600, 2048)),
            ({"ttl_minutes": -5, "max_cache_disk_mb": -1}, (60, 64)),
            ({"enabled": False, "max_cache_disk_mb": 1}, (600, 64)),
            ({"enabled": False, "max_cache_disk_mb": "lots"}, (600, 2048)),
        ],
        ids=["text", "wrong-type", "negative", "off-with-tiny-cap", "off-with-text-cap"],
    )
    def test_settings_a_bad_number_falls_back_and_the_disk_floor_holds(self, block, expected):
        """A hand-edited settings.json never fails a file, and never lifts the disk cap."""
        from media_preview_generator.processing.frame_cache import _read_frame_reuse_setting

        with patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_sm:
            mock_sm.return_value.get.return_value = block
            assert _read_frame_reuse_setting() == expected

    def test_settings_returns_defaults_when_block_not_a_dict(self):
        """Garbage in settings (e.g. ``frame_reuse: "yes"``) falls back to
        defaults instead of crashing. Same defensive contract the docstring
        promises at frame_cache.py line ~330.
        """
        from unittest.mock import patch as _patch

        from media_preview_generator.processing.frame_cache import (
            _DEFAULT_MAX_DISK_MB,
            _DEFAULT_TTL_SECONDS,
            _read_frame_reuse_setting,
        )

        with _patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_sm:
            mock_sm.return_value.get.return_value = "not-a-dict"
            ttl, disk = _read_frame_reuse_setting()
        assert ttl == _DEFAULT_TTL_SECONDS
        assert disk == _DEFAULT_MAX_DISK_MB

    def test_settings_returns_defaults_when_manager_raises(self):
        """If the settings manager isn't reachable (early-boot, test
        contexts), defaults are returned silently. The cache must keep
        working even when the settings store is unavailable — otherwise
        early-init dispatchers would crash with confusing errors.
        """
        from unittest.mock import patch as _patch

        from media_preview_generator.processing.frame_cache import (
            _DEFAULT_MAX_DISK_MB,
            _DEFAULT_TTL_SECONDS,
            _read_frame_reuse_setting,
        )

        with _patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_sm:
            mock_sm.side_effect = RuntimeError("no settings yet")
            ttl, disk = _read_frame_reuse_setting()
        assert ttl == _DEFAULT_TTL_SECONDS
        assert disk == _DEFAULT_MAX_DISK_MB

    def test_disk_cap_evicts_when_over(self, tmp_path):
        """Disk cap LRU-evicts oldest entries (oldest-first) until total <= cap.

        Each entry holds one decodable JPG (~600 bytes after PIL's
        quality=70 encode). We seed five entries while the cap is large,
        then drop the cap so the *next* put forces eviction. Because the
        evictor walks oldest-first and stops the moment it's under cap,
        the result is deterministic — every old entry must be gone and
        only the newly-inserted entry remains.
        """
        cache = FrameCache(tmp_path / "cache", max_disk_mb=1)

        # Five entries while cap is generous.
        for i in range(5):
            media = tmp_path / f"f{i:03d}.mkv"
            media.write_bytes(b"x")
            slot = cache.frame_dir_for(str(media))
            _populate_real_jpgs(slot, count=1)
            cache.put(str(media), frame_dir=slot, frame_count=1, extraction_key=_EXTRACTION_KEY)
        assert len(cache) == 5

        # Compute the per-entry size from disk so the assertion adapts
        # to PIL's exact JPEG output without going loose.
        entry_sizes = [
            sum(child.stat().st_size for child in entry.frame_dir.iterdir()) for entry in cache._entries.values()
        ]
        # Cap chosen so only ONE entry can survive after the next put:
        # smaller than 2 entries' worth, larger than 1 entry's worth.
        cap = max(entry_sizes) + 1
        assert cap < sum(sorted(entry_sizes, reverse=True)[:2]), (
            "test setup: cap must force eviction down to exactly the newest entry"
        )
        cache._max_disk_bytes = cap

        media = tmp_path / "newest.mkv"
        media.write_bytes(b"x")
        slot = cache.frame_dir_for(str(media))
        _populate_real_jpgs(slot, count=1)
        cache.put(str(media), frame_dir=slot, frame_count=1, extraction_key=_EXTRACTION_KEY)

        # Exactly one entry remains, and it is the newest one (the
        # always-keep-newest invariant the evictor advertises).
        assert len(cache) == 1
        assert cache.get(str(media), extraction_key=_EXTRACTION_KEY) is not None
        # Every previously-inserted entry was actually evicted, not just
        # marked stale — none should resolve via .get().
        for i in range(5):
            assert cache.get(str(tmp_path / f"f{i:03d}.mkv"), extraction_key=_EXTRACTION_KEY) is None

    def test_get_frame_cache_reads_settings_on_first_construction(self, tmp_path):
        """The singleton's TTL is seeded from the frame_reuse settings block."""
        from unittest.mock import patch as _patch

        with _patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_sm:
            mock_sm.return_value.get.return_value = {
                "enabled": True,
                "ttl_minutes": 30,
                "max_cache_disk_mb": 512,
            }
            cache = get_frame_cache(base_dir=str(tmp_path / "cache"))
        assert cache._ttl_seconds == 30 * 60
        assert cache._max_disk_bytes == 512 * 1024 * 1024

    def test_settings_changes_apply_without_restart(self, tmp_path):
        """Changing frame_reuse in Settings takes effect on the next dispatch.

        Regression: the singleton used to cache TTL+cap forever, so users
        toggling Settings → Performance → Frame Reuse saw zero change
        until gunicorn restarted. ``get_frame_cache()`` now re-reads on
        every call and live-updates the singleton's fields.
        """
        from unittest.mock import patch as _patch

        # First construction: 60-minute TTL.
        with _patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_sm:
            mock_sm.return_value.get.return_value = {
                "enabled": True,
                "ttl_minutes": 60,
                "max_cache_disk_mb": 2048,
            }
            cache = get_frame_cache(base_dir=str(tmp_path / "cache"))
        assert cache._ttl_seconds == 60 * 60
        assert cache._max_disk_bytes == 2048 * 1024 * 1024

        # User changes settings and triggers a new dispatch — same singleton
        # but TTL + cap should reflect the new values immediately.
        with _patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_sm:
            mock_sm.return_value.get.return_value = {
                "enabled": True,
                "ttl_minutes": 5,
                "max_cache_disk_mb": 256,
            }
            cache_again = get_frame_cache(base_dir=str(tmp_path / "cache"))
        assert cache_again is cache, "should be the same singleton"
        assert cache_again._ttl_seconds == 5 * 60
        assert cache_again._max_disk_bytes == 256 * 1024 * 1024
