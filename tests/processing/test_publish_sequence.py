"""The order one file is processed in, for Plex, Emby, Jellyfin beside the video and Jellyfin's own folder.

What is read and written while the file's lock is held, where each server's output goes, and what happens when the
file is replaced part-way.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from media_preview_generator.output import EmbyBifAdapter, JellyfinTrickplayAdapter, PlexBundleAdapter
from media_preview_generator.output.factory import resolve_frame_interval
from media_preview_generator.processing import preview_frames, preview_publish, preview_sources
from media_preview_generator.processing.ffmpeg_exits import CancellationError
from media_preview_generator.processing.frame_cache import FrameCache, get_frame_cache, reset_frame_cache
from media_preview_generator.processing.multi_server import process_canonical_path
from media_preview_generator.servers import Library, ServerRegistry, ServerType
from media_preview_generator.servers.emby import EmbyServer
from media_preview_generator.servers.jellyfin import JellyfinServer
from media_preview_generator.servers.plex import PlexServer
from tests.helpers.generate_images import generate_images_result
from tests.helpers.multi_server import (
    jellyfin_config_folder,
    plex_config_folder,
    populate_frames,
    seed_canonical_file,
    server_config,
)

SERVERS = ("plex", "emby", "beside", "own")


class _Lock:
    def __init__(self, lock, events):
        self._lock, self._events = lock, events

    def acquire(self, *args, **kwargs):
        acquired = self._lock.acquire(*args, **kwargs)
        if acquired:
            self._events.append("lock")
        return acquired

    def release(self):
        self._events.append("unlock")
        self._lock.release()


class Run:
    """One media file held by the four servers, with what the app does to them recorded in ``events``."""

    def __init__(self, tmp_path, config):
        self.tmp_path = tmp_path
        self.config = config
        config.thumbnail_interval = resolve_frame_interval()
        self.media = seed_canonical_file(tmp_path / "movies", name="Movie.mkv")
        self.events: list[str] = []
        # Event name -> what to do the first time it happens (replace the source file, say).
        self.on: dict = {}
        libraries = [Library(id="1", name="Movies", remote_paths=(str(self.media.parent),), enabled=True)]
        outputs = {
            "plex": {"adapter": "plex_bundle", "plex_config_folder": str(plex_config_folder(tmp_path / "plexcfg"))},
            "emby": {"adapter": "emby_sidecar"},
            "beside": {"adapter": "jellyfin_trickplay"},
            "own": {
                "adapter": "jellyfin_trickplay",
                "save_with_media": False,
                "jellyfin_config_folder": str(jellyfin_config_folder(tmp_path / "jfcfg")),
            },
        }
        kinds = {
            "plex": ServerType.PLEX,
            "emby": ServerType.EMBY,
            "beside": ServerType.JELLYFIN,
            "own": ServerType.JELLYFIN,
        }
        self.registry = ServerRegistry.from_settings(
            [
                server_config(server_id=name, server_type=kinds[name], libraries=libraries, output=outputs[name])
                for name in SERVERS
            ]
        )
        for name in ("beside", "own"):
            self.registry.get(name)._media_preview_bridge_installed = True

    def note(self, event: str) -> None:
        self.events.append(event)
        if action := self.on.pop(event, None):
            action()

    def replace_source(self) -> None:
        self.media.write_bytes(b"another release of the film")

    def process(self, **kwargs):
        run = self

        def server_call(name, result):
            def call(server, *args, **kwargs):
                run.note(f"{name} {server.id}")
                return result

            return call

        def adapter_call(cls, method, label):
            real = getattr(cls, method)

            def call(adapter, bundle, *args):
                server_id = (
                    next(name for name in SERVERS if run.registry.get(name).name == bundle.server_display_name)
                    if bundle.server_display_name
                    else "lookup"
                )
                out = real(adapter, bundle, *args)
                run.note(f"{label} {server_id}")
                return out

            return patch.object(cls, method, call)

        def cache_call(method):
            real = getattr(FrameCache, method)

            def call(cache, *args, **kwargs):
                run.note(f"cache.{method}")
                return real(cache, *args, **kwargs)

            return patch.object(FrameCache, method, call)

        real_lock = FrameCache.generation_lock

        def extract(video_file, output_folder, *args, **kwargs):
            run.note("ffmpeg")
            populate_frames(output_folder, count=3)
            return generate_images_result(3)

        patches = [
            patch.object(FrameCache, "generation_lock", lambda cache, path: _Lock(real_lock(cache, path), run.events)),
            cache_call("get"),
            cache_call("put"),
            cache_call("invalidate"),
            patch.object(preview_frames, "generate_images", extract),
            patch.object(preview_publish, "cleanup_orphaned_outputs", lambda *a, **k: run.note("cleanup")),
            patch.object(PlexServer, "unshown_item", lambda *a, **k: None),
        ]
        for cls in (PlexBundleAdapter, EmbyBifAdapter, JellyfinTrickplayAdapter):
            patches.append(adapter_call(cls, "publish", "publish"))
        for cls in (PlexServer, EmbyServer, JellyfinServer):
            patches.append(patch.object(cls, "find_item_id", server_call("find", "a1" * 16)))
            patches.append(patch.object(cls, "trigger_refresh", server_call("refresh", True)))
            patches.append(patch.object(cls, "register_preview", server_call("register", True)))
            patches.append(patch.object(cls, "refresh_if_file_changed", server_call("changed?", None)))
        for p in patches:
            p.start()
        try:
            return process_canonical_path(str(self.media), self.registry, self.config, **kwargs)
        finally:
            for p in reversed(patches):
                p.stop()

    def rows(self, result) -> dict[str, str]:
        return {row.server_id: row.status.value for row in result.publishers}

    def outputs(self, result) -> dict[str, str]:
        return {
            row.server_id: str(row.output_paths[0].relative_to(self.tmp_path))
            for row in result.publishers
            if row.output_paths
        }


@pytest.fixture
def run(tmp_path, mock_config):
    return Run(tmp_path, mock_config)


FIRST_RUN = [
    "lock",
    "cache.get",
    "ffmpeg",
    "cache.put",
    "publish plex",
    "publish emby",
    "refresh emby",
    "find beside",
    "changed? beside",
    "publish beside",
    "register beside",
    "refresh beside",
    "find own",
    "changed? own",
    "publish own",
    "register own",
    "refresh own",
    "cleanup",
    "unlock",
]
SECOND_RUN = [
    "find beside",
    "find own",
    "register beside",
    "refresh beside",
    "register own",
    "refresh own",
]
REGENERATE_RUN = [
    "lock",
    "ffmpeg",
    "cache.put",
    "publish plex",
    "publish emby",
    "refresh emby",
    "find beside",
    "changed? beside",
    "publish beside",
    "register beside",
    "refresh beside",
    "find own",
    "changed? own",
    "publish own",
    "register own",
    "refresh own",
    "cleanup",
    "unlock",
]


def test_first_run_publishes_in_configured_order_under_the_lock(run):
    result = run.process()

    assert run.events == FIRST_RUN
    assert run.rows(result) == dict.fromkeys(SERVERS, "published")
    outputs = run.outputs(result)
    assert outputs["emby"] == "movies/Movie-320-10.bif"
    assert outputs["beside"] == "movies/Movie.trickplay/320 - 10x10/0.jpg"
    assert outputs["own"] == "jfcfg/data/trickplay/a1/a1a1a1a1-a1a1-a1a1-a1a1-a1a1a1a1a1a1/320 - 10x10/0.jpg"
    assert outputs["plex"].startswith("plexcfg/Media/localhost/")
    assert outputs["plex"].endswith(".bundle/Contents/Indexes/index-sd.bif")


def test_second_run_takes_no_lock_and_writes_nothing(run):
    run.process()
    run.events.clear()

    result = run.process()

    assert run.events == SECOND_RUN
    assert run.rows(result) == dict.fromkeys(SERVERS, "skipped_output_exists")


def test_regenerate_skips_the_cache_read(run):
    run.process()
    run.events.clear()

    result = run.process(regenerate=True)

    assert run.events == REGENERATE_RUN
    assert run.rows(result) == dict.fromkeys(SERVERS, "published")


def test_a_check_only_run_takes_no_lock(run):
    result = run.process(check_only=True)

    assert "lock" not in run.events and "ffmpeg" not in run.events
    assert result.status.value == "needs_generation"


@pytest.mark.parametrize("server_id", SERVERS)
def test_a_pinned_job_writes_that_server_only(run, server_id):
    result = run.process(server_id_filter=server_id)

    assert [event for event in run.events if event.startswith("publish ")] == [f"publish {server_id}"]
    assert run.rows(result) == {server_id: "published"}


@pytest.mark.parametrize(
    ("replaced_at", "published"),
    [
        ("ffmpeg", []),
        ("publish plex", ["plex"]),
        ("publish emby", ["plex", "emby"]),
        ("publish beside", ["plex", "emby", "beside"]),
    ],
)
def test_a_source_replaced_part_way_stops_publishing(run, replaced_at, published):
    run.on[replaced_at] = run.replace_source

    result = run.process()

    assert [event for event in run.events if event.startswith("publish ")] == [f"publish {s}" for s in published]
    assert result.status.value == "failed"
    assert "Source file changed during processing" in result.message
    if published:
        # The server being written when it changed fails on its own re-check; the ones after it are never reached.
        rows = run.rows(result)
        assert rows == {s: ("published" if s in published[:-1] else "failed") for s in SERVERS}
    assert run.events[-1] == "unlock"


@pytest.mark.parametrize("server_id", SERVERS)
def test_a_current_preview_is_lent_without_ffmpeg(run, server_id):
    """Whichever server is new, its preview is made from a BIF another server already has."""
    others = [s for s in SERVERS if s != server_id]
    run.process(server_id_filter=others)
    run.events.clear()

    reset_frame_cache()

    result = run.process()

    assert "ffmpeg" not in run.events
    assert run.rows(result)[server_id] == "published"
    assert {s: run.rows(result)[s] for s in others} == dict.fromkeys(others, "skipped_output_exists")


@pytest.mark.parametrize("error", [CancellationError("stop"), RuntimeError("decoder crashed")])
def test_a_run_that_stops_in_ffmpeg_drops_the_slot_before_unlocking(run, error):
    def fail():
        raise error

    run.on["ffmpeg"] = fail

    if isinstance(error, CancellationError):
        with pytest.raises(CancellationError):
            run.process()
    else:
        assert run.process().status.value == "failed"

    assert run.events == ["lock", "cache.get", "ffmpeg", "cache.invalidate", "unlock"]


def test_a_bug_while_publishing_keeps_the_stored_frames_and_unlocks(run):
    def fail():
        raise AssertionError("bug")

    run.on["publish plex"] = fail

    with pytest.raises(AssertionError, match="bug"):
        run.process()

    assert run.events == ["lock", "cache.get", "ffmpeg", "cache.put", "publish plex", "unlock"]


def test_a_source_replaced_while_a_preview_is_borrowed_stores_nothing(run):
    run.process(server_id_filter="plex")
    reset_frame_cache()
    run.events.clear()
    real = preview_sources.unpack_bif_to_jpegs

    def unpack(*args):
        count = real(*args)
        run.replace_source()
        return count

    with patch.object(preview_sources, "unpack_bif_to_jpegs", unpack):
        result = run.process()

    assert result.status.value == "failed" and result.publishers == []
    assert run.events == ["lock", "cache.get", "cache.invalidate", "unlock"]


def test_a_cancel_while_another_job_holds_the_file_stops_without_the_lock(run):
    held = get_frame_cache(base_dir=f"{run.config.tmp_folder}/frame_cache").generation_lock(str(run.media))
    held.acquire()
    try:
        with pytest.raises(CancellationError, match="waiting for another job"):
            run.process(cancel_check=lambda: True)
    finally:
        held.release()

    assert run.events == []


@pytest.mark.parametrize("fresh", [False, True])
def test_a_clean_up_that_fails_leaves_the_result_as_it_is(run, fresh):
    if fresh:
        run.process()

    def fail():
        raise OSError("read-only")

    run.on["cleanup"] = fail

    result = run.process(deleted_paths=[str(run.media.parent / "Old.mkv")])

    assert run.on == {}
    assert result.status.value == ("skipped" if fresh else "published")


def test_a_source_that_cannot_be_read_fails_the_file(run):
    def unreadable(path):
        raise OSError("I/O error")

    with patch.object(preview_publish, "get_source_fingerprint", unreadable):
        result = run.process()

    assert (result.status.value, result.message) == ("failed", "Couldn't read the video file: I/O error")
