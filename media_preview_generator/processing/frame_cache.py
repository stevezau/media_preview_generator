"""Reusable frame extraction cache.

When the same canonical path triggers multiple webhooks in quick
succession (e.g. Sonarr fires on download, then Plex fires on its own
``library.new`` for the same file a few seconds later), the second hit
should not pay for another FFmpeg pass. The :class:`FrameCache` keeps
the extracted JPGs from the first call in a dedicated cache directory,
keyed by canonical path and a source fingerprint, with TTL- and size-based
eviction.

The dispatcher (:func:`processing.multi_server.process_canonical_path`)
consults the cache before calling :func:`generate_images`. On a hit it
reuses the existing frames; on a miss it generates and *publishes* the
result back into the cache.

Thread-safe — all mutating methods acquire an internal lock so the
cache is safe to share across the worker pool.

Cache validity rules:

- Entry is valid only when the source file's identity, size and nanosecond
  modification time match (``same_source``; the change time doesn't count).
  Replacing a file while preserving its mtime must not reuse frames
  extracted from the old file.
- Entry is valid only when the lookup's ``extraction_key`` (the settings
  that shape the frames: interval, JPEG quality, tone map) equals the
  one stored at ``put`` time. Frames made at a 10 s interval can't fill
  a 5 s BIF, so a settings change is a miss and the entry is evicted.
  The key is required on both calls so no caller can skip the check.
- Entries expire after ``ttl_seconds`` regardless of mtime — protects
  against cache file corruption or partial writes from a previous run
  by bounding the trust window. Expired entries are removed on lookup
  and whenever frames are stored; slot directories a previous process
  left behind are removed the same way once they are that old.
- LRU eviction keeps the cache to ``max_entries`` directories.

The cache directory is set up under
``{working_tmp_folder}/frame_cache``; entries are subdirectories named
``frames-<sha256[:16]>`` so they can coexist with the ad-hoc tmp dirs
used when the cache is disabled.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from loguru import logger

from ..output.plex_hash import SourceFingerprint, get_source_fingerprint, same_source

_DEFAULT_TTL_SECONDS = 3600  # 1 hour — covers cross-vendor webhook arrivals (e.g. Plex
# fires immediately, Jellyfin fires 15-30 min later for the same file once the user has
# both servers configured). Tunable via the ``frame_reuse`` block in settings.json.
_DEFAULT_MAX_ENTRIES = 1024  # generous; the disk cap below is the real backstop
_DEFAULT_MAX_DISK_MB = 2048  # 2 GB ceiling on the on-disk cache
_MIN_DISK_MB = 64  # a smaller cap would drop every entry as soon as the next one is stored
# With frame reuse off, frames are still kept this long, so retries and webhooks that arrive together share one FFmpeg
# run (the per-file lock and the reuse of another server's preview go through the cache too).
_REUSE_OFF_TTL_SECONDS = 600

# A cache slot's directory name (``FrameCache.frame_dir_for``); the sweep removes nothing else.
_SLOT_DIR_RE = re.compile(r"frames-([0-9a-f]{16})")


@dataclass(frozen=True)
class CacheEntry:
    """One cached frame extraction."""

    canonical_path: str
    frame_dir: Path
    frame_count: int
    cached_at: float
    extraction_key: tuple
    source_fingerprint: SourceFingerprint | None = None
    size_bytes: int = 0


def _jpg_count(frame_dir: Path) -> int | None:
    """How many ``.jpg`` frames ``frame_dir`` holds; None when it is gone or can't be read."""
    try:
        with os.scandir(frame_dir) as children:
            return sum(1 for child in children if child.name.endswith(".jpg"))
    except OSError:
        return None


def _dir_size_bytes(frame_dir: Path) -> int:
    """Total size of the files directly under ``frame_dir``; 0 when it cannot be read."""
    total = 0
    try:
        for child in frame_dir.iterdir():
            try:
                total += child.stat().st_size
            except OSError:
                continue
    except OSError:
        return 0
    return total


class FrameCache:
    """In-memory + on-disk LRU cache of extracted JPG frame directories.

    Args:
        base_dir: Directory under which cache entries (``frames-<hash>/``)
            live. Created if missing.
        max_entries: Maximum number of cached entries; oldest is evicted
            when the cache is full.
        ttl_seconds: Maximum age of a cache entry. Entries older than
            this miss on lookup, and are evicted then or when the next
            frames are stored.
    """

    def __init__(
        self,
        base_dir: str | Path,
        *,
        max_entries: int = _DEFAULT_MAX_ENTRIES,
        ttl_seconds: int = _DEFAULT_TTL_SECONDS,
        max_disk_mb: int = _DEFAULT_MAX_DISK_MB,
    ) -> None:
        self._base_dir = Path(base_dir)
        self._base_dir.mkdir(parents=True, exist_ok=True)
        self._max_entries = int(max_entries)
        self._ttl_seconds = int(ttl_seconds)
        self._max_disk_bytes = int(max_disk_mb) * 1024 * 1024
        self._lock = threading.RLock()
        # ordered insertion: oldest first; values are CacheEntry.
        self._entries: dict[str, CacheEntry] = {}
        # Per-key generation locks. Concurrent dispatchers for the
        # same canonical path serialise here — the first one through
        # generates frames, the rest wait and hit the populated
        # cache on second look. Without this, simultaneous webhook
        # fires race on FFmpeg's rename loop in the shared tmp dir.
        self._generation_locks: dict[str, threading.Lock] = {}
        self._generation_locks_lock = threading.Lock()
        with self._lock:
            self._sweep_expired()

    # ---------------------------------------------------------- key helpers
    def _key(self, canonical_path: str) -> str:
        return hashlib.sha256(canonical_path.encode("utf-8")).hexdigest()[:16]

    def frame_dir_for(self, canonical_path: str) -> Path:
        """Return the path the cache *would* use for ``canonical_path``.

        Returned path may or may not exist — :meth:`get` is the only
        accessor that asserts the entry is currently valid. Useful for
        callers that want to write directly into the cache slot
        (the dispatcher does this so :func:`generate_images` writes
        straight into a cache-stable location instead of an ad-hoc tmp).
        """
        return self._base_dir / f"frames-{self._key(canonical_path)}"

    def generation_lock(self, canonical_path: str) -> threading.Lock:
        """Return the per-path lock used to coalesce concurrent generation.

        The dispatcher acquires this around its cache-miss → generate →
        cache-put sequence so simultaneous webhook fires for the same
        file don't race on the shared frame directory. Lazily created
        and never evicted (the dict grows with the universe of files
        ever processed; that's bounded by the user's library size).
        """
        return self._generation_lock_for_key(self._key(canonical_path))

    def _generation_lock_for_key(self, key: str) -> threading.Lock:
        with self._generation_locks_lock:
            lock = self._generation_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._generation_locks[key] = lock
            return lock

    # ---------------------------------------------------------- accessors
    def get(self, canonical_path: str, *, extraction_key: tuple) -> CacheEntry | None:
        """Return a valid cache entry for ``canonical_path`` or ``None``.

        An entry is valid iff:
        - it exists in the in-memory map,
        - it was stored with the same ``extraction_key``,
        - its frame directory still holds every frame it was stored with (a regenerate empties the slot before
          extracting into it),
        - the source file's identity and change markers match the extraction,
        - the entry is younger than ``ttl_seconds``.

        On any failure the entry is evicted (memory + disk) so a
        subsequent put can repopulate cleanly.

        Args:
            canonical_path: Source media file the frames were extracted from.
            extraction_key: The settings the caller needs the frames made
                with (see :meth:`put`).

        Returns:
            The matching entry, or ``None`` on a miss.
        """
        key = self._key(canonical_path)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None

            if entry.extraction_key != extraction_key:
                logger.info(
                    "Frame cache miss: extraction settings changed for {} ({} → {}); will re-extract",
                    canonical_path,
                    entry.extraction_key,
                    extraction_key,
                )
                self._evict(key)
                return None

            now = time.time()
            if now - entry.cached_at > self._ttl_seconds:
                logger.info(
                    "Frame cache miss: expired for {} (age {:.0f}s, limit {}s). Extracting again.",
                    canonical_path,
                    now - entry.cached_at,
                    self._ttl_seconds,
                )
                self._evict(key)
                return None

            frames_there = _jpg_count(entry.frame_dir)
            if frames_there is None:
                logger.info("Frame cache miss: cache dir gone for {}; will re-extract", canonical_path)
                self._evict(key)
                return None
            if frames_there != entry.frame_count:
                logger.info(
                    "Frame cache miss: {} of the {} cached frames for {} are left; will re-extract",
                    frames_there,
                    entry.frame_count,
                    canonical_path,
                )
                self._evict(key)
                return None

            try:
                current_fingerprint = get_source_fingerprint(canonical_path)
            except OSError:
                # Source file disappeared — invalidate the entry.
                logger.info("Frame cache miss: source file no longer at {}; evicting", canonical_path)
                self._evict(key)
                return None

            if not same_source(current_fingerprint, entry.source_fingerprint):
                logger.info(
                    "Frame cache miss: source identity or change markers differ for {}; will re-extract",
                    canonical_path,
                )
                self._evict(key)
                return None

            # Move to "most recently used" position by re-inserting.
            self._entries.pop(key)
            self._entries[key] = entry
            return entry

    def put(
        self,
        canonical_path: str,
        *,
        frame_dir: Path,
        frame_count: int,
        extraction_key: tuple,
        source_fingerprint: SourceFingerprint | None = None,
    ) -> CacheEntry:
        """Record a freshly-generated frame directory in the cache.

        ``frame_dir`` must already exist and contain the JPG frames; we
        don't move or copy anything — the caller is expected to have
        used :meth:`frame_dir_for` to write directly into the cache
        slot. Pass ``source_fingerprint`` captured before extraction so a
        concurrent replacement cannot label old frames as belonging to the
        new file. Entries lacking a readable source are never reusable.

        Args:
            canonical_path: Source media file the frames were extracted from.
            frame_dir: Directory holding the JPG frames.
            frame_count: Number of frames in ``frame_dir``.
            extraction_key: Settings the frames were made with; lookups must match.
            source_fingerprint: Source identity captured before extracting frames.

        Returns:
            The stored entry.
        """
        if source_fingerprint is None:
            try:
                source_fingerprint = get_source_fingerprint(canonical_path)
            except OSError:
                source_fingerprint = None

        entry = CacheEntry(
            canonical_path=canonical_path,
            frame_dir=Path(frame_dir),
            frame_count=int(frame_count),
            cached_at=time.time(),
            extraction_key=extraction_key,
            source_fingerprint=source_fingerprint,
            size_bytes=_dir_size_bytes(Path(frame_dir)),
        )
        key = self._key(canonical_path)
        with self._lock:
            self._entries.pop(key, None)
            self._entries[key] = entry
            self._sweep_expired(keep=key)
            self._enforce_caps()
        return entry

    def invalidate(self, canonical_path: str) -> None:
        """Remove ``canonical_path``'s entry and its slot folder, entry or not.

        An extraction stopped part-way leaves frames in the slot before any entry is stored for them; left there, a
        sibling BIF unpacked into the slot later would be published with them.
        """
        slot = self.frame_dir_for(canonical_path)
        with self._lock:
            self._evict(self._key(canonical_path))
            try:
                shutil.rmtree(slot)
            except FileNotFoundError:
                pass
            except OSError as exc:
                logger.debug("Frame cache: failed to rmtree {}: {}", slot, exc)

    def invalidate_if_idle(self, canonical_path: str) -> bool:
        """:meth:`invalidate` for a caller outside the dispatcher: a slot a dispatcher is using is left to it.

        Removing it would take away the folder FFmpeg is writing its frames into.

        Returns:
            False when the slot was in use and left alone.
        """
        with self._lock:
            return self._remove_slot_if_idle(self._key(canonical_path))

    def clear(self) -> None:
        """Remove all entries from memory and disk."""
        with self._lock:
            for key in list(self._entries.keys()):
                self._evict(key)

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    # ---------------------------------------------------------- internals
    def _evict(self, key: str) -> None:
        """Remove an entry from memory; remove its on-disk directory.

        Called under ``self._lock``. Disk-removal failures are logged
        but never raised — the cache is best-effort.
        """
        entry = self._entries.pop(key, None)
        if entry is None:
            return
        try:
            if entry.frame_dir.is_dir():
                shutil.rmtree(entry.frame_dir)
        except OSError as exc:
            logger.debug("Frame cache: failed to rmtree {}: {}", entry.frame_dir, exc)

    def _sweep_expired(self, keep: str | None = None) -> None:
        """Remove what has outlived the TTL. Caller holds the lock.

        That is every expired entry, and every slot directory no entry owns that was last written longer ago than
        the TTL: a previous process's leftovers, which nothing would otherwise remove.

        Args:
            keep: Key of the entry the caller just stored and is about to use.
        """
        now = time.time()
        expired = [key for key, entry in self._entries.items() if now - entry.cached_at > self._ttl_seconds]
        try:
            with os.scandir(self._base_dir) as slots:
                for slot in slots:
                    name = _SLOT_DIR_RE.fullmatch(slot.name)
                    if name is None or name.group(1) in self._entries or not slot.is_dir(follow_symlinks=False):
                        continue
                    if now - slot.stat(follow_symlinks=False).st_mtime > self._ttl_seconds:
                        expired.append(name.group(1))
        except OSError as exc:
            logger.debug("Frame cache: could not list {}: {}", self._base_dir, exc)
        for key in expired:
            if key != keep:
                self._remove_slot_if_idle(key)

    def _remove_slot_if_idle(self, key: str) -> bool:
        """Remove slot ``key``'s entry and directory unless a dispatcher is using it. Caller holds the lock.

        A dispatcher holds the slot's generation lock for as long as it writes or reads those frames, so the slot is
        only removed while this call holds that lock itself; a busy slot is left for a later sweep.

        Returns:
            False when the slot was in use and left alone.
        """
        in_use = self._generation_lock_for_key(key)
        if not in_use.acquire(blocking=False):
            return False
        try:
            if key in self._entries:
                self._evict(key)
            else:
                shutil.rmtree(self._base_dir / f"frames-{key}")
        except OSError as exc:
            logger.debug("Frame cache: failed to remove slot {}: {}", key, exc)
        finally:
            in_use.release()
        return True

    def _enforce_caps(self) -> None:
        """Trim oldest entries until under both caps. Caller holds the lock.

        A slot a dispatcher is writing or publishing from is never trimmed (see :meth:`_remove_slot_if_idle`), so
        the cache can sit over a cap until that dispatcher is done.

        Two caps:
        * ``max_entries`` — hard ceiling on number of in-memory entries.
        * ``max_disk_bytes`` — total bytes used by cached frame directories.
          The disk cap is the realistic backstop for long-TTL operation
          on a large library; without it the cache would grow unbounded
          when ``ttl_seconds`` is set to multiple hours.
        """
        # Entry-count cap.
        for key in list(self._entries):
            if len(self._entries) <= self._max_entries:
                break
            self._remove_slot_if_idle(key)

        # Disk-size cap.
        if self._max_disk_bytes <= 0 or not self._entries:
            return

        # Iterate in insertion order (oldest first); evict until under cap.
        # Sizes were measured once at put time, so no file is stat'ed here.
        # Always keep at least the most recently inserted entry — the user
        # just paid for that extraction; evicting it on the same put would
        # leave them with nothing and force a re-extract on the next get.
        sizes = {key: entry.size_bytes for key, entry in self._entries.items()}
        total = sum(sizes.values())
        keys_in_order = list(self._entries.keys())
        for key in keys_in_order[:-1]:  # skip the most recent entry
            if total <= self._max_disk_bytes:
                break
            if self._remove_slot_if_idle(key):
                total -= sizes.get(key, 0)


# Singleton accessor so the dispatcher and the worker pool share one cache.
_singleton: FrameCache | None = None
_singleton_lock = threading.Lock()


def _number_setting(block: dict, key: str, default: int, minimum: int) -> int:
    """``block[key]`` as a whole number of at least ``minimum``; ``default`` when it is missing, zero or not a
    number."""
    try:
        value = int(block.get(key) or default)
    except (TypeError, ValueError, OverflowError):
        value = default
    return max(minimum, value)


def _read_frame_reuse_setting() -> tuple[int, int]:
    """Return ``(ttl_seconds, max_disk_mb)`` from the user's ``frame_reuse`` block.

    Defaults: 1 hour TTL, 2 GB disk cap. When ``enabled`` is False the TTL is ``_REUSE_OFF_TTL_SECONDS``. A value
    that is missing, zero or not a number counts as the default; the disk cap is at least ``_MIN_DISK_MB``. Settings
    access is best-effort: if the manager isn't reachable (e.g. early-boot test contexts), the defaults are returned
    rather than crashing the cache.
    """
    try:
        from ..web.settings_manager import get_settings_manager

        block = get_settings_manager().get("frame_reuse") or {}
    except Exception as exc:
        logger.warning("Couldn't read the frame reuse settings, so the defaults are used: {}", exc)
        return _DEFAULT_TTL_SECONDS, _DEFAULT_MAX_DISK_MB

    if not isinstance(block, dict):
        return _DEFAULT_TTL_SECONDS, _DEFAULT_MAX_DISK_MB

    max_disk = _number_setting(block, "max_cache_disk_mb", _DEFAULT_MAX_DISK_MB, _MIN_DISK_MB)
    if not block.get("enabled", True):
        return _REUSE_OFF_TTL_SECONDS, max_disk
    ttl_minutes = _number_setting(block, "ttl_minutes", _DEFAULT_TTL_SECONDS // 60, 1)
    return ttl_minutes * 60, max_disk


def get_frame_cache(
    *,
    base_dir: str | Path | None = None,
    max_entries: int = _DEFAULT_MAX_ENTRIES,
    ttl_seconds: int | None = None,
    max_disk_mb: int | None = None,
) -> FrameCache:
    """Return the process-wide :class:`FrameCache` (lazily constructed).

    The TTL and disk-cap are re-read from the user's ``frame_reuse``
    settings block on *every* call so a change under Settings → Processing options →
    Frame cache across servers takes effect immediately, with no restart. Explicit
    ``ttl_seconds`` / ``max_disk_mb`` arguments override the setting
    (used by tests that need a known value).

    The first call decides ``base_dir`` and must give it: a folder made up here would be the wrong one for the job
    that runs next. Later calls pass it again, or leave it out to use the cache there is.
    Tests reset via :func:`reset_frame_cache`.

    Raises:
        RuntimeError: There is no cache yet and no ``base_dir`` was given, or ``base_dir`` differs from the cache's.
    """
    global _singleton
    with _singleton_lock:
        settings_ttl, settings_disk = _read_frame_reuse_setting()
        effective_ttl = settings_ttl if ttl_seconds is None else int(ttl_seconds)
        effective_disk = settings_disk if max_disk_mb is None else int(max_disk_mb)

        if _singleton is None:
            if base_dir is None:
                raise RuntimeError("No frame cache has been created yet; the first call must give base_dir")
            _singleton = FrameCache(
                base_dir=base_dir,
                max_entries=max_entries,
                ttl_seconds=effective_ttl,
                max_disk_mb=effective_disk,
            )
            return _singleton

        # Singleton already exists — verify the caller isn't passing
        # conflicting non-default config; that would silently write to
        # the wrong place. ``base_dir=None`` means "use whatever's
        # there", so don't compare those.
        if base_dir is not None and str(base_dir) != str(_singleton._base_dir):
            raise RuntimeError(
                f"FrameCache singleton already initialised with base_dir={_singleton._base_dir!r}; "
                f"cannot reconfigure with base_dir={base_dir!r}; call reset_frame_cache() first"
            )

        # Live-update TTL + disk cap so user-visible settings changes take
        # effect on the next dispatch — no process restart required.
        with _singleton._lock:
            _singleton._ttl_seconds = effective_ttl
            _singleton._max_disk_bytes = effective_disk * 1024 * 1024
        return _singleton


def reset_frame_cache() -> None:
    """Drop the singleton; the next :func:`get_frame_cache` call rebuilds it.

    Used by tests so each test gets a fresh, isolated cache.
    """
    global _singleton
    with _singleton_lock:
        if _singleton is not None:
            _singleton.clear()
        _singleton = None
