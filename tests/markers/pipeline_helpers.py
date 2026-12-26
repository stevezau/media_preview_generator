"""Builders shared by the pipeline test modules: a pipeline context, a registry of fake servers, a probe, one run."""

from __future__ import annotations

import os
import time
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.ffprobe import Chapter, MediaProbe, probe_media
from media_preview_generator.markers import (
    intro_passes,
    pipeline,
    pipeline_item,
    pipeline_log,
    pipeline_publish,
    pipeline_server_markers,
    pipeline_setup,
)
from media_preview_generator.markers.audio import season_members
from media_preview_generator.markers.audio.fingerprint import ChromaprintState
from media_preview_generator.markers.decide_model import FileLimits
from media_preview_generator.markers.models import Candidate, FileIdentity, Marker, MarkerType, Source
from media_preview_generator.markers.pipeline import check_item, process_item
from media_preview_generator.markers.pipeline_context import DetectorAnswer, PipelineContext
from media_preview_generator.markers.settings import load_global, validate_global
from media_preview_generator.markers.sources.online import LookupResult
from media_preview_generator.markers.store import MarkerStore
from media_preview_generator.markers.store_rows import FileRecord
from media_preview_generator.processing.types import ProcessableItem
from tests.markers.fakes import (
    CREDIT_TEXT_START_S,
    FakeClient,
    FakeRegistry,
    server_config,
    unready_publisher,
)

T = MarkerType
DUR = 1_321_472
# What every write for ``media`` carries as the file's limits.
EPISODE_LIMITS = FileLimits(DUR, 100)  # the 100-byte file the media fixture (conftest) writes
# A file replaced by another cut (another length): nothing of the file it replaced carries over.
NEW_CUT = DUR + 2_000
NO_DATA = LookupResult("no_data")
# Sidecar and folder names the external-id and pipeline tests treat as extras (trailers, featurettes, ...).
EXTRA_SUFFIXES = (
    "trailer",
    "featurette",
    "behindthescenes",
    "deleted",
    "interview",
    "scene",
    "short",
    "other",
    "sample",
)
EXTRAS_FOLDERS = (
    "Trailers",
    "Featurettes",
    "Extras",
    "Behind The Scenes",
    "Deleted Scenes",
    "Interviews",
    "Scenes",
    "Shorts",
    "Other",
    "Samples",
)
# Every source in the order the decision rules are tested with (chapters first, a server's own markers last).
SOURCE_ORDER = (
    "chapters",
    "theintrodb",
    "introdb",
    "skipdb",
    "season_audio",
    "season_audio_previous",
    "credits_text",
    "server_markers",
    "server_markers_imported",
)


def _probe(chapters=(), duration=DUR):
    return MediaProbe(duration, tuple(chapters))


CHAPTERS_BOTH = (
    Chapter(0, 126_771, "Chapter 1"),
    Chapter(126_771, 157_068, "Intro"),
    Chapter(157_068, 1_295_324, "Chapter 2"),
    Chapter(1_295_324, None, "Credits"),
)
INTRO_CH = Marker(T.INTRO, 126_771, 157_068, ("chapters",))
CREDITS_CH = Marker(T.CREDITS, 1_295_324, DUR, ("chapters",))
# "Opening" at the very start plus end credits: an intro for an episode, never for a movie.
CHAPTERS_OPENING = (
    Chapter(0, 30_000, "Opening"),
    Chapter(30_000, 1_000_000, "Part A"),
    Chapter(1_000_000, None, "End Credits"),
)
OPENING_CH = Marker(T.INTRO, 0, 30_000, ("chapters",))
END_CREDITS_CH = Marker(T.CREDITS, 1_000_000, DUR, ("chapters",))
TIDB_INTRO = Candidate(T.INTRO, 127_894, 156_824, Source.THEINTRODB)
TIDB_CREDITS = Candidate(T.CREDITS, 1_296_000, 1_320_000, Source.THEINTRODB)


def intro_sources(*ids: str) -> dict:
    """Marker settings that detect intros only, from the sources ``ids`` in that order."""
    return {"sources": [{"id": i, "enabled": True} for i in ids], "detect": {"intro": True, "credits": False}}


INTRO_ONLY = intro_sources("theintrodb")


def detector_answer(*candidates: Candidate) -> DetectorAnswer:
    """A fake detector's answer. Its signature is stored as the answer's basis, as a real detector's is."""
    return DetectorAnswer(candidates, "fake")


def store_file(
    store: MarkerStore,
    path: str,
    *,
    duration_ms: int | None = DUR,
    season_key: str | None = None,
    is_movie: bool = False,
) -> FileRecord:
    """Store ``path`` under the identity it has on disk."""
    st = os.stat(path)
    identity = FileIdentity(path, st.st_size, st.st_mtime_ns)
    return store.upsert_file(identity, duration_ms=duration_ms, season_key=season_key, is_movie=is_movie)


def _clients(theintrodb=NO_DATA, introdb=NO_DATA, skipdb=NO_DATA):
    return {"theintrodb": FakeClient(theintrodb), "introdb": FakeClient(introdb), "skipdb": FakeClient(skipdb)}


def _ctx(
    store,
    registry,
    *,
    settings_raw=None,
    clients=None,
    detectors=(),
    force=False,
    redo_older=False,
    now=None,
    ttl=300.0,
    live_config=None,
):
    raw = settings_raw or {"sources": [{"id": "theintrodb", "enabled": True}]}
    settings = load_global(validate_global(raw, None)[0])
    return PipelineContext(
        registry=registry,
        config=SimpleNamespace(server_id_filter=None, ffmpeg_path="ffmpeg"),
        settings=settings,
        store=store,
        priority=lambda: 2,
        ffprobe="ffprobe",
        force=force,
        redo_older=redo_older,
        clients=clients if clients is not None else _clients(),
        local_detectors=detectors,
        now=now or (lambda: datetime(2026, 9, 13, tzinfo=UTC)),
        capability_ttl_s=ttl,
        # The registry's configs stand in for the saved settings; TestConsentBeforeEachWrite uses the real ones.
        live_config=live_config or registry.get_config,
    )


def settle_folder(folder, *, changed_s_ago: float = 3600.0) -> None:
    """Date a folder's mtime back: the season cache never keeps one changed in the last two minutes."""
    when = time.time_ns() - int(changed_s_ago * 1e9)
    os.utime(folder, ns=(when, when))


def _media_root(path):
    """The tmp "media" folder every test file lives in: each server's one library covers it."""
    return path[: path.index("/media/") + len("/media")]


def _registry(media, *server_types):
    root = _media_root(media)
    configs = {f"{t.value}-1": server_config(f"{t.value}-1", t, root=root) for t in server_types}
    return FakeRegistry(configs)


@contextmanager
def patched_publisher_for(**kwargs):
    """One double for every place the pipeline builds a publisher; ``kwargs`` are the mock's."""
    factory = MagicMock(**kwargs)
    with (
        patch.object(pipeline_server_markers, "publisher_for", factory),
        patch.object(pipeline_publish, "publisher_for", factory),
    ):
        yield factory


def capture_write_line(monkeypatch, write) -> None:
    """``write`` in place of the job log's writer, everywhere the pipeline writes a line."""
    for module in (intro_passes, pipeline, pipeline_log):
        monkeypatch.setattr(module, "write_line", write)


def _item(path, hints=None):
    return ProcessableItem(
        canonical_path=path, server_id="plex-1", item_id_by_server=hints or {}, title=os.path.basename(path)
    )


def _run(ctx, media, publishers, probe=None, stage="check", probe_effect=None, hints=None, **kwargs):
    """Run one stage of ``media``; a server not named in ``publishers`` is one that can't take markers."""
    probe_kwargs = {"side_effect": probe_effect} if probe_effect else {"return_value": probe or _probe()}
    with (
        patch.object(pipeline, "probe_media", **probe_kwargs) as probe_mock,
        # The season step reads frame rates with its own import: the same double, unless the test already put one there
        # (``audio.helpers.Audio`` answers for the season's other episodes).
        patch.object(season_members, "probe_media", probe_mock)
        if season_members.probe_media is probe_media
        else nullcontext(),
        patched_publisher_for(side_effect=lambda server, cfg, **kw: publishers.get(cfg.id) or unready_publisher()),
    ):
        fn = check_item if stage == "check" else process_item
        out = fn(_item(media, hints), ctx=ctx, **kwargs)
    return out, probe_mock


def _state(store, path, sid):
    return store.get_publish_state(store.get_file(path).id, sid)


def _rows(out):
    return {r["server_id"]: r for r in out.publisher_rows}


EPISODE_IDS = {"kind": "episode", "tmdb": None, "imdb": "tt7654321", "tvdb": "999", "season": 1, "episode": 3}
MOVIE_IDS = {"kind": "movie", "tmdb": "9999", "imdb": "tt0114709", "tvdb": None, "season": None, "episode": None}
UNKNOWN_IDS = {"kind": "unknown", "tmdb": None, "imdb": None, "tvdb": None, "season": None, "episode": None}


START_S = CREDIT_TEXT_START_S


def settings(credits_window=None, **sources):
    enabled = {"chapters": True, "theintrodb": False, "introdb": False, "skipdb": False, "season_audio": False,
               "credits_text": True, "server_markers": False, **sources}  # fmt: skip
    block = {"detect": {"intro": False, "credits": True},
             "sources": [{"id": k, "enabled": v} for k, v in enabled.items()]}  # fmt: skip
    if credits_window is not None:
        block["credits_window"] = credits_window
    return block


@pytest.fixture
def context_deps(store):
    """Everything ``build_context`` reads from outside, stubbed with nothing to find; a test changes what it needs."""
    with (
        patch.object(pipeline_setup, "get_global_settings", return_value=load_global({})) as settings,
        patch.object(pipeline_setup, "get_marker_store", return_value=store),
        patch.object(pipeline_setup, "build_clients", return_value={}) as clients,
        patch.object(pipeline_setup, "chromaprint_state", return_value=ChromaprintState.ABSENT) as state,
        patch("media_preview_generator.markers.audio.season.chromaprint_ffmpeg", return_value=None) as ffmpeg,
    ):
        yield SimpleNamespace(settings=settings, clients=clients, chromaprint_state=state, chromaprint_ffmpeg=ffmpeg)


def another_episode(media, number=2):
    """A sibling episode file beside ``media``."""
    other = os.path.join(os.path.dirname(media), f"Rick and Morty (2013) - S01E0{number}.mkv")
    with open(other, "wb") as f:
        f.write(b"y" * 100)
    return other


ONLINE_ALONE_REASON = "only TheIntroDB has the {}; an online answer needs a check against the file"


def _ticks(ms):
    return ms * 10_000


CREDITS_DEFAULTS = {"detect": {"intro": False, "credits": True}}


INTRO_DEFAULTS = {"detect": {"intro": True, "credits": False}}


@pytest.fixture(autouse=True)
def short_path_lock_slice(monkeypatch):
    """A worker waiting for another job's file asks whether to stop every 50 ms, not 0.5 s."""
    monkeypatch.setattr(pipeline_item, "_PATH_LOCK_SLICE_S", 0.05)
