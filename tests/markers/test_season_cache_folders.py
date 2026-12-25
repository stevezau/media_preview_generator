"""SeasonCache: a season entry notices another folder at its path, and pruning keeps the live entries."""

import os

import pytest

from media_preview_generator.markers import season_cache
from media_preview_generator.markers.season_cache import SeasonCache


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _date_back(folder: str, mtime_ns: int = 1_000_000_000_000) -> None:
    """A folder changed long enough ago for ``SeasonCache.listing`` to keep what was read from it."""
    os.utime(folder, ns=(mtime_ns, mtime_ns))


def test_a_season_entry_is_rebuilt_when_another_folder_with_the_same_mtime_takes_its_path(tmp_path):
    season, other = tmp_path / "Season 01", tmp_path / "remounted"
    season.mkdir()
    other.mkdir()
    _date_back(str(season))
    _date_back(str(other))
    cache = SeasonCache(ttl_s=60.0, clock=_Clock())
    held = cache.entry(str(season))
    held.watch([str(season)])
    assert cache.entry(str(season)) is held

    season.rename(tmp_path / "old disk")
    other.rename(season)

    assert cache.entry(str(season)) is not held


@pytest.fixture
def small_cache(monkeypatch):
    monkeypatch.setattr(season_cache, "_PRUNE_ABOVE", 2)
    clock = _Clock()
    return SeasonCache(ttl_s=60.0, clock=clock), clock


def test_pruning_season_entries_drops_only_the_expired_ones(small_cache):
    cache, clock = small_cache
    cache.entry("/tv/expired")
    clock.now += 45
    live = [cache.entry(f"/tv/live{n}") for n in range(2)]
    clock.now += 30

    cache.entry("/tv/new")  # three are kept, more than the limit, so this ask prunes

    assert set(cache._entries) == {"/tv/live0", "/tv/live1", "/tv/new"}
    assert [cache.entry(f"/tv/live{n}") for n in range(2)] == live


def test_pruning_listings_drops_only_the_expired_ones(tmp_path, small_cache):
    cache, clock = small_cache
    folders = {name: str(tmp_path / name) for name in ("expired", "live0", "live1", "new")}
    for folder in folders.values():
        os.mkdir(folder)
        _date_back(folder)
    reads: list[str] = []

    def listing(name: str) -> str:
        return cache.listing(folders[name], lambda: reads.append(name) or name)

    listing("expired")
    clock.now += 45
    listing("live0")
    listing("live1")
    clock.now += 30
    listing("new")

    assert set(cache._listings) == {folders[n] for n in ("live0", "live1", "new")}
    reads.clear()
    assert [listing("live0"), listing("live1")] == ["live0", "live1"]
    assert reads == []
