"""One file through the pipeline: its owners, stages, clients, outcome and share queue."""

# ruff: noqa: F811 - imported fixtures

from __future__ import annotations

import os
import threading
from unittest.mock import ANY, MagicMock, patch

import pytest

from media_preview_generator.marker_types import Candidate, Marker, MarkerType, Source
from media_preview_generator.markers import (
    pipeline,
    pipeline_facts,
    pipeline_log,
    pipeline_setup,
    share,
)
from media_preview_generator.markers.audio.fingerprint import ChromaprintState
from media_preview_generator.markers.decide_model import DecisionStatus, TypeDecision
from media_preview_generator.markers.outcomes import (
    OUTCOME_KEYS,
    FileOutcome,
    ServerStatus,
    file_outcome,
)
from media_preview_generator.markers.pipeline import check_item, process_item
from media_preview_generator.markers.pipeline_context import LocalDetectorSpec
from media_preview_generator.markers.settings import load_global, validate_global
from media_preview_generator.markers.sources.online import LookupResult
from media_preview_generator.servers.base import Library, ServerType
from tests.markers.fakes import (
    FakeRegistry,
    ready_publisher,
)
from tests.markers.pipeline_helpers import (  # noqa: F401 - fixtures
    CHAPTERS_BOTH,
    CHAPTERS_OPENING,
    CREDITS_CH,
    DUR,
    END_CREDITS_CH,
    EPISODE_IDS,
    EPISODE_LIMITS,
    EXTRA_SUFFIXES,
    EXTRAS_FOLDERS,
    INTRO_CH,
    INTRO_ONLY,
    MOVIE_IDS,
    NEW_CUT,
    NO_DATA,
    OPENING_CH,
    TIDB_CREDITS,
    TIDB_INTRO,
    UNKNOWN_IDS,
    T,
    _clients,
    _ctx,
    _item,
    _media_root,
    _probe,
    _registry,
    _rows,
    _run,
    _state,
    capture_write_line,
    context_deps,
    detector_answer,
    patched_publisher_for,
    short_path_lock_slice,
    store_file,
)
from tests.markers.store_seeds import lock_marker


class TestOwners:
    # The ownership matrix (library, server, markers switch, Plex confirmation, sports, selection, exclusions) lives in
    # test_marker_ownership.py; these rows check how the pipeline uses the rule.
    def test_no_marker_owner_when_markers_are_off(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        reg.configs_by_id["plex-1"].markers.update({"enabled": False})
        ctx = _ctx(store, reg)
        out, probe = _run(ctx, media, {"plex-1": ready_publisher()})
        assert out.outcome_key == FileOutcome.NO_OWNERS.value
        assert out.publisher_rows == []
        probe.assert_not_called()
        assert store.get_file(media) is None  # nothing detected for a file without an enabled owner
        assert all(c.calls == [] for c in ctx.clients.values())

    def test_many_owners_each_get_a_row_in_registry_order(self, store, media):
        reg = _registry(media, ServerType.PLEX, ServerType.JELLYFIN, ServerType.EMBY)
        plex = ready_publisher()
        jf = ready_publisher("jellyfin_bridge", ("intro", "credits", "recap", "preview"))
        emby = ready_publisher("emby_bridge")
        publishers = {"plex-1": plex, "jellyfin-1": jf, "emby-1": emby}
        out, _ = _run(_ctx(store, reg), media, publishers, probe=_probe(CHAPTERS_BOTH))
        assert [(r["server_id"], r["server_type"], r["status"]) for r in out.publisher_rows] == [
            ("plex-1", "plex", ServerStatus.WRITTEN.value),
            ("jellyfin-1", "jellyfin", ServerStatus.WRITTEN.value),
            ("emby-1", "emby", ServerStatus.WRITTEN.value),
        ]
        for pub, sid in ((plex, "plex-1"), (jf, "jellyfin-1"), (emby, "emby-1")):
            assert pub.write.call_args.args == (f"item-{sid}", [INTRO_CH, CREDITS_CH])
        assert out.outcome_key == FileOutcome.PUBLISHED.value

    def test_owner_excluded_on_one_server_is_neither_read_nor_published_there(self, store, media):
        reg = _registry(media, ServerType.PLEX, ServerType.JELLYFIN)
        reg.configs_by_id["plex-1"].exclude_paths.append({"value": r"Rick and Morty", "type": "regex"})
        factory_calls = []

        def factory(server, cfg, **kw):
            factory_calls.append(cfg.id)
            return ready_publisher("jellyfin_bridge")

        with (
            patch.object(pipeline, "probe_media", return_value=_probe()),
            patched_publisher_for(side_effect=factory),
        ):
            out = check_item(_item(media), ctx=_ctx(store, reg))
        assert list(_rows(out)) == ["jellyfin-1"]
        assert factory_calls == ["jellyfin-1"]
        reg.get("jellyfin-1").get_media_segments.assert_called_once_with("item-jellyfin-1")
        reg.get("plex-1").get_markers.assert_not_called()
        reg.get("plex-1").resolve_remote_path_to_item_id.assert_not_called()

    def test_server_whose_client_could_not_be_built_is_not_an_owner(self, store, media):
        reg = _registry(media, ServerType.PLEX, ServerType.JELLYFIN)
        reg.get("plex-1")
        reg.servers_by_id["plex-1"] = None
        reg.get = lambda sid: reg.servers_by_id.get(sid) if sid == "plex-1" else FakeRegistry.get(reg, sid)
        jf = ready_publisher("jellyfin_bridge")
        out, _ = _run(_ctx(store, reg), media, {"jellyfin-1": jf}, probe=_probe(CHAPTERS_BOTH))
        assert [r["server_id"] for r in out.publisher_rows] == ["jellyfin-1"]

    def test_owner_with_markers_off_gets_no_row_while_the_other_publishes(self, store, media):
        reg = _registry(media, ServerType.PLEX, ServerType.JELLYFIN)
        reg.configs_by_id["plex-1"].markers["enabled"] = False
        jf = ready_publisher("jellyfin_bridge")
        out, _ = _run(_ctx(store, reg), media, {"jellyfin-1": jf}, probe=_probe(CHAPTERS_BOTH))
        assert [r["server_id"] for r in out.publisher_rows] == ["jellyfin-1"]
        assert out.outcome_key == FileOutcome.PUBLISHED.value
        assert store.get_publish_state(store.get_file(media).id, "plex-1") is None

    def test_markers_ownership_uses_every_matching_library(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        cfg = reg.configs_by_id["plex-1"]
        root = _media_root(media)
        cfg.libraries = [Library("1", "Media", (root,)), Library("2", "TV", (root + "/tv",))]
        cfg.markers["library_ids"] = ["2"]  # the inner library is ticked, the outer one overlaps it
        plex = ready_publisher()
        out, _ = _run(_ctx(store, reg), media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        assert [r["server_id"] for r in out.publisher_rows] == ["plex-1"]  # one row however many libraries match
        assert plex.write.call_args.args == ("item-plex-1", [INTRO_CH, CREDITS_CH])

    def test_server_markers_are_read_from_a_library_with_previews_off(self, store, media):
        reg = _registry(media, ServerType.PLEX, ServerType.JELLYFIN)
        jf_cfg = reg.configs_by_id["jellyfin-1"]
        jf_cfg.libraries = [Library("7", "TV", (_media_root(media),), enabled=False)]
        jf_cfg.markers["enabled"] = False
        _run(_ctx(store, reg), media, {"plex-1": ready_publisher()})
        reg.get("plex-1").get_markers.assert_called_once_with("item-plex-1", unknown_if_hidden=True, part_durations=ANY)
        reg.get("jellyfin-1").get_media_segments.assert_called_once_with("item-jellyfin-1")

    @pytest.mark.parametrize(
        ("stype", "prepare", "message"),
        [
            (ServerType.PLEX, lambda server: None, "Plex database not found"),
            (ServerType.JELLYFIN, lambda server: setattr(server.get_bridge_info, "return_value", None), "reach"),
            (
                ServerType.EMBY,
                lambda server: setattr(server.get_bridge_info, "return_value", {"installed": False, "features": []}),
                "Install the Media Preview Bridge for Emby plugin",
            ),
        ],
        ids=["plex-no-db", "jellyfin-unreachable", "emby-no-plugin"],
    )
    def test_real_publisher_factory_per_vendor(self, store, media, stype, prepare, message):
        reg = _registry(media, stype)
        server = reg.get(f"{stype.value}-1")
        prepare(server)
        with patch.object(pipeline, "probe_media", return_value=_probe(CHAPTERS_BOTH)):
            out = check_item(_item(media), ctx=_ctx(store, reg))
        row = out.publisher_rows[0]
        assert row["status"] == ServerStatus.SKIPPED.value and message in row["message"]
        assert out.outcome_key == FileOutcome.SKIPPED.value
        assert _state(store, media, f"{stype.value}-1").status == "skipped"
        if stype is ServerType.JELLYFIN:
            server.put_bridge_markers.assert_not_called()
        elif stype is ServerType.EMBY:
            server.put_emby_markers.assert_not_called()


class TestItemIdLookupScope:
    """Item ids are looked up in the libraries that hold the file, whatever their preview opt-in."""

    @pytest.mark.parametrize("previews", [False, True], ids=["previews-off", "previews-on"])
    @pytest.mark.parametrize("stype", [ServerType.PLEX, ServerType.JELLYFIN, ServerType.EMBY])
    def test_lookup_is_scoped_to_the_matching_libraries(self, store, media, stype, previews):
        reg = _registry(media, stype)
        sid = f"{stype.value}-1"
        root = _media_root(media)
        reg.configs_by_id[sid].libraries = [
            Library("1", "Movies", ("/elsewhere/movies",), enabled=True),
            Library("2", "TV Shows", (root,), enabled=previews),
            Library("3", "TV (4K)", (root,), enabled=previews),
        ]
        # No chapters: the evidence search reaches the server's own markers.
        _run(_ctx(store, reg), media, {sid: ready_publisher()}, probe=_probe())
        calls = reg.get(sid).resolve_remote_path_to_item_id.call_args_list
        assert [(c.args, c.kwargs) for c in calls] == [((media,), {"library_ids": ["2", "3"]})]

    def test_plex_markers_only_library_resolves_at_the_plex_boundary(self, store, media):
        from media_preview_generator.servers.plex import PlexServer

        reg = _registry(media, ServerType.PLEX)
        cfg = reg.configs_by_id["plex-1"]
        cfg.libraries = [
            Library("1", "Movies", ("/elsewhere/movies",), enabled=True),
            Library("2", "TV Shows", (_media_root(media),), enabled=False),  # Plex makes its own thumbnails here
        ]
        movies, tv = MagicMock(key=1, METADATA_TYPE="movie"), MagicMock(key=2, METADATA_TYPE="episode")
        episode = MagicMock(ratingKey=42)
        episode.media = [MagicMock(parts=[MagicMock(file=media)])]
        plex = MagicMock()
        plex.library.sections.return_value = [movies, tv]
        plex.fetchItems.side_effect = lambda ekey: [episode] if ekey.startswith("/library/sections/2/") else []
        server = PlexServer(cfg)
        server._plex = plex
        reg.servers_by_id["plex-1"] = server
        publisher = ready_publisher()
        out, _ = _run(_ctx(store, reg), media, {"plex-1": publisher}, probe=_probe(CHAPTERS_BOTH))
        assert _rows(out)["plex-1"]["status"] == ServerStatus.WRITTEN.value
        assert publisher.write.call_args.args == ("42", [INTRO_CH, CREDITS_CH])


EXTRA_SHAPES = [
    *(f"Toy Story (1995) {{tmdb-862}}/Toy Story (1995)-{suffix}.mkv" for suffix in EXTRA_SUFFIXES),
    *(f"Toy Story (1995) {{tmdb-862}}/{folder}/Making Of.mkv" for folder in EXTRAS_FOLDERS),
    "Rick and Morty (2013) {tvdb-275274}/Season 01/Extras/Rick and Morty (2013) - S01E01 - Animatic.mkv",
]


class TestExtras:
    """Trailers and other extras are never checked: no server has them as items, so they would wait and retry
    forever."""

    def _extra(self, tmp_path, shape):
        path = tmp_path / "media" / "movies" / shape
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 100)
        return str(path)

    @pytest.mark.parametrize("stage", ["check", "process"])
    @pytest.mark.parametrize("shape", EXTRA_SHAPES)
    def test_an_extra_is_skipped_before_any_probe_owner_lookup_or_publish(self, store, tmp_path, shape, stage):
        path = self._extra(tmp_path, shape)
        reg = _registry(path, ServerType.PLEX, ServerType.JELLYFIN)
        for sid in ("plex-1", "jellyfin-1"):
            reg.get(sid).resolve_remote_path_to_item_id.return_value = None  # like a real server: not an item
        clients = _clients()
        pubs = {"plex-1": ready_publisher(), "jellyfin-1": ready_publisher("jellyfin_bridge")}
        with patch.object(pipeline_facts, "owning_servers") as owners:
            out, probe = _run(_ctx(store, reg, clients=clients), path, pubs, probe=_probe(CHAPTERS_BOTH), stage=stage)
        assert (out.outcome_key, out.message) == (FileOutcome.SKIPPED.value, "Extras aren't checked for markers")
        assert not out.publisher_rows
        owners.assert_not_called()
        probe.assert_not_called()
        assert [c.calls for c in clients.values()] == [[], [], []]
        for sid, pub in pubs.items():
            pub.capability.assert_not_called()
            pub.write.assert_not_called()
            reg.get(sid).resolve_remote_path_to_item_id.assert_not_called()
        assert store.get_file(path) is None

    def test_the_episode_next_to_extras_is_still_published(self, store, media):
        season = os.path.dirname(media)
        trailer = os.path.join(season, "Rick and Morty (2013) - S01E01 - Pilot-trailer.mkv")
        featurette = os.path.join(season, "Featurettes", "Rick and Morty (2013) - S01E01 - Pilot.mkv")
        os.makedirs(os.path.dirname(featurette))
        for extra in (trailer, featurette):
            with open(extra, "wb") as f:
                f.write(b"x" * 100)
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        ctx = _ctx(store, reg)
        outcomes = {}
        with (
            patch.object(pipeline, "probe_media", return_value=_probe(CHAPTERS_BOTH)) as probe,
            patched_publisher_for(side_effect=lambda server, cfg, **kw: plex),
        ):
            for path in (trailer, media, featurette):
                outcomes[path] = check_item(_item(path), ctx=ctx).outcome_key
        assert outcomes == {
            trailer: FileOutcome.SKIPPED.value,
            media: FileOutcome.PUBLISHED.value,
            featurette: FileOutcome.SKIPPED.value,
        }
        assert [c.args[0] for c in probe.call_args_list] == [media]
        assert plex.write.call_args_list[0].args == ("item-plex-1", [INTRO_CH, CREDITS_CH])
        assert plex.write.call_args_list[0].kwargs["canonical_path"] == media
        assert plex.write.call_count == 1


class TestStages:
    def test_check_defers_to_worker_when_a_local_detector_can_help(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        detector = MagicMock(return_value=detector_answer())
        spec = LocalDetectorSpec(Source.SEASON_AUDIO, frozenset({T.INTRO}), detector)
        plex = ready_publisher()
        ctx = _ctx(store, reg, detectors=(spec,))
        out, _ = _run(ctx, media, {"plex-1": plex})
        assert out is None
        detector.assert_not_called()
        plex.write.assert_not_called()

    def test_check_does_not_defer_when_the_detector_types_are_decided(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        spec = LocalDetectorSpec(Source.SEASON_AUDIO, frozenset({T.INTRO}), MagicMock(return_value=detector_answer()))
        raw = {"sources": [{"id": "theintrodb", "enabled": True}], "detect": {"credits": False}}
        out, _ = _run(
            _ctx(store, reg, detectors=(spec,), settings_raw=raw),
            media,
            {"plex-1": ready_publisher()},
            probe=_probe(CHAPTERS_BOTH),
        )
        assert out.outcome_key == FileOutcome.PUBLISHED.value

    def test_detector_for_a_disabled_source_is_ignored(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        detector = MagicMock(return_value=detector_answer())
        spec = LocalDetectorSpec(Source.SEASON_AUDIO, frozenset({T.INTRO}), detector)
        raw = {"sources": [{"id": "season_audio", "enabled": False}]}
        out, _ = _run(_ctx(store, reg, detectors=(spec,), settings_raw=raw), media, {"plex-1": ready_publisher()})
        assert out is not None and out.outcome_key == FileOutcome.NO_MARKERS.value

    @pytest.mark.parametrize(
        ("raw", "percents"),
        [
            pytest.param({}, [0, 25, 25, 62.5, 100], id="both-read-the-file"),
            pytest.param({"sources": [{"id": "credits_text", "enabled": False}]}, [0, 50, 100], id="one-switched-off"),
        ],
    )
    def test_a_files_readers_share_one_bar(self, store, media, raw, percents):
        progress = MagicMock()

        def detect(_rec, *, progress_callback, **_kwargs):
            for percent in (0.0, 100.0):
                progress_callback(percent, 0.0, 60.0, None, None)
            return detector_answer()

        specs = (
            LocalDetectorSpec(Source.SEASON_AUDIO, frozenset({T.INTRO}), detect),
            LocalDetectorSpec(Source.CREDITS_TEXT, frozenset({T.CREDITS}), detect),
        )
        ctx = _ctx(store, _registry(media, ServerType.PLEX), detectors=specs, settings_raw=raw)
        _run(ctx, media, {"plex-1": ready_publisher()}, stage="process", progress_callback=progress)
        assert [call.args[0] for call in progress.call_args_list] == percents

    def test_process_forwards_worker_gpu_and_callbacks_to_detectors_and_lookups(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        detected = [Candidate(T.INTRO, 126_000, 158_000, Source.SEASON_AUDIO)]
        detector = MagicMock(return_value=detector_answer(*detected))
        spec = LocalDetectorSpec(Source.SEASON_AUDIO, frozenset({T.INTRO}), detector)
        clients = _clients(theintrodb=LookupResult("ok", (TIDB_INTRO,)))
        ctx = _ctx(store, reg, detectors=(spec,), clients=clients, settings_raw=INTRO_ONLY)
        plex = ready_publisher()
        cancel = MagicMock(return_value=False)
        pause = MagicMock(return_value=False)
        ctx.freeze_check = MagicMock(return_value=False)
        phase = MagicMock()
        progress = MagicMock()
        out, _ = _run(
            ctx,
            media,
            {"plex-1": plex},
            stage="process",
            gpu="NVIDIA",
            gpu_device_path="cuda:0",
            cancel_check=cancel,
            pause_check=pause,
            phase_callback=phase,
            progress_callback=progress,
        )
        (rec,), kwargs = detector.call_args
        assert rec.canonical_path == media and rec.duration_ms == DUR
        assert kwargs["ctx"] is ctx and kwargs["gpu"] == "NVIDIA" and kwargs["gpu_device_path"] == "cuda:0"
        assert kwargs["cancel_check"] is cancel
        # The only source that reads the file has the whole bar; a step fills half of it.
        kwargs["progress_callback"](100.0, 30.0, 60.0, "2.0x", 0.0)
        progress.assert_called_once_with(50.0, 30.0, 60.0, "2.0x", 0.0)
        # The phase reaches the worker row; the pipeline also keeps it for the detector's job log line.
        kwargs["phase_callback"]("Reading the credits…")
        phase.assert_called_with("Reading the credits…")
        # The job's own pause lets the running file finish; what freezes its ffmpeg is the job's freeze check.
        assert kwargs["pause_check"] is ctx.freeze_check and kwargs["pause_check"] is not pause
        assert clients["theintrodb"].calls[0]["cancel_check"] is cancel
        assert set(store.get_evidence(rec.id)) == {TIDB_INTRO, *detected}
        assert out.outcome_key == FileOutcome.PUBLISHED.value
        assert any("Looking up" in c.args[0] for c in phase.call_args_list)

    def test_forced_evidence_is_refreshed_once_across_check_and_worker(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        spec = LocalDetectorSpec(Source.SEASON_AUDIO, frozenset({T.INTRO}), MagicMock(return_value=detector_answer()))
        clients = _clients()
        ctx = _ctx(store, reg, detectors=(spec,), clients=clients, force=True)
        pubs = {"plex-1": ready_publisher()}
        assert _run(ctx, media, pubs)[0] is None
        out, probe = _run(ctx, media, pubs, stage="process")
        assert probe.call_count == 0
        assert [len(c.calls) for c in clients.values()] == [1, 1, 1]
        assert out.outcome_key == FileOutcome.NO_MARKERS.value

    def test_cancel_before_work(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        with patch.object(pipeline, "probe_media") as probe:
            out = check_item(_item(media), ctx=_ctx(store, reg), cancel_check=lambda: True)
        assert out.outcome_key == "failed" and "cancel" in out.message
        probe.assert_not_called()

    def test_cancel_after_reading_chapters_publishes_nothing(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        cancelled = threading.Event()
        plex = ready_publisher()

        def probe(path, *, ffprobe):
            cancelled.set()
            return _probe(CHAPTERS_BOTH)

        out, _ = _run(_ctx(store, reg), media, {"plex-1": plex}, probe_effect=probe, cancel_check=cancelled.is_set)
        assert out.outcome_key == FileOutcome.FAILED.value and "cancel" in out.message
        plex.write.assert_not_called()

    def test_pause_does_not_hold_the_worker(self, store, media):
        # A job paused by hand gives its workers back to previews, so a file in flight finishes instead of blocking;
        # detectors stop only on ctx.freeze_check (everything paused, or the job's schedule's stop time).
        reg = _registry(media, ServerType.PLEX)
        pause = MagicMock(return_value=True)
        out, _ = _run(
            _ctx(store, reg),
            media,
            {"plex-1": ready_publisher()},
            stage="process",
            probe=_probe(CHAPTERS_BOTH),
            pause_check=pause,
        )
        assert out.outcome_key == FileOutcome.PUBLISHED.value
        pause.assert_not_called()

    def test_cancel_while_reading_chapters_stops_before_asking_servers(self, store, ambiguous):
        reg = _registry(ambiguous, ServerType.JELLYFIN)
        cancelled = threading.Event()

        def probe(path, *, ffprobe):
            cancelled.set()
            return _probe(CHAPTERS_OPENING)

        pubs = {"jellyfin-1": ready_publisher("jellyfin_bridge")}
        out, _ = _run(_ctx(store, reg), ambiguous, pubs, probe_effect=probe, cancel_check=cancelled.is_set)
        assert out.message == "cancelled by user"
        reg.get("jellyfin-1").resolve_remote_path_to_item_id.assert_not_called()
        assert store.get_file(ambiguous) is None

    def test_cancel_during_the_last_source_publishes_nothing(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        cancelled = threading.Event()

        def plex_markers(item_id, **_kwargs):
            cancelled.set()
            return []

        reg.get("plex-1").get_markers.side_effect = plex_markers
        plex = ready_publisher()
        out, _ = _run(
            _ctx(store, reg),
            media,
            {"plex-1": plex},
            probe=_probe(CHAPTERS_BOTH[:3]),
            cancel_check=cancelled.is_set,
        )
        assert out.message == "cancelled by user"
        plex.write.assert_not_called()

    def test_file_changed_during_analysis_with_nothing_to_write_is_detected_again(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        stamps = iter([(7, 7)])

        def probe(path, *, ffprobe):
            for ns in stamps:
                os.utime(path, ns=ns)
            return _probe()

        out, probe_mock = _run(_ctx(store, reg), media, {"plex-1": ready_publisher()}, probe_effect=probe)
        assert probe_mock.call_count == 2
        assert store.get_file(media).mtime_ns == 7
        assert out.outcome_key == FileOutcome.NO_MARKERS.value

    def test_forced_check_that_fails_after_refreshing_does_not_refresh_again_on_the_worker(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        clients = _clients()
        ctx = _ctx(store, reg, clients=clients, force=True)
        with (
            patch.object(pipeline, "probe_media", return_value=_probe()) as probe,
            patched_publisher_for(side_effect=[RuntimeError("bad config"), ready_publisher()]),
        ):
            with pytest.raises(RuntimeError):
                check_item(_item(media), ctx=ctx)
            out = process_item(_item(media), ctx=ctx)
        assert probe.call_count == 1
        assert [len(c.calls) for c in clients.values()] == [1, 1, 1]
        assert out.outcome_key == FileOutcome.NO_MARKERS.value

    def test_detector_for_a_type_the_file_cant_have_does_not_defer(self, store, tmp_path):
        folder = tmp_path / "media" / "movies" / "Toy Story (1995) {tmdb-862}"
        folder.mkdir(parents=True)
        path = str(folder / "Toy Story (1995).mkv")
        open(path, "wb").close()
        reg = _registry(path, ServerType.PLEX)
        detector = MagicMock(return_value=detector_answer())
        spec = LocalDetectorSpec(Source.SEASON_AUDIO, frozenset({T.INTRO}), detector)
        out, _ = _run(_ctx(store, reg, detectors=(spec,)), path, {"plex-1": ready_publisher()})
        assert out is not None and out.outcome_key == FileOutcome.NO_MARKERS.value
        detector.assert_not_called()


def test_markers_for_path(store, media):
    assert pipeline_facts.markers_for_path(store, media) is None
    rec = store_file(store, media)
    assert pipeline_facts.markers_for_path(store, media) is None  # known file, never decided
    reg = _registry(media, ServerType.PLEX)
    _run(_ctx(store, reg), media, {"plex-1": ready_publisher()})
    assert pipeline_facts.markers_for_path(store, media) == {}  # decided: nothing to show
    lock_marker(store, rec.id, (Marker(T.INTRO, 5_000, 30_000, ("user",), locked=True),))
    assert pipeline_facts.markers_for_path(store, media) == {
        T.INTRO: (Marker(T.INTRO, 5_000, 30_000, ("user",), locked=True),)
    }


@pytest.mark.parametrize("change", ["replaced", "removed"])
def test_markers_for_path_of_a_version_changed_on_disk_since_it_was_decided_is_unknown(store, media, change):
    # Its stored decisions describe the old file, so they must not help another version's publish agree.
    reg = _registry(media, ServerType.PLEX)
    _run(_ctx(store, reg), media, {"plex-1": ready_publisher()}, probe=_probe(CHAPTERS_BOTH))
    assert pipeline_facts.markers_for_path(store, media) == {T.INTRO: (INTRO_CH,), T.CREDITS: (CREDITS_CH,)}
    if change == "replaced":
        with open(media, "wb") as f:
            f.write(b"z" * 300)
    else:
        os.remove(media)
    assert pipeline_facts.markers_for_path(store, media) is None


class TestClientsAndContext:
    def test_build_clients_for_enabled_online_sources_only(self):
        from media_preview_generator.markers.sources.introdb import IntroDbClient
        from media_preview_generator.markers.sources.theintrodb import TheIntroDbClient

        raw = {
            "sources": [{"id": "theintrodb", "enabled": True, "api_key": "k-123"}, {"id": "skipdb", "enabled": False}]
        }
        clients = pipeline_setup.build_clients(load_global(validate_global(raw, None)[0]))
        assert set(clients) == {"theintrodb", "introdb"}
        assert isinstance(clients["theintrodb"], TheIntroDbClient) and isinstance(clients["introdb"], IntroDbClient)
        assert clients["theintrodb"]._api_key == "k-123"

    @pytest.mark.parametrize(
        "enabled",
        [("theintrodb", "introdb", "skipdb"), ("skipdb",), ()],
        ids=["all", "skipdb-only", "none"],
    )
    def test_build_clients_matrix(self, enabled):
        from media_preview_generator.markers.sources.skipdb import SkipDbClient

        raw = {"sources": [{"id": sid, "enabled": sid in enabled} for sid in ("theintrodb", "introdb", "skipdb")]}
        clients = pipeline_setup.build_clients(load_global(validate_global(raw, None)[0]))
        assert set(clients) == set(enabled)
        assert "skipdb" not in enabled or isinstance(clients["skipdb"], SkipDbClient)

    def test_build_context_uses_live_settings_store_and_ffprobe(self, store, context_deps):
        settings = context_deps.settings.return_value
        context_deps.clients.return_value = {"introdb": "client"}
        config = MagicMock(ffmpeg_path="/usr/lib/jellyfin-ffmpeg/ffmpeg")
        registry = MagicMock()
        with patch.object(pipeline_setup, "ffprobe_path_for", return_value="/x/ffprobe") as ffprobe_for:
            ctx = pipeline_setup.build_context(registry=registry, config=config, priority=3, force=True)
        ffprobe_for.assert_called_once_with("/usr/lib/jellyfin-ffmpeg/ffmpeg")
        context_deps.clients.assert_called_once_with(settings, store)
        assert (ctx.registry, ctx.config, ctx.settings, ctx.store) == (registry, config, settings, store)
        assert (ctx.priority(), ctx.force, ctx.ffprobe, ctx.clients) == (3, True, "/x/ffprobe", {"introdb": "client"})
        assert ctx.local_detectors == ()
        assert ctx.recheck_empty_server_markers is False

    def test_build_context_passes_on_check_servers_rereading_empty_answers(self, context_deps):
        config = MagicMock(ffmpeg_path=None)
        ctx = pipeline_setup.build_context(
            registry=MagicMock(), config=config, priority=3, recheck_empty_server_markers=True
        )
        assert ctx.recheck_empty_server_markers is True

    def test_build_context_reads_a_callable_priority_live(self, context_deps):
        live = {"priority": 3}
        config = MagicMock(ffmpeg_path=None)
        ctx = pipeline_setup.build_context(registry=MagicMock(), config=config, priority=lambda: live["priority"])
        live["priority"] = 1
        assert ctx.priority() == 1

    @pytest.mark.parametrize(
        ("state", "found", "warning"),
        [
            (ChromaprintState.AVAILABLE, "/usr/lib/jellyfin-ffmpeg/ffmpeg", None),
            (ChromaprintState.ABSENT, None, "this FFmpeg has no chromaprint support"),
            (ChromaprintState.UNKNOWN, None, "FFmpeg didn't answer the chromaprint check"),
        ],
        ids=["available", "absent", "unknown"],
    )
    def test_build_context_records_the_chromaprint_state_and_registers_season_audio_only_when_available(
        self, context_deps, loguru_caplog, state, found, warning
    ):
        context_deps.chromaprint_state.return_value = state
        context_deps.chromaprint_ffmpeg.return_value = found
        config = MagicMock(ffmpeg_path="/usr/local/bin/ffmpeg")
        ctx = pipeline_setup.build_context(registry=MagicMock(), config=config, priority=3)
        context_deps.chromaprint_state.assert_called_once_with("/usr/local/bin/ffmpeg")
        assert all(c.args == ("/usr/local/bin/ffmpeg",) for c in context_deps.chromaprint_ffmpeg.call_args_list)
        assert ctx.chromaprint is state
        assert [s.source for s in ctx.local_detectors] == ([Source.SEASON_AUDIO] if found else [])
        messages = {"this FFmpeg has no chromaprint support", "FFmpeg didn't answer the chromaprint check"}
        assert {m for m in messages if m in loguru_caplog.text} == ({warning} if warning else set())

    def test_decision_order_ranks_each_rider_right_after_its_switch(self):
        raw = {"sources": [{"id": "server_markers"}, {"id": "season_audio"}, {"id": "chapters"}]}
        order = pipeline_facts.decision_order(load_global(validate_global(raw, None)[0]))
        assert order[:5] == ("server_markers", "server_markers_imported", "season_audio", "season_audio_previous",
                             "chapters")  # fmt: skip
        off = {"sources": [{"id": "season_audio", "enabled": False}]}
        assert "season_audio_previous" not in pipeline_facts.decision_order(load_global(validate_global(off, None)[0]))


W, U, S, A, F, N = (
    ServerStatus.WRITTEN,
    ServerStatus.UP_TO_DATE,
    ServerStatus.SKIPPED,
    ServerStatus.WAITING,
    ServerStatus.FAILED,
    ServerStatus.NONE,
)


@pytest.mark.parametrize(
    ("statuses", "expected"),
    [
        # Every status alone and every pair for two owners. The waiting rows here wait for the item's other versions:
        # no retry is queued for them.
        ({W}, FileOutcome.PUBLISHED),
        ({U}, FileOutcome.UP_TO_DATE),
        ({S}, FileOutcome.SKIPPED),
        ({A}, FileOutcome.WAITING),
        ({F}, FileOutcome.FAILED),
        ({N}, FileOutcome.NO_MARKERS),
        (set(), FileOutcome.NO_MARKERS),
        ({W, U}, FileOutcome.PUBLISHED),
        ({W, S}, FileOutcome.PUBLISHED),
        ({W, A}, FileOutcome.WAITING),  # Jellyfin written, Jellyfin 12.0 hasn't indexed the file
        ({W, F}, FileOutcome.PARTLY_FAILED),  # a broken write isn't hidden behind the server that took it
        ({W, N}, FileOutcome.PUBLISHED),
        ({U, S}, FileOutcome.UP_TO_DATE),
        ({U, A}, FileOutcome.WAITING),  # Jellyfins up to date, Plex waiting for the versions
        ({U, F}, FileOutcome.PARTLY_FAILED),
        ({U, N}, FileOutcome.UP_TO_DATE),
        ({S, A}, FileOutcome.WAITING),
        ({S, F}, FileOutcome.FAILED),
        ({S, N}, FileOutcome.NO_MARKERS),
        ({A, F}, FileOutcome.FAILED),
        ({A, N}, FileOutcome.WAITING),
        ({F, N}, FileOutcome.FAILED),
        # Three owners: one waiting or failed server still decides the file.
        ({W, U, A}, FileOutcome.WAITING),
        ({W, A, F}, FileOutcome.PARTLY_FAILED),
        ({U, S, N}, FileOutcome.UP_TO_DATE),
    ],
)
def test_file_outcome_precedence(statuses, expected):
    assert file_outcome({s.value for s in statuses}) is expected


def test_the_file_result_names_its_sources_as_the_job_log_does():
    decided = TypeDecision(
        MarkerType.CREDITS,
        DecisionStatus.DECIDED,
        (Marker(MarkerType.CREDITS, 1_250_000, 1_300_000, ("credits_text", "server_markers")),),
        None,
        "sources agree",
    )
    off = TypeDecision(MarkerType.INTRO, DecisionStatus.DISABLED, (), None, "off")
    decisions = {mtype: off for mtype in MarkerType} | {MarkerType.CREDITS: decided}
    text = pipeline_log.decisions_summary(decisions, frozenset({MarkerType.CREDITS}))
    assert text.endswith("(credit text, server markers)")


def test_outcome_keys_are_every_file_outcome_in_order():
    assert OUTCOME_KEYS == (
        "markers_published",
        "markers_up_to_date",
        "markers_waiting",
        "markers_skipped",
        "markers_left_to_job",
        "markers_none",
        "markers_no_owners",
        "skipped_file_not_found",
        "skipped_source_gone",
        "failed",
        "partly_failed",
    )


class TestShareQueue:
    """A file's confident markers are queued for TheIntroDB at the end of a check, only while sharing is on."""

    SHARING = {
        "sources": [{"id": "theintrodb", "enabled": True, "api_key": "k", "share": True, "share_mode": "sure"}],
    }
    SERVER_IDS = {
        "kind": "episode",
        "tmdb": "60625",
        "imdb": None,
        "tvdb": "275274",
        "season": 1,
        "episode": 1,
        "episode_tvdb": "9001",
        "episode_order": None,
        "multi_episode": False,
    }

    def _check(self, store, media, server_type=ServerType.PLEX, settings_raw=None, reg=None, server_ids=None):
        reg = reg or _registry(media, server_type)
        sid = f"{server_type.value}-1"
        reg.get(sid).get_external_ids.return_value = server_ids or self.SERVER_IDS
        ctx = _ctx(store, reg, settings_raw=settings_raw or self.SHARING)
        out, _ = _run(ctx, media, {sid: ready_publisher(sid)}, probe=_probe(CHAPTERS_BOTH))
        return out, reg

    @pytest.mark.parametrize("server_type", [ServerType.PLEX, ServerType.EMBY, ServerType.JELLYFIN])
    def test_a_chapter_marker_is_queued_with_the_servers_episode_identity(self, store, media, server_type):
        self._check(store, media, server_type)
        rows = store.share_rows(store.get_file(media).id)
        assert set(rows) == {T.INTRO, T.CREDITS}
        intro = rows[T.INTRO]
        assert (intro.status, intro.start_ms, intro.end_ms) == ("waiting", 126_771, 157_068)
        assert (intro.episode_tvdb, intro.mapping, intro.season, intro.episode) == ("9001", None, 1, 1)
        assert (intro.tvdb, intro.tmdb) == ("275274", None)
        assert intro.log_title.startswith("Rick and Morty")
        assert rows[T.CREDITS].end_ms is None

    def test_queue_shares_passes_the_server_identity(self, store, media):
        self._check(store, media, server_ids={**self.SERVER_IDS, "episode_order": "dvd"})
        intro = store.share_rows(store.get_file(media).id)[T.INTRO]
        assert (intro.ids.tvdb, intro.episode_tvdb, intro.mapping) == ("275274", "9001", "dvd")

    def test_a_server_without_an_episode_id_queues_nothing(self, store, media):
        self._check(store, media, server_ids={**self.SERVER_IDS, "episode_tvdb": None})
        assert store.share_rows(store.get_file(media).id) == {}

    def test_ref_is_free_only_when_the_server_already_answered(self, store, media):
        seen = []
        real = share.queue_file

        def spy(*args, **kwargs):
            seen.append(kwargs["ref_is_free"])
            return real(*args, **kwargs)

        with patch.object(share, "queue_file", side_effect=spy):
            _, reg = self._check(store, media)
            self._check(store, media, reg=reg)
        assert seen == [True, False]  # the rerun didn't ask the server, so a ref would cost a request

    def _read_calls(self, store, media, server_ids):
        reg = _registry(media, ServerType.PLEX)
        reg.get("plex-1").get_external_ids.return_value = server_ids
        clients = _clients()
        _run(_ctx(store, reg, clients=clients), media, {"plex-1": ready_publisher()}, probe=_probe(CHAPTERS_BOTH))
        return clients["theintrodb"].calls

    def test_the_read_is_pinned_to_the_episode_id_when_the_server_has_one(self, store, media):
        (call,) = self._read_calls(store, media, {**self.SERVER_IDS, "episode_order": "dvd"})
        assert call["tvdb_episode_id"] == "9001"

    def test_an_episode_id_equal_to_the_series_id_is_not_pinned(self, store, media):
        ids = {**self.SERVER_IDS, "episode_tvdb": self.SERVER_IDS["tvdb"]}
        (call,) = self._read_calls(store, media, ids)
        assert "tvdb_episode_id" not in call

    def test_a_skipped_order_clears_the_files_saved_theintrodb_answer(self, store, media):
        self._read_calls(store, media, {**self.SERVER_IDS, "episode_tvdb": None})
        rec = store.get_file(media)
        assert store.evidence_fetched_at(rec.id, Source.THEINTRODB) is not None
        store.replace_evidence(rec.id, Source.THEINTRODB, [Candidate(T.INTRO, 1, 9, Source.THEINTRODB)], version=99)
        self._read_calls(store, media, {**self.SERVER_IDS, "episode_tvdb": None, "episode_order": "dvd"})
        rows = [r for r in store.evidence_rows(rec.id) if r.source is Source.THEINTRODB and r.origin == ""]
        assert all(r.type is None for r in rows)

    @pytest.mark.parametrize("order", ["dvd", "absolute", "tmdbAiring", "mystery", "?"])
    def test_a_non_default_order_without_an_episode_id_skips_the_read(self, store, media, order):
        ids = {**self.SERVER_IDS, "episode_tvdb": None, "episode_order": order}
        assert self._read_calls(store, media, ids) == []

    def test_the_default_order_without_an_episode_id_reads_as_before(self, store, media):
        (call,) = self._read_calls(store, media, {**self.SERVER_IDS, "episode_tvdb": None})
        assert "tvdb_episode_id" not in call

    def test_nothing_is_queued_when_sharing_is_off(self, store, media):
        self._check(store, media, settings_raw={"sources": [{"id": "theintrodb", "enabled": True, "api_key": "k"}]})
        assert store.share_rows(store.get_file(media).id) == {}

    def test_a_rerun_of_an_unchanged_file_does_not_ask_the_server_again(self, store, media):
        _, reg = self._check(store, media)
        asked = reg.get("plex-1").get_external_ids.call_count
        self._check(store, media, reg=reg)
        assert reg.get("plex-1").get_external_ids.call_count == asked

    def test_a_queue_error_leaves_the_outcome_alone(self, store, media):
        with patch.object(share, "queue_file", side_effect=RuntimeError("boom")):
            out, _ = self._check(store, media)
        assert out.outcome_key == FileOutcome.PUBLISHED.value

    def test_unchanged_file_queued_when_sharing_turned_on(self, store, media):
        self._check(store, media, settings_raw={"sources": [{"id": "theintrodb", "enabled": True, "api_key": "k"}]})
        assert store.share_rows(store.get_file(media).id) == {}
        self._check(store, media)
        assert set(store.share_rows(store.get_file(media).id)) == {T.INTRO, T.CREDITS}
