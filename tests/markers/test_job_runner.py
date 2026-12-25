"""Intro & Credits job runner: file selection, the job thread, delegation from the preview runner and restarts."""

import json
import os
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, PropertyMock, call, patch

import pytest

from media_preview_generator.job_kinds import JOB_KIND_INTRO_CREDITS, JOB_KIND_PREVIEWS
from media_preview_generator.jobs import admission, group_runtime
from media_preview_generator.markers import job_runner
from media_preview_generator.markers.decide import DecisionStatus, TypeDecision
from media_preview_generator.markers.models import FileIdentity, Marker, MarkerType, Source
from media_preview_generator.markers.outcomes import FileOutcome
from media_preview_generator.markers.source_counts import DecidedByTally
from media_preview_generator.markers.store import MarkerStore
from media_preview_generator.processing.types import ProcessableItem
from media_preview_generator.scan_filters import ScanFilters
from media_preview_generator.servers.base import Library, ServerConfig, ServerType
from media_preview_generator.web.jobs import JobStatus
from media_preview_generator.web.routes import _helpers
from media_preview_generator.web.routes import job_runner as preview_runner
from tests.markers.fakes import FakeRegistry, server_config
from tests.retry_slot_fakes import retry_slot_of


def _fake_listing(paths=lambda cfg: [], failures=()):
    """A stand-in for ``orchestrator._enumerate_items_for_servers`` that lists ``paths(cfg)`` on each server.

    Returns:
        The stand-in, and a dict that receives the kwargs each server id was listed with.
    """
    seen: dict[str, dict] = {}

    def enumerate_items(candidates, *, enumerate_one, cancel_check=None, label, progress_callback=None):
        def list_paths(cfg, **kw):
            seen[cfg.id] = kw
            return [ProcessableItem(path, cfg.id) for path in paths(cfg)]

        processor = MagicMock()
        processor.list_canonical_paths.side_effect = list_paths
        pairs = [(cfg, item) for cfg in candidates for item in enumerate_one(processor, cfg)]
        return pairs, list(failures)

    return enumerate_items, seen


class TestBuildItems:
    def test_file_paths_are_resolved_expanded_deduped_and_season_sorted(self, tmp_path):
        season = tmp_path / "tv" / "Show" / "Season 01"
        season.mkdir(parents=True)
        for name in ("S01E02.mkv", "S01E01.mkv"):
            (season / name).write_bytes(b"x")
        other = tmp_path / "tv" / "Another" / "Season 01"
        other.mkdir(parents=True)
        (other / "S01E01.mkv").write_bytes(b"x")
        reg = FakeRegistry(
            {
                "jf-1": server_config(
                    "jf-1", ServerType.JELLYFIN, libraries=[Library("1", "TV", (str(tmp_path / "tv"),), enabled=False)]
                )
            }
        )
        cfg = {
            "file_paths": [str(season), str(season / "S01E01.mkv"), str(other / "S01E01.mkv")],
            "webhook_item_id_hints": {str(other / "S01E01.mkv"): {"jf-1": "abc"}},
        }
        with patch(
            "media_preview_generator.jobs.orchestrator._resolve_webhook_path_to_canonical",
            side_effect=lambda p, configs, log_resolution=True: (p, []),
        ) as resolve:
            items, warnings, _sent = job_runner.build_items(cfg, registry=reg)
        assert [i.canonical_path for i in items] == [
            str(other / "S01E01.mkv"),
            str(season / "S01E01.mkv"),
            str(season / "S01E02.mkv"),
        ]
        assert items[0].item_id_by_server == {"jf-1": "abc"} and items[1].item_id_by_server == {}
        assert [i.title for i in items] == ["S01E01.mkv", "S01E01.mkv", "S01E02.mkv"]
        assert warnings == []
        assert all(c.kwargs.get("log_resolution") is False for c in resolve.call_args_list)
        # Resolved against every library: the preview opt-in plays no part in Intro & Credits ownership.
        for c in resolve.call_args_list:
            assert [(cfg.id, [(lib.id, lib.enabled) for lib in cfg.libraries]) for cfg in c.args[1]] == [
                ("jf-1", [("1", True)])
            ]

    @pytest.mark.parametrize("key", ["decide_again", "online_recheck", "version_rerun"])
    def test_job_of_a_retired_type_builds_nothing_and_lists_no_library(self, key):
        reg = FakeRegistry({"jf-1": server_config("jf-1", ServerType.JELLYFIN)})
        with patch("media_preview_generator.jobs.orchestrator._enumerate_items_for_servers") as enumerate_items:
            items, warnings, sent = job_runner.build_items({key: True}, registry=reg)
        assert items == [] and sent == {}
        assert warnings == ["This job type was retired; nothing to do"]
        enumerate_items.assert_not_called()

    def test_two_sender_paths_of_one_file_give_one_item_with_both_senders_item_ids(self):
        # A Sonarr and a Plex webhook for the same episode joined one follow-up: each sender's path maps to one file.
        reg = FakeRegistry({"jf-1": server_config("jf-1", ServerType.JELLYFIN)})
        cfg = {
            "file_paths": ["/sonarr/tv/Show/S01E01.mkv", "/plex/tv/Show/S01E01.mkv"],
            "webhook_item_id_hints": {
                "/sonarr/tv/Show/S01E01.mkv": {"jf-1": "jf-item"},
                "/plex/tv/Show/S01E01.mkv": {"plex-1": "4242", "jf-1": "other"},
            },
        }
        with patch(
            "media_preview_generator.jobs.orchestrator._resolve_webhook_path_to_canonical",
            return_value=("/media/tv/Show/S01E01.mkv", []),
        ):
            items, _, sent = job_runner.build_items(cfg, registry=reg)
        assert [(i.canonical_path, i.item_id_by_server) for i in items] == [
            ("/media/tv/Show/S01E01.mkv", {"jf-1": "jf-item", "plex-1": "4242"})  # the first sender's id wins a clash
        ]
        assert sent == {"/media/tv/Show/S01E01.mkv": "/sonarr/tv/Show/S01E01.mkv"}

    def test_file_paths_are_resolved_to_the_canonical_local_path(self):
        reg = FakeRegistry({"jf-1": server_config("jf-1", ServerType.JELLYFIN)})
        with patch(
            "media_preview_generator.jobs.orchestrator._resolve_webhook_path_to_canonical",
            return_value=("/media/tv/Show/S01E01.mkv", []),
        ):
            items, _, _sent = job_runner.build_items(
                {"file_paths": ["/data/tv/Show/S01E01.mkv"], "webhook_item_id_hints": {}}, registry=reg
            )
        assert [(i.canonical_path, i.server_id) for i in items] == [("/media/tv/Show/S01E01.mkv", "")]

    def test_explicit_libraries_are_enumerated_per_server_with_their_ids(self):
        reg = FakeRegistry(
            {
                "plex-1": server_config(
                    "plex-1",
                    ServerType.PLEX,
                    libraries=[Library("1", "TV", ("/media/tv",), enabled=False), Library("2", "Films", ("/m",))],
                ),
                "jf-1": server_config("jf-1", ServerType.JELLYFIN),
            }
        )
        fake_enumerate, seen = _fake_listing(
            lambda cfg: [f"/media/{cfg.id}/a.mkv"], failures=[("JF-1", "TimeoutError: slow")]
        )
        cancel, progress = MagicMock(return_value=False), MagicMock()
        cfg = {"libraries": [{"server_id": "plex-1", "library_id": "1"}, {"server_id": "plex-1", "library_id": "2"}]}
        with patch(
            "media_preview_generator.jobs.orchestrator._enumerate_items_for_servers", side_effect=fake_enumerate
        ) as enum:
            items, warnings, _sent = job_runner.build_items(
                cfg, registry=reg, cancel_check=cancel, progress_callback=progress
            )
        assert list(seen) == ["plex-1"]
        assert all(lib.enabled for cfg in enum.call_args.args[0] for lib in cfg.libraries), (
            "preview opt-in must not filter"
        )
        filters = seen["plex-1"].pop("filters")
        assert filters == ScanFilters(now=filters.now) and not filters.active
        assert seen["plex-1"] == {
            "library_ids": ["1", "2"],
            "sort_by": None,
            "cancel_check": cancel,
            "progress_callback": progress,
        }
        assert (
            enum.call_args.kwargs["cancel_check"] is cancel and enum.call_args.kwargs["progress_callback"] is progress
        )
        assert [i.canonical_path for i in items] == ["/media/plex-1/a.mkv"]
        assert warnings == ["Couldn't list JF-1: TimeoutError: slow"]

    @pytest.mark.parametrize("sort_by", [None, "default", "newest", "oldest", "random"])
    def test_a_listing_keeps_the_picked_order_else_groups_each_season(self, sort_by):
        reg = FakeRegistry(
            {"plex-1": server_config("plex-1", ServerType.PLEX, libraries=[Library("1", "TV", ("/m",))])}
        )
        a1, a2, b1, b2 = "/m/A/S01/e1.mkv", "/m/A/S01/e2.mkv", "/m/B/S01/e1.mkv", "/m/B/S01/e2.mkv"
        listed = [a1, b2, a2, b1, a1]
        fake_enumerate, seen = _fake_listing(lambda cfg: listed)

        shuffled = MagicMock(side_effect=lambda seq: seq.reverse())
        with (
            patch("media_preview_generator.jobs.orchestrator._enumerate_items_for_servers", side_effect=fake_enumerate),
            patch.object(job_runner.random, "Random", return_value=MagicMock(shuffle=shuffled)),
        ):
            items, _, _ = job_runner.build_items({"libraries": []}, registry=reg, sort_by=sort_by)
        paths = [i.canonical_path for i in items]
        assert seen["plex-1"]["sort_by"] == sort_by
        assert shuffled.called == (sort_by == "random")
        expected = {"random": [a1, b1, a2, b2], "newest": [a1, b2, a2, b1], "oldest": [a1, b2, a2, b1]}
        assert paths == expected.get(sort_by, [a1, a2, b1, b2])

    def test_library_enumeration_honours_the_jobs_scan_filters_but_explicit_paths_ignore_them(self):
        reg = FakeRegistry(
            {"plex-1": server_config("plex-1", ServerType.PLEX, libraries=[Library("1", "TV", ("/m",))])}
        )
        fake_enumerate, seen = _fake_listing()

        cfg = {
            "libraries": [{"server_id": "plex-1", "library_id": "1"}],
            "added_filter": "last_days",
            "added_last_days": 7,
            "latest_seasons": 2,
            "movie_year_from": 2020,
            "movie_year_to": None,
        }
        with patch(
            "media_preview_generator.jobs.orchestrator._enumerate_items_for_servers", side_effect=fake_enumerate
        ):
            job_runner.build_items(cfg, registry=reg)

        filters = seen["plex-1"]["filters"]
        assert (filters.added_filter, filters.added_last_days, filters.latest_seasons) == ("last_days", 7, 2)
        assert (filters.movie_year_from, filters.movie_year_to, filters.active) == (2020, None, True)

    def test_selected_libraries_outside_the_markers_selection_are_skipped_with_a_warning(self):
        reg = FakeRegistry(
            {
                "jf-1": server_config(
                    "jf-1",
                    ServerType.JELLYFIN,
                    libraries=[Library("tv", "TV Shows", ("/media/tv",)), Library("sp", "Sports", ("/media/sp",))],
                ),
                "jf-2": server_config(
                    "jf-2",
                    ServerType.JELLYFIN,
                    markers={"enabled": True, "library_ids": ["kids"]},
                    libraries=[Library("films", "Films", ("/media/films",)), Library("kids", "Kids", ("/m/k",))],
                ),
            }
        )
        fake_enumerate, seen = _fake_listing()

        cfg = {
            "libraries": [
                {"server_id": "jf-1", "library_id": "tv"},
                {"server_id": "jf-1", "library_id": "sp"},
                {"server_id": "jf-1", "library_id": "gone"},
                {"server_id": "jf-2", "library_id": "films"},
            ]
        }
        with patch(
            "media_preview_generator.jobs.orchestrator._enumerate_items_for_servers", side_effect=fake_enumerate
        ):
            _items, warnings, _sent = job_runner.build_items(cfg, registry=reg)
        assert {sid: kw["library_ids"] for sid, kw in seen.items()} == {"jf-1": ["tv"]}
        assert warnings == [
            "Skipped Sports: Intro & Credits isn't on for it",
            "Skipped gone: Intro & Credits isn't on for it",
            "Skipped Films: Intro & Credits isn't on for it",
        ]

    def test_no_selection_enumerates_only_marker_libraries_on_servers_with_markers_on(self):
        reg = FakeRegistry(
            {
                "plex-1": server_config(
                    "plex-1",
                    ServerType.PLEX,
                    libraries=[
                        Library("1", "TV Shows", ("/media/tv",), enabled=False),
                        Library("2", "Sports", ("/media/sports",)),
                    ],
                ),
                "jf-1": server_config("jf-1", ServerType.JELLYFIN, markers={"enabled": False}),
                "emby-1": server_config("emby-1", ServerType.EMBY, enabled=False),
                "emby-2": server_config(
                    "emby-2", ServerType.EMBY, libraries=[Library("9", "Sports", ("/media/sports",))]
                ),
            }
        )
        fake_enumerate, seen = _fake_listing()

        with patch(
            "media_preview_generator.jobs.orchestrator._enumerate_items_for_servers", side_effect=fake_enumerate
        ) as enum:
            items, warnings, _sent = job_runner.build_items({}, registry=reg)
        assert [c.id for c in enum.call_args.args[0]] == ["plex-1"]
        assert {sid: kw["library_ids"] for sid, kw in seen.items()} == {"plex-1": ["1"]}
        assert items == [] and warnings == []

    @pytest.mark.parametrize(
        ("servers", "expected_warning"),
        [
            ({"jf-1": server_config("jf-1", ServerType.JELLYFIN, markers={"enabled": False})}, "turned off on JF-1"),
            ({"jf-1": server_config("jf-1", ServerType.JELLYFIN, enabled=False)}, "JF-1 is disabled"),
            ({}, "jf-1 is no longer configured"),
        ],
    )
    def test_selected_library_on_a_server_that_cant_take_markers_is_skipped_with_a_warning(
        self, servers, expected_warning
    ):
        with patch(
            "media_preview_generator.jobs.orchestrator._enumerate_items_for_servers", return_value=([], [])
        ) as enum:
            items, warnings, _sent = job_runner.build_items(
                {"libraries": [{"server_id": "jf-1", "library_id": "1"}]}, registry=FakeRegistry(servers)
            )
        assert enum.call_args.args[0] == []
        assert items == []
        assert len(warnings) == 1 and expected_warning in warnings[0]

    @pytest.mark.parametrize("previews_on", [True, False], ids=["previews-on", "previews-off"])
    @pytest.mark.parametrize("sender_view", [True, False], ids=["sender-path", "local-path"])
    def test_file_paths_resolve_to_the_local_file_whatever_the_library_preview_setting(
        self, tmp_path, previews_on, sender_view
    ):
        # Jellyfin "Anime": Intro & Credits on, previews on or off; Sonarr sends /data/..., the app reads <tmp>/media.
        from media_preview_generator.markers.ownership import marker_matches

        episode = tmp_path / "media" / "anime" / "Show" / "Show - S01E01.mkv"
        episode.parent.mkdir(parents=True)
        episode.write_bytes(b"x")
        cfg = ServerConfig(
            id="jf-1",
            type=ServerType.JELLYFIN,
            name="JF",
            enabled=True,
            url="http://jf",
            auth={},
            libraries=[Library("a", "Anime", ("/jfmedia/anime",), enabled=previews_on)],
            path_mappings=[
                {"remote_prefix": "/jfmedia", "local_prefix": str(tmp_path / "media"), "webhook_prefixes": ["/data"]}
            ],
            markers={"enabled": True, "library_ids": None},
        )
        reg = FakeRegistry({"jf-1": cfg})
        raw = "/data/anime/Show/Show - S01E01.mkv" if sender_view else str(episode)

        items, warnings, sent = job_runner.build_items({"file_paths": [raw]}, registry=reg)

        assert [i.canonical_path for i in items] == [str(episode)]
        assert sent == {str(episode): raw}
        assert list(marker_matches(items[0].canonical_path, reg.configs())) == ["jf-1"]
        assert warnings == []

    def test_a_cancelled_job_builds_no_items_from_a_folder(self, tmp_path):
        season = tmp_path / "tv" / "Show" / "Season 01"
        season.mkdir(parents=True)
        (season / "S01E01.mkv").write_bytes(b"x")
        reg = FakeRegistry({"jf-1": server_config("jf-1", ServerType.JELLYFIN)})

        items, _warnings, sent = job_runner.build_items(
            {"file_paths": [str(tmp_path / "tv" / "Show")]}, registry=reg, cancel_check=lambda: True
        )

        assert items == [] and sent == {}

    def test_enumerated_duplicates_keep_the_first_item(self):
        reg = FakeRegistry({"jf-1": server_config("jf-1", ServerType.JELLYFIN)})
        first = ProcessableItem("/media/tv/S/a.mkv", "jf-1", {"jf-1": "x"})
        with patch(
            "media_preview_generator.jobs.orchestrator._enumerate_items_for_servers",
            return_value=([(None, first), (None, ProcessableItem("/media/tv/S/a.mkv", "jf-1"))], []),
        ):
            items, _, _sent = job_runner.build_items({}, registry=reg)
        assert items == [first]


def _item(path="/m/a.mkv"):
    return ProcessableItem(canonical_path=path, server_id="")


@pytest.fixture
def env(monkeypatch):
    # These unit cases exercise marker lifecycle after capacity admission. Real
    # group waiting/parking is covered by the dedicated dispatcher lifecycle tests.
    monkeypatch.setattr(job_runner, "wait_for_capacity", MagicMock(return_value=True))
    monkeypatch.setattr(job_runner, "runtime_capacity", lambda kind: {"open": 1})
    monkeypatch.setattr(group_runtime, "refresh_worker_groups", MagicMock(return_value=False))
    jm = MagicMock()
    jm.retry_slot = retry_slot_of(jm)
    job = MagicMock(id="j1", kind=JOB_KIND_INTRO_CREDITS, priority=3, paused=False, config={"libraries": []})
    jm.get_job.return_value = job
    jm.is_cancellation_requested.return_value = False
    jm.is_pause_requested.return_value = False
    jm.get_file_results.return_value = []
    jm.get_running_jobs.return_value = []
    monkeypatch.setattr(job_runner, "get_job_manager", lambda: jm)
    sm = MagicMock(processing_paused=False)
    sm.get.return_value = "INFO"
    monkeypatch.setattr(job_runner, "get_settings_manager", lambda: sm)
    gate = MagicMock()
    gate.acquire.return_value = True
    monkeypatch.setattr(job_runner, "get_job_gate", lambda: gate)
    config = MagicMock(ffmpeg_path="/usr/bin/ffmpeg")
    monkeypatch.setattr(job_runner, "load_config", lambda: config)
    registry = MagicMock()
    monkeypatch.setattr(job_runner, "_build_multi_server_registry", lambda: registry)
    gpus = [("nvidia", "/dev/nvidia0", {"workers": 1})]
    for module in (job_runner, preview_runner):
        monkeypatch.setattr(module, "_build_selected_gpus", lambda settings, **kw: gpus)
    ctx = MagicMock()
    ctx.take_missing.return_value = 0
    monkeypatch.setattr(job_runner, "build_context", MagicMock(return_value=ctx))
    # The real checks start ffmpeg and the text detection helper.
    monkeypatch.setattr(job_runner, "run_detector_checks", MagicMock())
    handlers = MagicMock()
    kind_handlers = MagicMock(return_value=handlers)
    monkeypatch.setattr(job_runner, "kind_handlers", kind_handlers)
    dispatcher = MagicMock()
    dispatcher.worker_pool._policies = None
    tracker = MagicMock(priority=3)
    tracker.done_event = threading.Event()  # a MagicMock's is_set() is truthy and would fake "job finished"
    tracker.wait.return_value = True
    tracker.get_result.return_value = {
        "completed": 1,
        "failed": 0,
        "total": 1,
        "cancelled": False,
        "outcome": {"markers_published": 1},
    }
    dispatcher.submit_items.return_value = tracker
    get_dispatcher = MagicMock(return_value=dispatcher)
    monkeypatch.setattr(job_runner, "get_or_create_dispatcher", get_dispatcher)
    monkeypatch.setattr(job_runner, "time", SimpleNamespace(sleep=MagicMock(side_effect=AssertionError("slept"))))
    return SimpleNamespace(
        jm=jm,
        job=job,
        sm=sm,
        gate=gate,
        config=config,
        registry=registry,
        gpus=gpus,
        ctx=ctx,
        handlers=handlers,
        kind_handlers=kind_handlers,
        dispatcher=dispatcher,
        tracker=tracker,
        get_dispatcher=get_dispatcher,
        build_context=job_runner.build_context,
    )


class TestRun:
    def _run(self, items=None, warnings=None):
        from media_preview_generator.markers import reconcile

        items = [_item()] if items is None else items
        listing = reconcile.CheckServersListing(list(items), list(warnings or []))
        with (
            patch.object(job_runner, "build_items", return_value=(items, warnings or [], {})) as build,
            patch.object(reconcile, "check_servers_listing", return_value=listing) as self.listing,
        ):
            job_runner.run_intro_credits_job("j1")
        return build

    def test_submits_items_with_kind_handlers_and_job_priority_then_completes(self, env):
        items = [_item("/m/a.mkv"), _item("/m/b.mkv")]
        build = self._run(items, ["Couldn't list X"])

        assert build.call_args.args == (env.job.config,)
        assert build.call_args.kwargs["registry"] is env.registry
        env.get_dispatcher.assert_called_once_with(env.config, env.gpus)
        kwargs = env.dispatcher.submit_items.call_args.kwargs
        assert kwargs["job_id"] == "j1" and kwargs["items"] == items
        assert kwargs["config"] is env.config and kwargs["registry"] is env.registry
        assert kwargs["kind"] == JOB_KIND_INTRO_CREDITS and kwargs["handlers"] is env.handlers
        assert kwargs["priority"] == 3
        assert kwargs["carried_outcome"] == {}
        assert set(kwargs["callbacks"]) == {"progress_callback", "worker_callback", "cancel_check", "pause_check"}
        env.kind_handlers.assert_called_once_with(env.ctx)
        ctx_kwargs = env.build_context.call_args.kwargs
        assert ctx_kwargs["registry"] is env.registry and ctx_kwargs["config"] is env.config
        assert ctx_kwargs["force"] is False
        env.gate.acquire.assert_called_once()
        assert env.gate.acquire.call_args.kwargs["priority"] == 3
        env.jm.start_job.assert_called_once_with("j1")
        env.jm.set_job_outcome.assert_called_once_with("j1", {"markers_published": 1})
        env.jm.complete_job.assert_called_once_with("j1", warning="Couldn't list X")
        env.gate.release.assert_called_once_with()

    def test_the_detector_checks_run_before_the_job_takes_a_gate_slot(self, env, monkeypatch):
        # The first job of a process pays for them (ffmpeg listing its muxers, up to 30 s of the text detection
        # check): a job that holds a slot meanwhile keeps another job out for nothing. build_context, after the gate,
        # reads the answers each check keeps for the process.
        order = []
        checks = MagicMock(side_effect=lambda ffmpeg_path: order.append(("checks", ffmpeg_path)))
        monkeypatch.setattr(job_runner, "run_detector_checks", checks)
        env.gate.acquire.side_effect = lambda **kw: order.append("gate") or True
        env.build_context.side_effect = lambda **kw: order.append("context") or env.ctx
        self._run()
        assert order == [("checks", None), "gate", "context"]

    def test_a_job_waiting_for_its_slot_is_seen_waiting_as_it_starts_and_on_every_wait_tick(self, env):
        # A restart ages a job waiting for a slot by the downtime only (JobManager.note_slot_wait, throttled there):
        # the runner says so as it starts waiting and on each tick of the wait.
        order = []
        env.jm.note_slot_wait.side_effect = lambda job_id: order.append(("seen", job_id))

        def acquire(*, on_wait, **kwargs):
            order.append("gate")
            on_wait(3)
            return True

        env.gate.acquire.side_effect = acquire
        self._run()
        assert order == [("seen", "j1"), "gate", ("seen", "j1")]

    def test_a_job_cancelled_while_waiting_for_its_slot_has_still_only_run_the_checks(self, env, monkeypatch):
        checks = MagicMock()
        monkeypatch.setattr(job_runner, "run_detector_checks", checks)
        env.gate.acquire.return_value = False
        self._run()
        checks.assert_called_once_with(None)
        env.build_context.assert_not_called()
        env.jm.cancel_job.assert_called_once_with("j1")

    @pytest.mark.parametrize(
        ("all_paused", "job_paused", "by_schedule", "frozen"),
        [
            (True, False, False, True),  # Pause all, quiet hours
            (False, True, True, True),  # the job's schedule's stop time
            (False, True, False, False),  # the job paused by hand: its running file finishes
            (True, True, False, True),  # paused by hand while everything is paused too
            (False, False, False, False),
        ],
        ids=["pause-all", "schedule-stop-time", "job-paused-by-hand", "both", "running"],
    )
    def test_what_freezes_a_running_files_ffmpeg(self, env, all_paused, job_paused, by_schedule, frozen):
        from media_preview_generator.web.jobs import PAUSED_BY_SCHEDULE

        self._run()
        freeze_check = env.ctx.freeze_check
        env.sm.processing_paused = all_paused
        env.jm.is_pause_requested.return_value = job_paused
        env.job.paused = job_paused
        env.job.config = {**env.job.config, **({PAUSED_BY_SCHEDULE: True} if by_schedule else {})}
        assert freeze_check() is frozen

    def test_each_gpus_decode_check_starts_in_the_background_when_the_pool_is_built(self, env, monkeypatch):
        env.ctx.local_detectors = (
            SimpleNamespace(source=Source.SEASON_AUDIO),
            SimpleNamespace(source=Source.CREDITS_TEXT),
        )
        order = []
        env.get_dispatcher.side_effect = lambda *a: order.append("pool") or env.dispatcher
        started = MagicMock(side_effect=lambda gpus, ffmpeg: order.append(("checks", list(gpus), ffmpeg)) or [])
        monkeypatch.setattr(job_runner.decode_check, "start_checks", started)
        env.dispatcher.submit_items.side_effect = lambda **kw: order.append("submit") or env.tracker
        self._run()
        assert order == ["pool", ("checks", [("nvidia", "/dev/nvidia0")], "/usr/bin/ffmpeg"), "submit"]

    def test_a_job_without_credit_text_detection_starts_no_decode_check(self, env, monkeypatch):
        env.ctx.local_detectors = (SimpleNamespace(source=Source.SEASON_AUDIO),)
        started = MagicMock(return_value=[])
        monkeypatch.setattr(job_runner.decode_check, "start_checks", started)
        self._run()
        started.assert_not_called()

    def test_the_shared_worker_pool_is_the_running_jobs_pool(self, env):
        # POST /api/jobs/<id>/workers/add and /remove act on the running job's pool; with only Intro & Credits jobs
        # running nothing else registers one, and those routes would answer 409.
        order = []
        env.jm.set_active_worker_pool.side_effect = lambda job_id, pool: order.append(("pool", job_id, pool))
        env.dispatcher.submit_items.side_effect = lambda **kw: order.append("submit") or env.tracker
        self._run()
        assert order == [("pool", "j1", env.dispatcher.worker_pool), "submit"]

    def test_the_shared_pool_is_resized_to_the_saved_cpu_count_before_items_go_in(self, env):
        # The job's config was read before the files were listed; a CPU count saved in between, while no pool
        # existed yet, only reaches the pool here. It runs after the pool is registered, so a save that lands
        # later finds the pool itself.
        env.sm.cpu_threads = 4
        order = []
        env.jm.set_active_worker_pool.side_effect = lambda job_id, pool: order.append("pool")
        env.dispatcher.worker_pool.reconcile_cpu_workers.side_effect = lambda n: order.append(("cpu", n))
        env.dispatcher.submit_items.side_effect = lambda **kw: order.append("submit") or env.tracker
        self._run()
        assert order == ["pool", ("cpu", 4), "submit"]

    def test_the_saved_cpu_count_is_read_and_applied_under_the_settings_lock(self, env):
        # A save landing between the read and the resize would otherwise be undone by this job's stale count, so
        # the read itself must come after the lock is taken, not just the resize.
        order = []
        type(env.sm).cpu_threads = PropertyMock(side_effect=lambda: order.append("read") or 4)
        env.sm.locked.return_value.__enter__.side_effect = lambda *a: order.append("lock")
        env.sm.locked.return_value.__exit__.side_effect = lambda *a: order.append("unlock")
        env.dispatcher.worker_pool.reconcile_cpu_workers.side_effect = lambda n: order.append(("cpu", n))
        self._run()
        assert order == ["lock", "read", ("cpu", 4), "unlock"]

    def test_the_saved_gpu_config_is_read_and_applied_under_the_settings_lock(self, env, monkeypatch):
        # Read and applied under the lock, so a save landing in between isn't undone. Detection never runs under the
        # lock; its list is read again afterwards, for GPUs that a late check found in between.
        env.sm.cpu_threads = 2
        order = []
        late = [{"type": "nvidia", "device": "/dev/nvidia0"}]
        lists = [[], late, late]

        def ensure_gpu_cache():
            order.append("detect")
            return lists.pop(0)

        def build_selected_gpus(settings, detected=None):
            order.append(("gpus read", detected))
            return env.gpus

        monkeypatch.setattr(_helpers, "_ensure_gpu_cache", ensure_gpu_cache)
        monkeypatch.setattr(preview_runner, "_build_selected_gpus", build_selected_gpus)
        env.sm.locked.return_value.__enter__.side_effect = lambda *a: order.append("lock")
        env.sm.locked.return_value.__exit__.side_effect = lambda *a: order.append("unlock")
        env.dispatcher.worker_pool.reconcile_gpu_workers.side_effect = lambda gpus: order.append(("gpu", gpus))
        env.dispatcher.worker_pool.reconcile_cpu_workers.side_effect = lambda n: order.append(("cpu", n))
        self._run()
        fitted = [("gpu", env.gpus), ("cpu", 2), "unlock", "detect"]
        assert env.get_dispatcher.call_args.args == (env.config, env.gpus)
        assert order == ["detect", "lock", ("gpus read", []), *fitted, "lock", ("gpus read", late), *fitted]

    def test_an_empty_gpu_selection_leaves_gpu_workers_alone_and_still_resizes_cpu(self, env, monkeypatch):
        # No enabled GPU at job start (or none detected) must not strip the pool's GPU workers here.
        env.sm.cpu_threads = 3
        monkeypatch.setattr(preview_runner, "_build_selected_gpus", lambda settings, **kw: [])
        self._run()
        env.dispatcher.worker_pool.reconcile_gpu_workers.assert_not_called()
        env.dispatcher.worker_pool.reconcile_cpu_workers.assert_called_once_with(3)

    @pytest.mark.parametrize(("force", "expected"), [(True, True), (False, False), (None, False), ("", False)])
    def test_force_from_job_config_reaches_the_pipeline_context(self, env, force, expected):
        env.job.config = {"libraries": [], "force": force}
        self._run()
        assert env.build_context.call_args.kwargs["force"] is expected

    def test_the_files_a_run_marked_missing_are_one_line_of_the_jobs_log(self, env, loguru_caplog):
        env.ctx.take_missing.return_value = 3
        self._run()
        assert "3 files are missing from disk; they're left out of Intro & Credits jobs until they come back" in (
            loguru_caplog.text
        )

    def test_nothing_marked_missing_logs_no_line(self, env, loguru_caplog):
        self._run()
        assert "missing from disk" not in loguru_caplog.text

    def test_no_warnings_completes_cleanly(self, env):
        self._run()
        env.jm.complete_job.assert_called_once_with("j1", warning=None)

    @pytest.mark.parametrize(
        ("config", "items", "swept"),
        [
            ({}, None, True),
            ({"reconcile": True}, None, True),
            ({}, [], True),
            ({"retry_attempt": 1, "file_paths": ["/m/a.mkv"]}, None, False),
            ({"verify": True, "file_paths": ["/m/a.mkv"]}, None, False),
        ],
        ids=["library", "check-servers", "no-files", "retry", "verify"],
    )
    def test_a_job_sweeps_the_fingerprint_cache_when_it_ends_unless_it_follows_another(self, env, config, items, swept):
        env.job.config = {"libraries": [], **config}
        server_configs = [MagicMock(name="plex-config")]
        env.registry.configs.return_value = server_configs
        with patch.object(job_runner, "start_fingerprint_sweep", return_value=True) as sweep:
            self._run(items)
        # The job's server configs give the deleted-file sweep that runs first its disk roots.
        assert sweep.call_args_list == ([call(env.ctx.store, configs=server_configs)] if swept else [])
        assert env.jm.complete_job.call_count == 1

    def test_the_cleanup_starts_after_the_slot_is_back_and_outside_the_jobs_log(self, env):
        from media_preview_generator.jobs.worker import is_job_thread_for

        seen = []
        sweep = MagicMock(
            side_effect=lambda store, **_kw: seen.append(
                (env.gate.release.called, is_job_thread_for(threading.get_ident(), "j1"))
            )
        )
        with patch.object(job_runner, "start_fingerprint_sweep", sweep):
            self._run()
        assert seen == [(True, False)]

    def test_a_cancelled_job_starts_no_sweep(self, env):
        env.tracker.get_result.return_value = {**env.tracker.get_result.return_value, "cancelled": True}
        with patch.object(job_runner, "start_fingerprint_sweep") as sweep:
            self._run()
        env.jm.cancel_job.assert_called_once_with("j1")
        sweep.assert_not_called()

    def test_a_sweep_that_cant_start_leaves_the_completed_job_alone(self, env):
        with patch.object(job_runner, "start_fingerprint_sweep", side_effect=RuntimeError("can't start new thread")):
            self._run()
        env.jm.complete_job.assert_called_once_with("j1", warning=None)
        env.gate.release.assert_called_once_with()

    def test_a_sweep_blocked_on_the_file_system_holds_neither_the_job_nor_its_slot(self, env, tmp_path, monkeypatch):
        from media_preview_generator.markers.audio import fingerprint as fpmod

        monkeypatch.setattr(job_runner, "start_fingerprint_sweep", fpmod.start_fingerprint_sweep)
        monkeypatch.setattr(fpmod, "_sweep_started_at", None)
        monkeypatch.setattr(fpmod, "SWEEP_MIN_GAP_S", 0.0)  # only the running sweep can keep a second one out
        store = MarkerStore(str(tmp_path / "markers.db"))
        env.ctx.store = store
        media = tmp_path / "Season 01" / "S01E01.mkv"
        media.parent.mkdir()
        media.write_bytes(b"x")
        rec = store.upsert_file(FileIdentity(str(media), 1, 1), duration_ms=300_000, season_key=None, is_movie=False)
        store.set_fingerprint(rec.id, size=1, mtime_ns=1, window="intro", start_s=0.0, length_s=105.0, algorithm=1,
                              points=b"")  # fmt: skip
        entered, unblock, real_stat = threading.Event(), threading.Event(), os.stat

        def stat(path, *args, **kwargs):  # a hard-mounted share that stalls: no error, no answer
            if str(path) == str(media):
                entered.set()
                unblock.wait(10)
            return real_stat(path, *args, **kwargs)

        sweeping_at_release = []
        env.gate.release.side_effect = lambda: sweeping_at_release.append(fpmod._SWEEP_LOCK.locked())
        try:
            with (
                patch.object(fpmod.os, "stat", side_effect=stat),
                patch.object(store, "fingerprint_checks", wraps=store.fingerprint_checks) as listed,
            ):
                self._run()
                assert entered.wait(5) and fpmod._SWEEP_LOCK.locked()  # the sweep is stuck in os.stat; the job returned
                env.jm.complete_job.assert_called_once_with("j1", warning=None)
                assert sweeping_at_release == [False]  # the slot was given back before the sweep started
                self._run()  # the next job completes too, and starts no second sweep
                assert env.jm.complete_job.call_count == 2 and sweeping_at_release == [False, True]
                assert listed.call_count == 1
                unblock.set()
                assert fpmod._SWEEP_LOCK.acquire(timeout=5)
                fpmod._SWEEP_LOCK.release()
        finally:
            unblock.set()
            store.close()

    @pytest.mark.parametrize(
        ("outcome", "warnings", "expected"),
        [
            ({"markers_published": 2, "failed": 0}, [], {"warning": None}),
            ({"markers_published": 2, "failed": 0}, ["Couldn't list X"], {"warning": "Couldn't list X"}),
            ({"markers_published": 2, "markers_none": 1, "failed": 1}, [], {"warning": "1 file(s) failed"}),
            (
                {"markers_up_to_date": 1, "failed": 2},
                ["Couldn't list X"],
                {"warning": "2 file(s) failed | Couldn't list X"},
            ),
            ({"markers_published": 0, "failed": 3}, [], {"error": "All 3 file(s) failed. See the Files panel."}),
            (
                {"markers_published": 0, "failed": 3},
                ["Couldn't list X"],
                {"error": "All 3 file(s) failed. See the Files panel. | Couldn't list X"},
            ),
            ({"markers_published": 0, "failed": 0}, [], {"warning": None}),
            # The preview runner's rule (web/routes/job_runner.py all_not_found): a job whose files are all missing
            # from disk, with no retry waiting for them, is red, not green.
            (
                {"skipped_file_not_found": 3},
                [],
                {"error": "All 3 file(s) weren't found on disk. See each file's reason in the Files panel."},
            ),
            (
                {"skipped_file_not_found": 2, "failed": 1},
                ["Couldn't list X"],
                {"error": "All 3 file(s) failed or weren't found on disk. See the Files panel. | Couldn't list X"},
            ),
            # One file found is a job that did something: the missing ones are its rows, as before.
            ({"skipped_file_not_found": 2, "markers_up_to_date": 1}, [], {"warning": None}),
        ],
        ids=[
            "none-failed",
            "none-failed-warnings",
            "some-failed",
            "some-failed-warnings",
            "all-failed",
            "all-failed-warnings",
            "nothing-counted",
            "all-missing",
            "all-missing-or-failed",
            "some-missing",
        ],
    )
    def test_completion_is_red_when_every_file_failed_and_amber_when_some_did(self, env, outcome, warnings, expected):
        env.tracker.get_result.return_value = {**env.tracker.get_result.return_value, "outcome": outcome}
        self._run([_item("/m/a.mkv"), _item("/m/b.mkv"), _item("/m/c.mkv")], warnings)
        env.jm.complete_job.assert_called_once_with("j1", **expected)
        env.jm.set_job_outcome.assert_called_once_with("j1", outcome)

    def test_pipeline_priority_follows_live_priority_changes(self, env):
        self._run()
        priority = env.build_context.call_args.kwargs["priority"]
        assert callable(priority) and priority() == 3
        env.job.priority = 1  # the user raises the running job to High
        assert priority() == 1

    def test_priority_changed_while_submitting_is_applied_to_the_tracker(self, env):
        def submit(**kwargs):
            env.job.priority = 1  # route updates the job before this tracker is registered
            return env.tracker

        env.dispatcher.submit_items.side_effect = submit
        self._run()
        env.dispatcher.update_job_priority.assert_called_once_with("j1", 1)

    def test_unchanged_priority_is_not_pushed_again(self, env):
        self._run()
        env.dispatcher.update_job_priority.assert_not_called()

    def test_gate_is_acquired_at_the_priority_in_force_when_the_job_starts(self, env):
        env.job.priority = 1
        self._run()
        assert env.gate.acquire.call_args.kwargs["priority"] == 1
        env.gate.release.assert_called_once_with()
        assert env.dispatcher.submit_items.call_args.kwargs["priority"] == 1

    def test_pause_check_honours_slot_job_and_global_pause(self, env):
        seen = {}

        def during_wait(timeout=None):
            pause_check = env.dispatcher.submit_items.call_args.kwargs["callbacks"]["pause_check"]
            for job_flag, global_flag in ((False, False), (True, False), (False, True), (True, True)):
                env.jm.is_pause_requested.return_value = job_flag
                env.sm.processing_paused = global_flag
                seen[(job_flag, global_flag)] = pause_check()
            env.jm.is_pause_requested.return_value = False
            env.sm.processing_paused = False
            return True

        env.tracker.wait.side_effect = during_wait
        self._run()
        assert seen == {(False, False): False, (True, False): True, (False, True): True, (True, True): True}

    def test_callbacks_report_progress_and_workers_to_the_job(self, env):
        def during_wait(timeout=None):
            callbacks = env.dispatcher.submit_items.call_args.kwargs["callbacks"]
            callbacks["progress_callback"](1, 4, "Looking up markers…")
            callbacks["worker_callback"](
                [
                    {
                        "worker_id": 0,
                        "worker_type": "GPU",
                        "worker_name": "GPU 0",
                        "status": "busy",
                        "current_title": "Intro & Credits · a.mkv",
                        "remaining_time": 90,
                        "current_phase": "Reading chapters…",
                    }
                ]
            )
            assert callbacks["cancel_check"]() is False
            return True

        env.tracker.wait.side_effect = during_wait
        self._run()
        env.jm.update_progress.assert_any_call(
            "j1", percent=25.0, processed_items=1, total_items=4, current_item="Looking up markers…"
        )
        key, status = env.jm.update_worker_status.call_args.args
        assert key == "GPU_0" and status.current_phase == "Reading chapters…" and status.eta
        env.jm.prune_worker_statuses.assert_called_once_with({"GPU_0"})
        env.jm.emit_worker_statuses.assert_called_once()

    def test_worker_callback_carries_the_cpu_fallback_state(self, env):
        def during_wait(timeout=None):
            env.dispatcher.submit_items.call_args.kwargs["callbacks"]["worker_callback"](
                [
                    {
                        "worker_id": 0,
                        "worker_type": "GPU",
                        "worker_name": "GPU 0",
                        "status": "idle",
                        "current_title": "",
                        "fallback_active": True,
                        "fallback_reason": "GPU processing failed (exit code 255)",
                        "fallback_title": "Intro & Credits · a.mkv",
                    }
                ]
            )
            return True

        env.tracker.wait.side_effect = during_wait
        self._run()
        _key, status = env.jm.update_worker_status.call_args.args
        assert status.fallback_active is True
        assert status.fallback_reason == "GPU processing failed (exit code 255)"
        assert status.fallback_title == "Intro & Credits · a.mkv"

    def test_marker_callback_preserves_other_jobs_chapter_progress_through_socket(self, env, tmp_path, monkeypatch):
        from media_preview_generator.jobs.dispatcher import JobDispatcher
        from media_preview_generator.jobs.worker import WorkerPool
        from media_preview_generator.web.jobs import JobManager

        emitted = []
        delivered = threading.Event()

        def capture(event, data, namespace):
            if event == "worker_update":
                assert namespace == "/jobs"
                emitted.append(data)
                delivered.set()

        manager = JobManager(str(tmp_path), socketio=SimpleNamespace(emit=capture))
        pool = WorkerPool(cpu_workers=2, gpu_workers=0, selected_gpus=[])
        dispatcher = JobDispatcher(pool)
        for method in ("update_worker_status", "prune_worker_statuses", "emit_worker_statuses"):
            monkeypatch.setattr(env.jm, method, getattr(manager, method))
        preview, marker = pool._snapshot_workers()
        preview.is_busy = marker.is_busy = True
        preview.current_job_id = "preview-job"
        marker.current_job_id = "j1"
        preview.current_task = "/media/movie-a.mkv"
        marker.current_task = "/media/episode.mkv"
        marker.media_title = "Episode"
        marker.current_phase = "Fingerprinting audio…"

        def during_wait(timeout=None):
            callback = env.dispatcher.submit_items.call_args.kwargs["callbacks"]["worker_callback"]
            for title, processed, total, stage in (
                ("Movie A", 2, 6, "extracting"),
                ("Movie A", 4, 6, "extracting"),
                ("Movie B", 0, 0, "preparing"),
                ("Movie B", 1, 3, "extracting"),
            ):
                preview.media_title = title
                preview.current_task = f"/media/{title.lower().replace(' ', '-')}.mkv"
                preview.current_phase = "Chapter thumbnails for Plex…"
                snapshot = {"stage": stage, "processed": processed, "total": total, "ready": processed, "failed": 0}
                preview.chapter_progress = snapshot
                delivered.clear()
                callback(dispatcher._build_worker_statuses())
                assert delivered.wait(2), "Worker update never reached the SocketIO emitter"
                rows = emitted[-1]["workers"]
                assert rows[0]["current_title"] == title
                assert rows[0]["chapter_progress"] == snapshot
                assert rows[0]["ffmpeg_started"] is False
                assert rows[1]["current_phase"] == "Fingerprinting audio…"
                assert rows[1]["chapter_progress"] is None
                assert manager.get_worker_statuses()[0].to_dict()["chapter_progress"] == snapshot
            preview.is_busy = False
            delivered.clear()
            callback(dispatcher._build_worker_statuses())
            assert delivered.wait(2)
            assert emitted[-1]["workers"][0]["chapter_progress"] is None
            assert emitted[-1]["workers"][0]["current_title"] == ""
            return True

        env.tracker.wait.side_effect = during_wait
        try:
            self._run()
            assert len(emitted) == 5
        finally:
            preview.is_busy = marker.is_busy = False
            pool.shutdown()
            manager.close()

    def test_file_results_are_recorded_on_this_job(self, env):
        with patch.object(job_runner, "set_file_result_callback") as set_cb:
            self._run()
        callback = set_cb.call_args_list[0].args[0]
        assert set_cb.call_args_list[0].kwargs == {"job_id": "j1"}
        callback("/m/a.mkv", "markers_published", "1 marker(s)", "Lookup", servers=[{"id": "jf-1"}])
        env.jm.record_file_result.assert_called_once_with(
            "j1",
            "/m/a.mkv",
            "markers_published",
            "1 marker(s)",
            "Lookup",
            servers=[{"id": "jf-1"}],
            server_messages=True,
        )

    def test_each_file_result_updates_the_jobs_decided_by_counts(self, env):
        env.ctx.decided_by = DecidedByTally()
        with patch.object(job_runner, "set_file_result_callback") as set_cb:
            self._run()
        callback = set_cb.call_args_list[0].args[0]
        # The pipeline counts a file before its result reaches the job.
        env.ctx.decided_by.add({MarkerType.CREDITS: "credits_text"})
        env.jm.set_marker_sources.reset_mock()

        callback("/m/a.mkv", "markers_published", "", "Lookup", servers=[])

        env.jm.set_marker_sources.assert_called_once_with("j1", {"credits": {"credits_text": 1}})

    def test_the_finished_job_stores_the_final_counts_after_every_file(self, env):
        # Worker threads store their snapshots in any order, so the last per-file one may be stale.
        env.ctx.decided_by = DecidedByTally()
        env.tracker.get_result.side_effect = lambda: (
            env.ctx.decided_by.add({MarkerType.INTRO: "chapters"}),
            {"completed": 1, "failed": 0, "total": 1, "cancelled": False, "outcome": {"markers_published": 1}},
        )[1]

        self._run()

        assert env.jm.set_marker_sources.call_args_list[-1] == call("j1", {"intro": {"chapters": 1}})
        stored_at = env.jm.method_calls.index(call.set_marker_sources("j1", {"intro": {"chapters": 1}}))
        completed_at = next(i for i, c in enumerate(env.jm.method_calls) if c[0] == "complete_job")
        assert stored_at < completed_at

    def test_the_slot_is_given_back_once_the_files_are_submitted_and_a_pause_never_touches_the_gate(
        self, env, monkeypatch
    ):
        from media_preview_generator.web.job_gate import JobGate

        gate = JobGate()
        monkeypatch.setattr(job_runner, "get_job_gate", lambda: gate)
        state = {"paused": False}
        env.jm.is_pause_requested.side_effect = lambda jid: state["paused"]
        steps = []

        def during_wait(timeout=None):
            pause_check = env.dispatcher.submit_items.call_args.kwargs["callbacks"]["pause_check"]
            steps.append(len(steps))
            assert gate.snapshot()[0] == 0, "start-up is over: no slot is held while the files run"
            if len(steps) == 1:
                state["paused"] = True
                assert pause_check() is True
                return False
            state["paused"] = False
            assert pause_check() is False
            return True

        env.tracker.wait.side_effect = during_wait
        self._run()
        assert steps == [0, 1]
        assert gate.snapshot()[0] == 0
        env.jm.complete_job.assert_called_once_with("j1", warning=None)

    def test_cancel_while_paused_waits_for_the_dispatcher_without_retaking_a_slot(self, env):
        state = {"paused": False}
        env.jm.is_pause_requested.side_effect = lambda jid: state["paused"]
        calls = []

        def during_wait(timeout=None):
            calls.append(len(calls))
            if len(calls) == 1:
                state["paused"] = True
                return False
            if len(calls) == 2:
                # Cancelling clears the job's pause flag (JobManager.cancel_job).
                env.jm.is_cancellation_requested.return_value = True
                state["paused"] = False
                return False
            env.tracker.get_result.return_value = {**env.tracker.get_result.return_value, "cancelled": True}
            return True

        env.tracker.wait.side_effect = during_wait
        self._run()
        env.gate.acquire.assert_called_once()
        env.gate.release.assert_called_once_with()
        env.jm.complete_job.assert_not_called()

    def test_a_job_with_a_follows_label_never_waits_for_the_job_it_names(self, env, monkeypatch):
        from media_preview_generator.web.jobs import JobStatus

        env.job.config = {"follows_job_id": "prev-1"}
        preview = MagicMock(status=JobStatus.RUNNING, progress=SimpleNamespace(retry_eta=None))
        env.jm.get_job.side_effect = lambda jid: preview if jid == "prev-1" else env.job
        monkeypatch.setattr(job_runner, "time", SimpleNamespace(sleep=MagicMock(side_effect=AssertionError("waited"))))
        self._run()
        env.dispatcher.submit_items.assert_called_once()
        env.jm.complete_job.assert_called_once_with("j1", warning=None)

    @pytest.mark.parametrize("others_running", [True, False])
    def test_teardown_clears_per_job_state(self, env, others_running):
        env.jm.get_running_jobs.return_value = [MagicMock()] if others_running else []
        with (
            patch.object(job_runner, "set_file_result_callback") as set_cb,
            patch.object(job_runner, "clear_failures") as clear_failures,
        ):
            self._run()
        env.jm.clear_pause_flag.assert_called_once_with("j1")
        env.jm.clear_cancellation_flag.assert_called_once_with("j1")
        env.jm.clear_active_worker_pool.assert_called_once_with("j1")
        assert set_cb.call_args_list[-1].args == (None,) and set_cb.call_args_list[-1].kwargs == {"job_id": "j1"}
        clear_failures.assert_called_once()
        assert env.jm.clear_worker_statuses.called is (not others_running)

    def test_job_failure_bucket_is_cleared_when_the_job_ends(self, env):
        from media_preview_generator.processing.generator import failure_scope, get_failures, record_failure

        with failure_scope("j1"):
            record_failure("/m/a.mkv", 1, "left over from this job")
        self._run()
        with failure_scope("j1"):
            assert get_failures() == []

    def test_teardown_unregisters_the_job_thread(self, env):
        with (
            patch.object(job_runner, "register_job_thread") as register,
            patch.object(job_runner, "unregister_job_thread") as unregister,
        ):
            self._run()
        register.assert_called_once_with("j1")
        unregister.assert_called_once_with()

    @pytest.mark.parametrize("warnings", [[], ["Couldn't list JF-1: TimeoutError: slow"]])
    def test_nothing_to_do_completes_with_warning_and_never_submits(self, env, warnings):
        self._run([], warnings)
        env.dispatcher.submit_items.assert_not_called()
        warning = env.jm.complete_job.call_args.kwargs["warning"]
        assert "no files" in warning.lower()
        assert all(w in warning for w in warnings)
        env.gate.release.assert_called_once_with()

    @pytest.mark.parametrize(
        ("warnings", "expected"),
        [([], None), (["Skipped PLEX-1: Plex is stopped", "Couldn't read what 2 item(s) show on JF-1"],
                      "Skipped PLEX-1: Plex is stopped | Couldn't read what 2 item(s) show on JF-1")],
        ids=["clean", "with-warnings"],
    )  # fmt: skip
    def test_check_servers_with_nothing_drifted_completes_at_once_with_a_log_line(self, env, warnings, expected):
        env.job.config = {"reconcile": True, "source": "reconcile"}
        self._run([], warnings)
        env.dispatcher.submit_items.assert_not_called()
        env.jm.add_log.assert_any_call("j1", "INFO - Every server checked still shows what this app published")
        env.jm.complete_job.assert_called_once_with("j1", warning=expected)

    @pytest.mark.parametrize(("config", "recheck"), [({"reconcile": True}, True), ({"libraries": []}, False)])
    def test_only_check_servers_asks_servers_again_for_their_own_markers(self, env, config, recheck):
        env.job.config = config
        build = self._run()
        assert env.build_context.call_args.kwargs["recheck_empty_server_markers"] is recheck
        assert (self.listing.called, build.called) == (recheck, not recheck)

    def test_check_servers_keeps_its_listing_on_the_job_for_a_run_revived_after_a_restart(self, env):
        from media_preview_generator.markers import reconcile

        env.job.config = {"reconcile": True, "source": "reconcile"}
        self._run([_item("/m/a.mkv"), _item("/m/b.mkv")], ["Couldn't check X"])
        # Kept whole while the job runs, so a revived run checks these files without reading every server back again.
        # Taken off again once the job has ended (only a revive needs it).
        order = [c for c in env.jm.mock_calls if c[0] in ("merge_job_config", "complete_job")]
        assert order == [
            call.merge_job_config(
                "j1",
                {
                    reconcile.LISTING_CONFIG_KEY: {
                        "files": ["/m/a.mkv", "/m/b.mkv"],
                        "warnings": ["Couldn't check X"],
                        "drifted": {},
                        "rechecks": {},
                        "retries": {},
                        "listed_at": None,
                    }
                },
            ),
            call.complete_job("j1", warning="Couldn't check X"),
            call.merge_job_config("j1", {}, remove=(reconcile.LISTING_CONFIG_KEY,)),
        ]

    def test_a_revived_check_servers_job_checks_the_files_its_first_run_listed(self, env):
        from media_preview_generator.markers import reconcile

        stored = reconcile.CheckServersListing(
            [_item("/m/a.mkv"), _item("/m/b.mkv")], ["Couldn't check X"], {"/m/a.mkv": frozenset({("jf-1", "x")})}
        ).to_config()
        env.job.config = {"reconcile": True, "source": "reconcile", reconcile.LISTING_CONFIG_KEY: stored}
        with (
            patch.object(job_runner, "build_items") as build,
            patch.object(reconcile, "check_servers_listing") as listing,
        ):
            job_runner.run_intro_credits_job("j1")
        listing.assert_not_called()
        build.assert_not_called()
        env.jm.merge_job_config.assert_called_once_with("j1", {}, remove=(reconcile.LISTING_CONFIG_KEY,))
        submitted = env.dispatcher.submit_items.call_args.kwargs["items"]
        assert [(i.canonical_path, i.server_id, i.item_id_by_server, i.title) for i in submitted] == [
            ("/m/a.mkv", "", {}, "a.mkv"),
            ("/m/b.mkv", "", {}, "b.mkv"),
        ]
        env.jm.complete_job.assert_called_once_with("j1", warning="Couldn't check X")

    @pytest.mark.parametrize("ends", ["cancelled-waiting-for-a-slot", "servers-config-unloadable"])
    def test_a_revived_check_servers_job_that_ends_before_its_listing_is_read_drops_it(self, env, monkeypatch, ends):
        from media_preview_generator.markers import reconcile

        stored = reconcile.CheckServersListing([_item("/m/a.mkv")], []).to_config()
        env.job.config = {"reconcile": True, "source": "reconcile", reconcile.LISTING_CONFIG_KEY: stored}
        if ends == "cancelled-waiting-for-a-slot":
            env.gate.acquire.return_value = False
        else:
            monkeypatch.setattr(job_runner, "_build_multi_server_registry", lambda: None)
        self._run()
        env.dispatcher.submit_items.assert_not_called()
        env.jm.merge_job_config.assert_called_once_with("j1", {}, remove=(reconcile.LISTING_CONFIG_KEY,))

    def test_a_revived_check_servers_job_whose_listing_is_unusable_lists_again_and_says_so(self, env):
        from loguru import logger

        from media_preview_generator.markers import reconcile

        env.job.config = {"reconcile": True, "source": "reconcile", reconcile.LISTING_CONFIG_KEY: {"files": "?"}}
        lines: list[str] = []
        handler = logger.add(lambda m: lines.append(m), level="WARNING", format="{message}")
        try:
            self._run([_item("/m/b.mkv")])
        finally:
            logger.remove(handler)
        assert self.listing.called
        assert env.dispatcher.submit_items.call_args.kwargs["items"] == [_item("/m/b.mkv")]
        assert any("couldn't read the files" in line.lower() and "listing them again" in line for line in lines)
        # The new listing replaces it, and goes when the job ends.
        empty = {"drifted": {}, "rechecks": {}, "retries": {}, "listed_at": None}
        assert [c for c in env.jm.mock_calls if c[0] == "merge_job_config"] == [
            call.merge_job_config(
                "j1", {reconcile.LISTING_CONFIG_KEY: {"files": ["/m/b.mkv"], "warnings": [], **empty}}
            ),
            call.merge_job_config("j1", {}, remove=(reconcile.LISTING_CONFIG_KEY,)),
        ]

    def test_a_check_servers_run_cancelled_during_its_read_back_keeps_no_listing(self, env):
        env.job.config = {"reconcile": True, "source": "reconcile"}
        env.jm.is_cancellation_requested.return_value = True
        self._run()
        assert self.listing.called  # the read-back ran and was cut short
        env.jm.merge_job_config.assert_not_called()
        env.jm.cancel_job.assert_called_once_with("j1")

    def test_check_servers_lists_its_files_with_the_jobs_store_capability_cache_and_cancel(self, env, monkeypatch):
        env.job.config = {"reconcile": True, "source": "reconcile"}
        self._run()
        kwargs = self.listing.call_args.kwargs
        assert set(kwargs) == {"registry", "store", "max_files", "capability", "cancel_check", "progress_callback"}
        assert (kwargs["registry"], kwargs["store"], kwargs["max_files"]) == (env.registry, env.ctx.store, 500)
        cached = MagicMock(return_value="report")
        monkeypatch.setattr(job_runner, "cached_capability", cached)
        assert kwargs["capability"]("cfg", "pub") == "report"
        cached.assert_called_once_with(env.ctx, "cfg", "pub")
        assert kwargs["cancel_check"]() is False
        env.jm.is_cancellation_requested.return_value = True
        assert kwargs["cancel_check"]() is True

    def test_a_pause_during_the_read_back_waits_for_resume(self, env, monkeypatch):
        env.job.config = {"reconcile": True, "source": "reconcile"}
        paused = iter([True, True, False])
        sleeps = []
        monkeypatch.setattr(job_runner, "time", SimpleNamespace(sleep=sleeps.append))
        seen = []

        def listing(**kwargs):
            env.jm.is_pause_requested.side_effect = lambda job_id: next(paused, False)
            seen.append(kwargs["cancel_check"]())
            seen.append(env.gate.release.call_count)  # still inside the listing, after the pause was waited out
            from media_preview_generator.markers import reconcile

            return reconcile.CheckServersListing([], [])

        from media_preview_generator.markers import reconcile

        with patch.object(reconcile, "check_servers_listing", side_effect=listing):
            job_runner.run_intro_credits_job("j1")
        assert seen == [False, 1], "the start-up slot was given back while the listing waited out the pause"
        assert len(sleeps) == 2  # one wait tick per paused answer
        env.gate.acquire.assert_called_once()
        env.gate.release.assert_called_once_with()

    def test_the_pause_wait_calls_on_pause_before_each_sleep_and_not_when_running(self, env, monkeypatch):
        env.jm.is_pause_requested.return_value = True
        calls = []

        def sleep(_seconds):
            env.jm.is_pause_requested.return_value = False

        monkeypatch.setattr(job_runner, "time", SimpleNamespace(sleep=sleep))
        check = job_runner._cancel_check_waiting_out_pause(
            job_id="j1", cancel_check=lambda: False, on_pause=lambda: calls.append("paused")
        )
        assert check() is False
        assert calls == ["paused"]
        assert check() is False
        assert calls == ["paused"]

    def test_all_processing_paused_waits_during_the_read_back_without_the_slot(self, env, monkeypatch):
        env.job.config = {"reconcile": True, "source": "reconcile"}
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            env.sm.processing_paused = False  # resumed

        monkeypatch.setattr(job_runner, "time", SimpleNamespace(sleep=sleep))
        from media_preview_generator.markers import reconcile

        answers = []

        def listing(**kwargs):
            env.sm.processing_paused = True
            answers.append((kwargs["cancel_check"](), env.gate.release.called))
            return reconcile.CheckServersListing([], [])

        with patch.object(reconcile, "check_servers_listing", side_effect=listing):
            job_runner.run_intro_credits_job("j1")
        assert answers == [(False, True)]  # waited, and gave the start-up slot back for the wait
        assert len(sleeps) == 1

    def test_a_cancel_while_paused_during_the_read_back_ends_the_wait(self, env, monkeypatch):
        env.job.config = {"reconcile": True, "source": "reconcile"}
        cancels = iter([False, False, True])
        monkeypatch.setattr(job_runner, "time", SimpleNamespace(sleep=lambda s: None))
        from media_preview_generator.markers import reconcile

        answers = []

        def listing(**kwargs):
            env.jm.is_pause_requested.return_value = True
            env.jm.is_cancellation_requested.side_effect = lambda job_id: next(cancels, True)
            answers.append(kwargs["cancel_check"]())
            return reconcile.CheckServersListing([], [])

        with patch.object(reconcile, "check_servers_listing", side_effect=listing):
            job_runner.run_intro_credits_job("j1")
        assert answers == [True]
        env.jm.cancel_job.assert_called_once_with("j1")
        env.gate.release.assert_called_once_with()
        env.gate.acquire.assert_called_once()

    def test_cancel_during_enumeration_cancels_without_submitting(self, env):
        def build(cfg, **kwargs):
            env.jm.is_cancellation_requested.return_value = True
            return [_item()], [], {}

        with patch.object(job_runner, "build_items", side_effect=build):
            job_runner.run_intro_credits_job("j1")
        env.dispatcher.submit_items.assert_not_called()
        env.jm.cancel_job.assert_called_once_with("j1")
        env.jm.complete_job.assert_not_called()

    def test_missing_job_does_nothing(self, env):
        env.jm.get_job.return_value = None
        job_runner.run_intro_credits_job("j1")
        env.gate.acquire.assert_not_called()
        env.jm.complete_job.assert_not_called()

    def test_paused_processing_leaves_job_pending(self, env):
        env.sm.processing_paused = True
        job_runner.run_intro_credits_job("j1")
        env.gate.acquire.assert_not_called()
        env.jm.start_job.assert_not_called()
        env.jm.clear_pause_flag.assert_not_called()

    @pytest.mark.parametrize("resumed", [True, False], ids=["resumed before its thread ended", "still paused"])
    def test_a_job_that_stopped_for_pause_all_starts_again_only_if_already_resumed(self, env, monkeypatch, resumed):
        claimed, threads, restarted = set(), [], []
        env.sm.processing_paused = True
        env.job.status = JobStatus.PENDING
        monkeypatch.setattr(admission, "_inflight_jobs", claimed)
        monkeypatch.setattr(admission, "claim_admission", MagicMock())

        def finish(*args):
            env.sm.processing_paused = not resumed  # the resume lands while the job is still claimed

        monkeypatch.setattr(admission, "finish_admission", finish)
        monkeypatch.setattr(job_runner.threading, "Thread", lambda target, **_: threads.append(target) or MagicMock())
        monkeypatch.setattr(preview_runner, "get_job_manager", lambda: env.jm)
        monkeypatch.setattr("media_preview_generator.web.settings_manager.get_settings_manager", lambda: env.sm)
        monkeypatch.setattr(preview_runner, "_start_job_async", lambda job_id, _: restarted.append(job_id in claimed))

        job_runner.start_intro_credits_job_async("j1")
        threads[0]()

        assert restarted == ([False] if resumed else [])

    def test_cancel_while_waiting_for_gate(self, env):
        env.gate.acquire.return_value = False
        job_runner.run_intro_credits_job("j1")
        env.jm.cancel_job.assert_called_once_with("j1")
        env.jm.start_job.assert_not_called()
        env.gate.release.assert_not_called()

    @pytest.mark.parametrize("closed_by", ["job-pause", "pause-all", "group-closed"])
    def test_a_slot_granted_to_a_job_that_may_no_longer_start_is_given_back(self, env, monkeypatch, closed_by):
        capacity = {"open": 1}
        monkeypatch.setattr(job_runner, "runtime_capacity", lambda kind: capacity)

        def set_blocked(blocked):
            if closed_by == "job-pause":
                env.jm.is_pause_requested.return_value = blocked
            elif closed_by == "pause-all":
                env.sm.processing_paused = blocked
            else:
                capacity["open"] = 0 if blocked else 1

        order = []

        def acquire(**kwargs):
            order.append("acquire")
            if order.count("acquire") == 1:
                set_blocked(True)  # lands while the job waits in the gate's queue
            return True

        def wait_for_capacity(*args):
            if "release" in order:
                set_blocked(False)
            return True

        env.gate.acquire.side_effect = acquire
        env.gate.release.side_effect = lambda: order.append("release")
        monkeypatch.setattr(job_runner, "wait_for_capacity", wait_for_capacity)
        env.jm.start_job.side_effect = lambda job_id: order.append("start")
        env.dispatcher.submit_items.side_effect = lambda **kw: order.append("submit") or env.tracker

        self._run()

        assert order[:4] == ["acquire", "release", "acquire", "start"]
        assert order.count("submit") == 1

    def test_gate_cancel_check_reads_this_jobs_cancel_flag(self, env):
        def acquire(priority, cancel_check, on_wait=None, *, kind, on_resource_wait):
            assert kind == "intro_credits"
            assert callable(on_resource_wait)
            on_wait(3)
            env.jm.is_cancellation_requested.side_effect = lambda jid: jid == "j1"
            return not cancel_check()

        env.gate.acquire.side_effect = acquire
        job_runner.run_intro_credits_job("j1")
        env.jm.update_progress.assert_any_call(
            "j1",
            current_item="Queued: waiting to start (3 of 3 jobs starting up)",
        )
        env.jm.cancel_job.assert_called_once_with("j1")

    @pytest.mark.parametrize(("tracker_cancelled", "cancel_requested"), [(True, True), (True, False), (False, True)])
    def test_cancelled_job_is_not_marked_complete(self, env, tracker_cancelled, cancel_requested):
        def during_wait(timeout=None):
            # (False, True): the user cancelled as the last item finished.
            env.jm.is_cancellation_requested.return_value = cancel_requested
            env.tracker.get_result.return_value = {
                **env.tracker.get_result.return_value,
                "cancelled": tracker_cancelled,
            }
            return True

        env.tracker.wait.side_effect = during_wait
        self._run()
        env.jm.complete_job.assert_not_called()
        env.jm.cancel_job.assert_called_once_with("j1")
        env.jm.set_job_outcome.assert_called_once_with("j1", {"markers_published": 1})
        env.gate.release.assert_called_once_with()

    def test_registry_unavailable_fails_the_job(self, env, monkeypatch):
        monkeypatch.setattr(job_runner, "_build_multi_server_registry", lambda: None)
        self._run()
        assert "media servers" in env.jm.complete_job.call_args.kwargs["error"]
        env.dispatcher.submit_items.assert_not_called()
        env.gate.release.assert_called_once_with()

    def test_crash_marks_job_failed_and_releases_gate(self, env):
        with patch.object(job_runner, "build_items", side_effect=RuntimeError("enumeration exploded")):
            job_runner.run_intro_credits_job("j1")
        env.jm.complete_job.assert_called_once_with("j1", error="RuntimeError: enumeration exploded")
        env.gate.release.assert_called_once_with()
        env.jm.clear_pause_flag.assert_called_once_with("j1")
        env.dispatcher.cancel_job.assert_not_called()  # nothing was submitted

    def test_crash_after_submitting_stops_the_jobs_remaining_checks(self, env):
        # Without this the tracker keeps publishing files for a job already marked failed, with no slot held.
        order = []
        env.tracker.wait.side_effect = RuntimeError("wait exploded")
        env.dispatcher.cancel_job.side_effect = lambda jid: order.append(("cancel", jid))
        env.jm.complete_job.side_effect = lambda jid, **kw: order.append(("complete", jid, kw))
        self._run()
        assert order == [("cancel", "j1"), ("complete", "j1", {"error": "RuntimeError: wait exploded"})]
        env.gate.release.assert_called_once_with()

    def test_crash_while_stopping_the_tracker_still_marks_the_job_failed(self, env):
        env.tracker.wait.side_effect = RuntimeError("wait exploded")
        env.dispatcher.cancel_job.side_effect = RuntimeError("dispatcher gone")
        self._run()
        env.jm.complete_job.assert_called_once_with("j1", error="RuntimeError: wait exploded")

    def test_a_crash_whose_text_carries_a_token_leaks_it_neither_to_the_job_nor_to_the_log(self, env):
        from loguru import logger

        url = "http://plex:32400/library/sections/1/all?X-Plex-Token=s3cr3t-t0ken&type=4"
        lines: list[str] = []
        handler = logger.add(lambda m: lines.append(m), level="DEBUG", format="{message}\n{exception}")
        try:
            with patch.object(job_runner, "build_items", side_effect=ConnectionError(f"Max retries exceeded: {url}")):
                job_runner.run_intro_credits_job("j1")
        finally:
            logger.remove(handler)
        error = env.jm.complete_job.call_args.kwargs["error"]
        assert error == (
            "ConnectionError: Max retries exceeded: http://plex:32400/library/sections/1/all?X-Plex-Token=****&type=4"
        )
        logged = "".join(lines)
        assert "s3cr3t" not in logged and "s3cr3t" not in str(env.jm.add_log.call_args_list)
        # The traceback still reaches the app log (redacted), but not the job's own log.
        assert "Traceback" in logged and "X-Plex-Token=****" in logged
        job_log = [c.args[1] for c in env.jm.add_log.call_args_list]
        assert f"ERROR - Intro & Credits job j1 failed: {error}" in job_log
        assert not any("Traceback" in line for line in job_log)


ALL_OUTCOMES = [
    ("markers_published", True),
    ("markers_up_to_date", True),
    ("markers_none", True),
    ("markers_no_owners", True),
    ("markers_waiting", False),  # the server may have indexed the item while the app was down
    ("markers_skipped", False),  # a plugin or setting may have been fixed meanwhile
    ("skipped_file_not_found", False),  # a stale mount often comes back with a restart
    ("skipped_source_gone", False),  # only previews settle a replaced file
    ("failed", False),
]


def test_every_file_outcome_is_classified_for_a_restart():
    # A new outcome fails here until someone decides whether a restart runs its files again.
    assert {outcome for outcome, _skipped in ALL_OUTCOMES} == {outcome.value for outcome in FileOutcome}


class TestRestart:
    @pytest.fixture
    def finished(self, env, tmp_path):
        """Real files, with the store's identity of each and the job's rows from before the restart."""
        records = {}

        def make(name, outcome, *, analysed="same", servers=None):
            path = tmp_path / name
            path.write_bytes(b"x" * 10)
            st = os.stat(path)
            if analysed == "same":
                records[str(path)] = SimpleNamespace(id=len(records) + 1, size=st.st_size, mtime_ns=st.st_mtime_ns)
            elif analysed == "replaced":
                records[str(path)] = SimpleNamespace(id=len(records) + 1, size=st.st_size + 1, mtime_ns=st.st_mtime_ns)
            row = {"file": str(path), "outcome": outcome}
            if servers is not None:
                row["servers"] = servers
            env.jm.get_file_results.return_value.append(row)
            return _item(str(path))

        env.jm.get_file_results.return_value = []
        env.ctx.store.get_file.side_effect = records.get
        return make

    def test_a_job_whose_files_all_finished_before_the_restart_starts_the_sweep(self, env, finished):
        item = finished("a.mkv", "markers_published")
        with (
            patch.object(job_runner, "build_items", return_value=([item], [], {})),
            patch.object(job_runner, "start_fingerprint_sweep") as sweep,
        ):
            job_runner.run_intro_credits_job("j1")
        env.dispatcher.submit_items.assert_not_called()
        env.jm.complete_job.assert_called_once_with("j1", warning=None)
        sweep.assert_called_once_with(env.ctx.store, configs=[])

    def test_resumed_job_skips_unchanged_finished_files_and_carries_their_counts(self, env, finished, tmp_path):
        done = finished("a.mkv", "markers_published")
        failed = finished("b.mkv", "failed")
        replaced = finished("c.mkv", "markers_published", analysed="replaced")
        store_reset = finished("d.mkv", "markers_up_to_date", analysed=None)
        env.jm.get_file_results.return_value.append({"file": "", "outcome": "truncated:markers_up_to_date"})
        new = _item(str(tmp_path / "e.mkv"))
        items = [done, failed, replaced, store_reset, new]
        with patch.object(job_runner, "build_items", return_value=(items, [], {})):
            job_runner.run_intro_credits_job("j1")
        env.jm.get_file_results.assert_called_once_with("j1")
        kwargs = env.dispatcher.submit_items.call_args.kwargs
        assert kwargs["items"] == [failed, replaced, store_reset, new]
        # The tracker counts them from the start (live "x/y" and breakdown); its result already includes them.
        assert kwargs["carried_outcome"] == {"markers_published": 1}
        env.jm.set_job_outcome.assert_called_once_with("j1", {"markers_published": 1})

    @pytest.fixture
    def decided_in_store(self, env, tmp_path):
        """A real markers store: each file analysed as it is on disk, with a decision per type, and this job's row."""
        store = MarkerStore(str(tmp_path / "markers.db"))
        env.ctx.store = store
        env.ctx.decided_by = DecidedByTally()
        env.jm.get_file_results.return_value = []

        def make(name, outcome, decided):
            path = tmp_path / name
            path.write_bytes(b"x" * 10)
            st = os.stat(path)
            rec = store.upsert_file(
                FileIdentity(str(path), st.st_size, st.st_mtime_ns),
                duration_ms=1_320_000,
                season_key=None,
                is_movie=True,
            )
            decisions = {
                mtype: TypeDecision(mtype, DecisionStatus.DECIDED, (Marker(mtype, 0, 30_000, sources),), None, "")
                if sources
                else TypeDecision(mtype, DecisionStatus.NO_EVIDENCE, (), None, "sources disagree: skipdb, theintrodb")
                for mtype, sources in decided.items()
            }
            store.save_decisions(rec.id, decisions, settings_fingerprint="fp")
            env.jm.get_file_results.return_value.append({"file": str(path), "outcome": outcome})
            return _item(str(path))

        yield make
        store.close()

    def test_resumed_job_counts_the_files_it_carries_from_what_the_store_decided(self, env, decided_in_store):
        chapters, credit_text = ("chapters",), ("credits_text",)
        items = [
            decided_in_store(
                "a.mkv", "markers_published", {MarkerType.INTRO: chapters, MarkerType.CREDITS: credit_text}
            ),
            decided_in_store("b.mkv", "markers_up_to_date", {MarkerType.CREDITS: chapters}),
            # Only the decided type counts for a file whose other type found nothing.
            decided_in_store("c.mkv", "markers_published", {MarkerType.INTRO: (), MarkerType.CREDITS: chapters}),
            decided_in_store("d.mkv", "markers_none", {MarkerType.CREDITS: ()}),
            # No server had Intro & Credits on for it, so this job decided nothing; the store's markers are old.
            decided_in_store("e.mkv", "markers_no_owners", {MarkerType.CREDITS: chapters}),
            # Run again, so it counts when its new run finishes, not from the store.
            decided_in_store("f.mkv", "failed", {MarkerType.CREDITS: chapters}),
        ]
        with patch.object(job_runner, "build_items", return_value=(items, [], {})):
            job_runner.run_intro_credits_job("j1")

        assert env.jm.set_marker_sources.call_args_list[0] == call(
            "j1", {"intro": {"chapters": 1}, "credits": {"credits_text": 1, "chapters": 2}}
        )

    def test_a_job_with_nothing_carried_reads_no_sources_from_the_store(self, env, finished, tmp_path):
        with (
            patch.object(job_runner, "build_items", return_value=([_item(str(tmp_path / "new.mkv"))], [], {})),
            patch.object(job_runner, "stored_groups") as stored,
        ):
            job_runner.run_intro_credits_job("j1")

        stored.assert_not_called()

    @pytest.mark.parametrize(("outcome", "skipped"), ALL_OUTCOMES)
    def test_only_settled_outcomes_are_skipped(self, env, finished, outcome, skipped):
        item = finished("a.mkv", outcome)
        other = finished("b.mkv", "failed")
        with patch.object(job_runner, "build_items", return_value=([item, other], [], {})):
            job_runner.run_intro_credits_job("j1")
        submitted = env.dispatcher.submit_items.call_args.kwargs["items"]
        assert submitted == ([other] if skipped else [item, other])

    @pytest.mark.parametrize(
        ("servers", "skipped"),
        [
            ([{"id": "plex-1", "status": "markers_written"}, {"id": "jf-1", "status": "markers_waiting"}], False),
            ([{"id": "plex-1", "status": "markers_written"}, {"id": "jf-1", "status": "markers_up_to_date"}], True),
            ([], True),
        ],
        ids=["one-server-waiting", "all-settled", "no-servers"],
    )
    def test_published_file_with_a_server_still_waiting_is_checked_again(self, env, finished, servers, skipped):
        # Plex was written but Jellyfin hadn't indexed the file; the restart may have lost its retry job.
        item = finished("a.mkv", "markers_published", servers=servers)
        other = finished("b.mkv", "failed")
        with patch.object(job_runner, "build_items", return_value=([item, other], [], {})):
            job_runner.run_intro_credits_job("j1")
        assert env.dispatcher.submit_items.call_args.kwargs["items"] == ([other] if skipped else [item, other])

    def test_file_gone_from_disk_is_checked_again(self, env, finished, tmp_path):
        item = finished("a.mkv", "markers_published")
        os.remove(item.canonical_path)
        with patch.object(job_runner, "build_items", return_value=([item], [], {})):
            job_runner.run_intro_credits_job("j1")
        assert env.dispatcher.submit_items.call_args.kwargs["items"] == [item]

    def test_resumed_job_with_every_file_finished_completes_without_submitting(self, env, finished):
        item = finished("a.mkv", "markers_none")
        env.ctx.summary_lines.return_value = ["Done: 1 file · 1 nothing found"]
        with patch.object(job_runner, "build_items", return_value=([item], [], {})):
            job_runner.run_intro_credits_job("j1")
        env.dispatcher.submit_items.assert_not_called()
        env.jm.set_job_outcome.assert_called_once_with("j1", {"markers_none": 1})
        env.jm.complete_job.assert_called_once_with("j1", warning=None)
        # Its totals count the files finished before the restart.
        env.ctx.summary_lines.assert_called_once_with({"markers_none": 1})
        env.jm.add_log.assert_any_call("j1", "INFO - Done: 1 file · 1 nothing found")

    @pytest.mark.parametrize("results", [OSError("disk gone"), None])
    def test_unreadable_file_results_checks_every_file_again(self, env, monkeypatch, results):
        if isinstance(results, Exception):
            env.jm.get_file_results.side_effect = results
        else:
            env.jm.get_file_results.return_value = results
        with patch.object(job_runner, "build_items", return_value=([_item("/m/a.mkv")], [], {})):
            job_runner.run_intro_credits_job("j1")
        assert env.dispatcher.submit_items.call_args.kwargs["items"] == [_item("/m/a.mkv")]

    @pytest.mark.parametrize("by_schedule", [False, True], ids=["paused-by-hand", "paused-by-stop-time"])
    def test_job_paused_before_the_restart_stays_paused_without_a_slot_until_resumed(
        self, env, monkeypatch, by_schedule
    ):
        env.job.paused = True
        if by_schedule:
            env.job.config["paused_by_schedule"] = True
        order = []
        env.jm.start_job.side_effect = lambda jid: order.append("start")
        env.jm.request_pause.side_effect = lambda jid, **kw: order.append("pause") or True
        state = {"paused": True}
        env.jm.is_pause_requested.side_effect = lambda jid: state["paused"]
        sleeps = []

        def fake_sleep(_seconds):
            sleeps.append(1)
            env.gate.acquire.assert_not_called()
            if len(sleeps) == 2:
                state["paused"] = False

        monkeypatch.setattr(job_runner, "time", SimpleNamespace(sleep=fake_sleep))
        with patch.object(job_runner, "build_items", return_value=([_item()], [], {})):
            job_runner.run_intro_credits_job("j1")
        assert order[:2] == ["pause", "start"]
        # A stop-time pause is held as one, so the schedule's next start still resumes it; a pause by hand isn't.
        env.jm.request_pause.assert_called_once_with("j1", by_schedule=by_schedule)
        assert len(sleeps) == 2
        env.gate.acquire.assert_called_once()
        env.dispatcher.submit_items.assert_called_once()
        env.jm.complete_job.assert_called_once_with("j1", warning=None)

    def test_job_paused_before_the_restart_cancelled_while_held(self, env, monkeypatch):
        env.job.paused = True
        env.jm.is_pause_requested.return_value = True

        def fake_sleep(_seconds):
            env.jm.is_cancellation_requested.return_value = True

        monkeypatch.setattr(job_runner, "time", SimpleNamespace(sleep=fake_sleep))
        job_runner.run_intro_credits_job("j1")
        env.gate.acquire.assert_not_called()
        env.jm.cancel_job.assert_called_once_with("j1")
        env.dispatcher.submit_items.assert_not_called()

    @pytest.mark.parametrize("kind", [JOB_KIND_INTRO_CREDITS, JOB_KIND_PREVIEWS])
    @pytest.mark.parametrize("by_schedule", [False, True], ids=["by-hand", "by-stop-time"])
    def test_requeue_after_restart_keeps_each_kinds_owned_pause(self, tmp_path, kind, by_schedule):
        from media_preview_generator.web.jobs import JobManager, JobStatus

        config_dir = str(tmp_path)
        before = JobManager(config_dir=config_dir)
        job = before.create_job(library_name="Backfill", kind=kind, config={"kind": kind, "libraries": []})
        before.start_job(job.id)
        assert before.request_pause(job.id, by_schedule=by_schedule)

        after = JobManager(config_dir=config_dir)
        revived = after.requeue_interrupted_jobs()

        assert [j.id for j in revived] == [job.id]
        assert revived[0].status is JobStatus.PENDING
        assert revived[0].paused is True
        assert JobManager(config_dir=config_dir).get_job(job.id).paused is True
        # Where the pause came from outlives the restart with the job's config.
        assert revived[0].config.get("paused_by_schedule", False) is by_schedule

    def test_a_job_its_stop_time_paused_is_held_paused_as_the_stop_times_after_a_restart(self, tmp_path, monkeypatch):
        # Real JobManager: the revived job is loaded paused, and the hold's stop-time pause must still take.
        from media_preview_generator.web.jobs import JobManager, JobStatus

        before = JobManager(config_dir=str(tmp_path))
        job = before.create_job(library_name="Backfill", kind=JOB_KIND_INTRO_CREDITS, config={"libraries": []})
        before.start_job(job.id)
        assert before.request_pause(job.id, by_schedule=True)
        after = JobManager(config_dir=str(tmp_path))
        (revived,) = after.requeue_interrupted_jobs()
        assert revived.paused
        monkeypatch.setattr(job_runner, "get_job_manager", lambda: after)
        held = []

        def fake_sleep(_seconds):
            live = after.get_job(job.id)
            held.append((live.status, after.is_pause_requested(job.id), live.config.get("paused_by_schedule")))
            after.request_resume(job.id, only_paused_by_schedule=True)  # the schedule's next start

        monkeypatch.setattr(job_runner, "time", SimpleNamespace(sleep=fake_sleep))
        assert job_runner.hold_pause_from_before_restart(job.id, lambda: False) is True
        assert held == [(JobStatus.PENDING, True, True)]
        assert not after.get_job(job.id).paused

    def test_startup_revival_runs_each_intro_credits_job_once_and_creates_no_jobs(self, tmp_path, monkeypatch):
        from media_preview_generator.web import app as app_mod
        from media_preview_generator.web.jobs import JobManager

        config_dir = str(tmp_path)
        before = JobManager(config_dir=config_dir)
        config = {
            "kind": JOB_KIND_INTRO_CREDITS,
            "source": "sonarr",
            "libraries": [],
            "file_paths": ["/data/tv/a.mkv"],
            "follows_job_id": "prev-1",
            "force": True,
            "webhook_item_id_hints": {"/data/tv/a.mkv": {"jf-1": "x"}},
        }
        ic = before.create_job(library_name="Intro & Credits · a", kind=JOB_KIND_INTRO_CREDITS, config=config)
        preview = before.create_job(library_name="a", config={"webhook_paths": ["/data/tv/a.mkv"]})
        before.start_job(ic.id)
        before.start_job(preview.id)
        expected_config = {**config, "last_active_at": ic.config["last_active_at"]}

        after = JobManager(config_dir=config_dir)
        monkeypatch.setattr(app_mod, "get_job_manager", lambda: after)
        monkeypatch.setattr(preview_runner, "get_job_manager", lambda: after)
        monkeypatch.setattr(job_runner, "get_job_manager", lambda: after)
        # The preview runner asks triggers for the job's Intro & Credits follow-up on every start: left to the real
        # singletons it would create the app-wide job and settings managers for another test to find.
        from media_preview_generator.markers import triggers

        monkeypatch.setattr(triggers, "get_job_manager", lambda: after)
        sm = MagicMock(processing_paused=False)
        sm.get.side_effect = lambda key, default=None: default
        # webhooks is first imported lazily inside this run; importing it now stops its module-level
        # ``get_settings_manager`` binding the stub for the rest of the session (later webhook tests got 401s).
        from media_preview_generator.web import webhooks

        monkeypatch.setattr("media_preview_generator.web.settings_manager.get_settings_manager", lambda *a: sm)
        monkeypatch.setattr(webhooks, "get_settings_manager", lambda *a: sm)
        runs = []
        started = []

        def thread(*, target, name, **kwargs):
            started.append(name)
            # The Intro & Credits job runs inline; the preview job's thread is only recorded.
            run = target if name == f"run_job_intro_credits_{ic.id}" else lambda: None
            return SimpleNamespace(start=run)

        with (
            patch.object(job_runner, "run_intro_credits_job", side_effect=runs.append),
            patch.object(admission, "threading", SimpleNamespace(Thread=thread)),
        ):
            app_mod._requeue_interrupted_on_startup(config_dir)
            # A second start for the same job (e.g. the pending drain after a resume) while it is in flight.
            with admission._inflight_lock:
                admission._inflight_jobs.add(ic.id)
            try:
                preview_runner._start_job_async(ic.id, ic.config)
            finally:
                with admission._inflight_lock:
                    admission._inflight_jobs.discard(ic.id)
                admission._inflight_jobs.discard(preview.id)

        assert runs == [ic.id]
        assert sorted(started) == sorted([f"run_job_intro_credits_{ic.id}", f"run_job_previews_{preview.id}"])
        assert len(after.get_all_jobs()) == 2
        assert after.get_job(ic.id).config == expected_config
        assert after.get_job(ic.id).kind == JOB_KIND_INTRO_CREDITS


def _row(status, message, sid="jf-1", **extra):
    return {"server_id": sid, "status": status, "message": message, **extra}


NOT_IN_LIBRARY_ROW = _row("markers_waiting", "Not in this server's library yet", reason_code="not_in_library")
PLEX_PASS_UNKNOWN_ROW = _row(
    "markers_waiting", "Can't reach Plex to confirm Plex Pass", sid="plex-1", reason_code="plex_pass_unknown"
)
FILE_BUSY_ROW = _row(
    "markers_waiting",
    "Another Intro & Credits job is running this file; this job tries again in a few minutes",
    sid="plex-1",
    reason_code="file_busy",
)
PLEX_DB_BUSY_ROW = _row(
    "failed",
    "Plex's database was busy (held by another program) for 121 s; trying again on the next job",
    sid="plex-1",
    reason_code="plex_db_busy",
)


@pytest.mark.parametrize(
    ("row", "reason"),
    [
        (NOT_IN_LIBRARY_ROW, "not_in_library"),
        (PLEX_PASS_UNKNOWN_ROW, "plex_pass_unknown"),
        (_row("markers_waiting", "Plugin not installed", reason_code="plugin_missing"), None),
        (PLEX_DB_BUSY_ROW, "plex_db_busy"),
        (_row("failed", "boom", sid="plex-1"), None),  # any other failure waits for the next run, as before
        (_row("failed", "x", sid="plex-1", reason_code="not_in_library"), None),
        (_row("markers_waiting", "x", sid="plex-1", reason_code="plex_db_busy"), None),
        (_row("markers_written", "x", sid="plex-1", reason_code="plex_db_busy"), None),
        ("not a row", None),
    ],
    ids=[
        "waiting-not-in-library",
        "waiting-plex-pass",
        "waiting-other-code",
        "failed-busy",
        "failed-other",
        "failed-waiting-code",
        "waiting-busy-code",
        "written-busy-code",
        "not-a-dict",
    ],
)
def test_retry_reason_matrix(row, reason):
    assert job_runner.retry_reason(row) == reason


def _while_files_run(env, monkeypatch, report):
    """Call ``report(record)`` while the job waits for its files; ``record`` is the file-result callback the job
    registered."""
    set_cb = MagicMock()
    monkeypatch.setattr(job_runner, "set_file_result_callback", set_cb)

    def during_wait(timeout=None):
        report(set_cb.call_args_list[0].args[0])
        return True

    env.tracker.wait.side_effect = during_wait


def _report_rows(env, monkeypatch, results):
    """Report each ``(path, outcome, server rows)`` of ``results`` while the job waits for its files."""

    def report(record):
        for path, outcome, rows in results:
            record(path, outcome, "", "Lookup", servers=rows)

    _while_files_run(env, monkeypatch, report)


@pytest.fixture
def follow_ups(env, monkeypatch):
    """A job that can queue retry and verify jobs: the retry settings, the mocked create and start, and the file
    results (``(path, outcome, server rows)``) the pipeline reports while the job runs."""
    from media_preview_generator.markers import triggers

    settings = {"log_level": "INFO", "webhook_retry_count": 3, "webhook_retry_delay": 30}
    env.sm.get.side_effect = lambda key, default=None: settings.get(key, default)
    create = MagicMock(return_value=MagicMock(id="retry-1", config={}))
    monkeypatch.setattr(triggers, "create_intro_credits_job", create)
    start = MagicMock()
    monkeypatch.setattr(job_runner, "start_intro_credits_job_async", start)
    results: list[tuple] = []
    _report_rows(env, monkeypatch, results)
    return SimpleNamespace(settings=settings, create=create, start=start, results=results)


class TestLibraryRetry:
    """Files a server hasn't indexed yet get a delayed retry job."""

    @pytest.fixture
    def retry_env(self, env, follow_ups):
        env.job.library_name = "Rick and Morty S01 · 2 files"
        env.job.config = {"libraries": [], "file_paths": ["/data/tv/a.mkv"], "source": "sonarr"}
        return follow_ups

    def _run(self, paths=("/m/a.mkv", "/m/b.mkv"), listing=None):
        from media_preview_generator.markers import reconcile

        items = [_item(p) for p in paths]
        listing = listing or reconcile.CheckServersListing(items, [])
        with (
            patch.object(job_runner, "build_items", return_value=(items, [], {})),
            patch.object(reconcile, "check_servers_listing", return_value=listing),
        ):
            job_runner.run_intro_credits_job("j1")

    @pytest.mark.parametrize(
        ("attempt_done", "retry_delay", "expected_attempt", "expected_delay"),
        [
            (None, 30, 1, 60),
            (1, 30, 2, 120),
            (2, 30, 3, 300),
            (None, 60, 1, 120),  # webhook_retry_delay scales the backoff like preview retries
            (None, 10, 1, 30),  # scale never drops below half
        ],
    )
    def test_item_id_lookup_that_found_nothing_gets_a_retry_follow_up(
        self, env, retry_env, attempt_done, retry_delay, expected_attempt, expected_delay
    ):
        retry_env.settings["webhook_retry_delay"] = retry_delay
        if attempt_done is not None:
            env.job.config["retry_attempt"] = attempt_done
            env.job.library_name = "Retry: Rick and Morty S01 · 2 files"
        retry_env.results += [
            ("/m/b.mkv", "markers_waiting", [NOT_IN_LIBRARY_ROW]),
            ("/m/a.mkv", "markers_waiting", [NOT_IN_LIBRARY_ROW, _row("markers_waiting", "x", sid="plex-1")]),
        ]
        self._run()
        retry_env.create.assert_called_once_with(
            library_name="Retry: Rick and Morty S01 · 2 files",
            priority=3,
            source="sonarr",
            file_paths=["/m/a.mkv", "/m/b.mkv"],
            item_id_hints=None,
            retry_attempt=expected_attempt,
            retry_delay_s=expected_delay,
            verify_chain=False,
            parent_job_id="j1",
            max_retries=3,
            start=False,
        )
        retry_env.start.assert_called_once_with("retry-1")
        env.jm.complete_job.assert_called_once_with("j1", warning=None)
        assert any("retry" in c.args[1].lower() for c in env.jm.add_log.call_args_list)

    def test_retry_of_a_redo_older_job_redoes_older_answers_too(self, env, retry_env):
        env.job.config["redo_older"] = True
        env.job.config["results_versions_redo"] = "intro_credits"  # the last job of the chain records the redo done
        retry_env.results.append(("/m/a.mkv", "markers_waiting", [NOT_IN_LIBRARY_ROW]))
        self._run()
        assert retry_env.create.call_args.kwargs["redo_older"] is True
        assert retry_env.create.call_args.kwargs["results_versions_redo"] == "intro_credits"

    def test_retry_carries_the_jobs_priority_at_the_end(self, env, retry_env):
        retry_env.results.append(("/m/a.mkv", "markers_waiting", [NOT_IN_LIBRARY_ROW]))

        def during_wait(timeout=None):
            job_runner.set_file_result_callback.call_args_list[0].args[0](
                "/m/a.mkv", "markers_waiting", "", "Lookup", servers=[NOT_IN_LIBRARY_ROW]
            )
            env.job.priority = 1
            return True

        env.tracker.wait.side_effect = during_wait
        self._run(["/m/a.mkv"])
        assert retry_env.create.call_args.kwargs["priority"] == 1

    @pytest.mark.parametrize(("count", "attempt_done"), [(3, 3), (0, None), (1, 1)])
    def test_retries_stop_after_webhook_retry_count(self, env, retry_env, count, attempt_done):
        retry_env.settings["webhook_retry_count"] = count
        if attempt_done is not None:
            env.job.config["retry_attempt"] = attempt_done
        retry_env.results.append(("/m/a.mkv", "markers_waiting", [NOT_IN_LIBRARY_ROW]))
        self._run(["/m/a.mkv"])
        retry_env.create.assert_not_called()
        logs = [c.args[1] for c in env.jm.add_log.call_args_list]
        if count == 0:
            expected = "WARNING - 1 file(s) not in a server's library yet; retries are off, so a later job for them tries again"
        else:
            expected = (
                f"WARNING - 1 file(s) still not in a server's library after {count} retr{'y' if count == 1 else 'ies'}; "
                "a later job for them tries again"
            )
        assert expected in logs, logs

    def test_retry_takes_at_most_500_files_and_says_how_many_wait_for_the_next_run(self, env, retry_env):
        paths = [f"/m/{i:04d}.mkv" for i in range(501)]
        retry_env.results += [(p, "markers_waiting", [NOT_IN_LIBRARY_ROW]) for p in reversed(paths)]
        self._run(paths)
        assert retry_env.create.call_args.kwargs["file_paths"] == paths[:500]
        logs = [c.args[1] for c in env.jm.add_log.call_args_list]
        assert (
            "INFO - 1 more files not in a server's library yet get no retry; a later job for them tries again" in logs
        )

    def test_exactly_500_files_are_all_retried(self, env, retry_env):
        paths = [f"/m/{i:04d}.mkv" for i in range(500)]
        retry_env.results += [(p, "markers_waiting", [NOT_IN_LIBRARY_ROW]) for p in paths]
        self._run(paths)
        assert retry_env.create.call_args.kwargs["file_paths"] == paths
        assert not any("more files" in c.args[1] for c in env.jm.add_log.call_args_list)

    @pytest.mark.parametrize(
        ("outcome", "other_row"),
        [
            ("markers_waiting", _row("markers_written", "2 marker(s)", sid="plex-1")),
            ("markers_none", _row("markers_none", "No markers found", sid="plex-1")),
            ("failed", _row("failed", "boom", sid="plex-1")),
        ],
        ids=["waiting", "none", "failed"],
    )
    def test_a_server_that_hasnt_indexed_the_file_retries_whatever_the_file_outcome(
        self, env, retry_env, outcome, other_row
    ):
        # The retry reads the rows: Jellyfin would never get its markers if a file outcome decided it.
        retry_env.results.append(("/m/a.mkv", outcome, [other_row, NOT_IN_LIBRARY_ROW]))
        self._run(["/m/a.mkv"])
        retry_env.create.assert_called_once()
        assert retry_env.create.call_args.kwargs["file_paths"] == ["/m/a.mkv"]
        assert retry_env.create.call_args.kwargs["retry_attempt"] == 1

    @pytest.mark.parametrize(
        "rows",
        [
            [_row("markers_waiting", "Waiting for this item's other versions to agree on: intro")],
            [_row("markers_written", "Not in this server's library yet", reason_code="not_in_library")],
            [_row("markers_waiting", "Not in this server's library yet")],  # the code decides, not the wording
            [_row("markers_waiting", "Plugin not installed", reason_code="plugin_missing")],
            [
                _row(
                    "failed",
                    "Plex's database was busy (held by another program) for 121 s; trying again on the next job",
                )
            ],
            [],
        ],
        ids=["versions", "written", "message-without-code", "other-code", "busy-message-without-code", "no-rows"],
    )
    def test_other_rows_get_no_retry(self, env, retry_env, rows):
        retry_env.results.append(("/m/a.mkv", "markers_waiting", rows))
        self._run(["/m/a.mkv"])
        retry_env.create.assert_not_called()

    @pytest.mark.parametrize(
        ("source", "file_paths", "retried"),
        [
            ("sonarr", ["/data/tv/a.mkv"], True),  # the import is still copying over NFS: preview retries it too
            ("jellyfin", ["/data/tv/a.mkv"], True),
            ("retry", ["/data/tv/a.mkv"], True),
            ("manual", ["/data/tv/a.mkv"], False),  # the user picked a file that isn't there; say so, don't retry
            ("inspector", ["/data/tv/a.mkv"], False),
            ("inspector_season", ["/data/tv/Show/Season 01"], False),  # the Season view's Publish
            ("schedule", [], False),  # a library listing only names files the server already has
            ("manual", [], False),
        ],
    )
    def test_file_not_on_disk_yet_is_retried_only_for_webhook_paths(self, env, retry_env, source, file_paths, retried):
        env.job.config = {"libraries": [], "file_paths": file_paths, "source": source}
        retry_env.results.append(("/m/a.mkv", "skipped_file_not_found", []))
        self._run(["/m/a.mkv"])
        if retried:
            retry_env.create.assert_called_once_with(
                library_name="Retry: Rick and Morty S01 · 1 file",
                priority=3,
                source=source,
                file_paths=["/m/a.mkv"],
                item_id_hints=None,
                retry_attempt=1,
                retry_delay_s=60,
                verify_chain=False,
                parent_job_id="j1",
                max_retries=3,
                start=False,
            )
            logs = [c.args[1] for c in env.jm.add_log.call_args_list]
            assert any("not on disk yet" in line and "retry 1 of 3" in line for line in logs), logs
        else:
            retry_env.create.assert_not_called()

    def test_files_not_on_disk_and_not_indexed_share_one_retry(self, env, retry_env):
        retry_env.results += [
            ("/m/b.mkv", "skipped_file_not_found", []),
            ("/m/a.mkv", "markers_waiting", [NOT_IN_LIBRARY_ROW]),
            ("/m/c.mkv", "markers_published", [_row("markers_written", "2 marker(s)")]),
        ]
        self._run(["/m/a.mkv", "/m/b.mkv", "/m/c.mkv"])
        retry_env.create.assert_called_once()
        assert retry_env.create.call_args.kwargs["file_paths"] == ["/m/a.mkv", "/m/b.mkv"]
        logs = [c.args[1] for c in env.jm.add_log.call_args_list]
        assert any(
            line.startswith("INFO - 2 file(s) not on disk or not in a server's library yet; retry 1") for line in logs
        )

    @pytest.mark.parametrize(
        ("source", "expected"),
        [
            ("sonarr", {"warning": None}),  # the retry waits for the files: the chain head stays pending
            ("manual", {"error": "All 1 file(s) weren't found on disk. See each file's reason in the Files panel."}),
        ],
        ids=["retried", "not-retried"],
    )
    def test_a_job_whose_files_are_all_missing_is_red_only_when_no_retry_waits_for_them(
        self, env, retry_env, source, expected
    ):
        env.job.config = {"libraries": [], "file_paths": ["/data/tv/a.mkv"], "source": source}
        env.tracker.get_result.return_value = {
            **env.tracker.get_result.return_value,
            "outcome": {"skipped_file_not_found": 1},
        }
        retry_env.results.append(("/m/a.mkv", "skipped_file_not_found", []))
        self._run(["/m/a.mkv"])
        assert retry_env.create.called is (source == "sonarr")
        env.jm.complete_job.assert_called_once_with("j1", **expected)

    def test_the_retry_delay_is_the_preview_retries_shared_backoff(self, env, retry_env, monkeypatch):
        # One schedule for both kinds of retry: markers call the preview runner's function, never a copy of it.
        backoff = MagicMock(return_value=777)
        monkeypatch.setattr(job_runner, "scaled_backoff_delay", backoff)
        retry_env.settings["webhook_retry_delay"] = 45
        retry_env.results.append(("/m/a.mkv", "markers_waiting", [NOT_IN_LIBRARY_ROW]))
        self._run(["/m/a.mkv"])
        backoff.assert_called_once_with(1, 45)
        assert retry_env.create.call_args.kwargs["retry_delay_s"] == 777

    def test_file_still_not_on_disk_after_the_last_retry_is_left_for_the_next_run(self, env, retry_env):
        env.job.config["retry_attempt"] = 3
        retry_env.results.append(("/m/a.mkv", "skipped_file_not_found", []))
        self._run(["/m/a.mkv"])
        retry_env.create.assert_not_called()
        logs = [c.args[1] for c in env.jm.add_log.call_args_list]
        assert any(line.startswith("WARNING - 1 file(s) still not on disk after 3 retries") for line in logs), logs

    @pytest.mark.parametrize(
        ("rows", "reason"),
        [
            ([NOT_IN_LIBRARY_ROW], "not in a server's library yet"),
            ([PLEX_PASS_UNKNOWN_ROW], "not checked on Plex yet"),  # Plex restarting: the Pass check didn't answer
            ([PLEX_PASS_UNKNOWN_ROW, NOT_IN_LIBRARY_ROW], "not in a server's library or not checked on Plex yet"),
            # Another job kept running the file past the worker's wait (``pipeline.WORKER_FILE_WAIT_S``).
            ([FILE_BUSY_ROW], "not released by another job yet"),
        ],
        ids=["not-indexed", "plex-pass-unknown", "both", "file-busy"],
    )
    def test_each_retry_reason_gets_the_retry_and_its_log_line(self, env, retry_env, rows, reason):
        retry_env.results.append(("/m/a.mkv", "markers_waiting", rows))
        self._run(["/m/a.mkv"])
        assert retry_env.create.call_args.kwargs["file_paths"] == ["/m/a.mkv"]
        logs = [c.args[1] for c in env.jm.add_log.call_args_list]
        assert f"INFO - 1 file(s) {reason}; retry 1 of 3 in 60s (job retry-1)" in logs, logs

    THREE_REASONS = [
        ("/m/a.mkv", "skipped_file_not_found", []),
        ("/m/b.mkv", "markers_waiting", [NOT_IN_LIBRARY_ROW]),
        ("/m/c.mkv", "markers_waiting", [PLEX_PASS_UNKNOWN_ROW]),
    ]

    def test_all_three_reasons_share_one_retry_and_one_log_line(self, env, retry_env):
        retry_env.results += self.THREE_REASONS
        self._run(["/m/a.mkv", "/m/b.mkv", "/m/c.mkv"])
        retry_env.create.assert_called_once()
        assert retry_env.create.call_args.kwargs["file_paths"] == ["/m/a.mkv", "/m/b.mkv", "/m/c.mkv"]
        logs = [c.args[1] for c in env.jm.add_log.call_args_list]
        assert (
            "INFO - 3 file(s) not on disk, not in a server's library or not checked on Plex yet; "
            "retry 1 of 3 in 60s (job retry-1)"
        ) in logs, logs

    def test_the_warning_after_the_last_retry_names_all_three_reasons(self, env, retry_env):
        retry_env.results += self.THREE_REASONS
        env.job.config["retry_attempt"] = 3
        self._run(["/m/a.mkv", "/m/b.mkv", "/m/c.mkv"])
        retry_env.create.assert_not_called()
        logs = [c.args[1] for c in env.jm.add_log.call_args_list]
        assert (
            "WARNING - 3 file(s) still not on disk, not in a server's library or not checked on Plex after 3 retries; "
            "a later job for them tries again"
        ) in logs, logs

    def test_stable_reason_code_is_recognised_whatever_the_message(self, env, retry_env):
        retry_env.results.append(
            (
                "/m/a.mkv",
                "markers_waiting",
                [_row("markers_waiting", "Jellyfin hasn't scanned it", reason_code="not_in_library")],
            )
        )
        self._run(["/m/a.mkv"])
        retry_env.create.assert_called_once()

    def test_a_write_plex_s_busy_database_refused_is_retried_in_a_minute(self, env, retry_env):
        # Production: another program held Plex's write lock past the wait; the failed files waited a day for Check
        # servers. The row stays failed; the job retries it on the preview retries' backoff.
        retry_env.results.append(("/m/a.mkv", "failed", [PLEX_DB_BUSY_ROW]))
        self._run(["/m/a.mkv"])
        kwargs = retry_env.create.call_args.kwargs
        assert (kwargs["file_paths"], kwargs["retry_attempt"], kwargs["retry_delay_s"]) == (["/m/a.mkv"], 1, 60)
        logs = [c.args[1] for c in env.jm.add_log.call_args_list]
        assert "INFO - 1 file(s) not written to Plex's busy database yet; retry 1 of 3 in 60s (job retry-1)" in logs
        env.jm.record_file_result.assert_called_once_with(
            "j1", "/m/a.mkv", "failed", "", "Lookup", servers=[PLEX_DB_BUSY_ROW], server_messages=True
        )

    def test_files_promised_a_busy_retry_are_the_ones_the_capped_retry_takes(self, env, retry_env):
        # Rows past the cap don't promise a retry (PipelineContext.promise_busy_retry); those that did are taken first.
        paths = [f"/m/{i:04d}.mkv" for i in range(501)]
        env.ctx.busy_promised.return_value = {paths[-1]}
        retry_env.results += [(p, "markers_waiting", [NOT_IN_LIBRARY_ROW]) for p in paths[:-1]]
        retry_env.results.append((paths[-1], "failed", [PLEX_DB_BUSY_ROW]))
        self._run(paths)
        retried = retry_env.create.call_args.kwargs["file_paths"]
        assert len(retried) == 500 and retried[0] == paths[-1] and retried[1:] == paths[:499]

    def test_a_file_plex_s_database_still_refuses_after_the_last_retry_stays_failed(self, env, retry_env):
        env.job.config["retry_attempt"] = 3
        retry_env.results.append(("/m/a.mkv", "failed", [PLEX_DB_BUSY_ROW]))
        self._run(["/m/a.mkv"])
        retry_env.create.assert_not_called()
        logs = [c.args[1] for c in env.jm.add_log.call_args_list]
        assert (
            "WARNING - 1 file(s) still not written to Plex's busy database after 3 retries; a later job for them tries "
            "again"
        ) in logs, logs

    def test_check_servers_retries_a_write_plex_s_busy_database_refused(self, env, retry_env):
        # Its next run is a day away for a failed item; the busy write gets the job's retry like any other job's.
        from media_preview_generator.markers import reconcile

        env.job.config = {"reconcile": True, "source": "reconcile"}
        env.job.library_name = reconcile.RECONCILE_JOB_NAME
        retry_env.results.append(("/m/a.mkv", "failed", [PLEX_DB_BUSY_ROW, NOT_IN_LIBRARY_ROW]))
        listing = MagicMock(spec=reconcile.CheckServersListing, items=[_item("/m/a.mkv")], warnings=[])
        listing.confirmed_gone_items.return_value = set()
        self._run(listing=listing)
        kwargs = retry_env.create.call_args.kwargs
        assert (kwargs["file_paths"], kwargs["source"], kwargs["retry_delay_s"]) == (["/m/a.mkv"], "reconcile", 60)
        logs = [c.args[1] for c in env.jm.add_log.call_args_list]
        # Only the busy write: a server that hasn't indexed the file is left to the next Check servers run.
        assert "INFO - 1 file(s) not written to Plex's busy database yet; retry 1 of 3 in 60s (job retry-1)" in logs

    def test_check_servers_retries_a_file_another_job_was_running(self, env, retry_env):
        # Like a busy write: the file wasn't run at all, and Check servers' next run is a day away.
        from media_preview_generator.markers import reconcile

        env.job.config = {"reconcile": True, "source": "reconcile"}
        env.job.library_name = reconcile.RECONCILE_JOB_NAME
        retry_env.results.append(("/m/a.mkv", "markers_waiting", [FILE_BUSY_ROW]))
        listing = MagicMock(spec=reconcile.CheckServersListing, items=[_item("/m/a.mkv")], warnings=[])
        listing.confirmed_gone_items.return_value = set()
        self._run(listing=listing)
        assert retry_env.create.call_args.kwargs["file_paths"] == ["/m/a.mkv"]
        logs = [c.args[1] for c in env.jm.add_log.call_args_list]
        assert "INFO - 1 file(s) not released by another job yet; retry 1 of 3 in 60s (job retry-1)" in logs

    @pytest.mark.parametrize("row", [NOT_IN_LIBRARY_ROW, PLEX_PASS_UNKNOWN_ROW], ids=["not-in-library", "plex-pass"])
    def test_check_servers_queues_no_retry_and_hands_the_rows_to_the_listing(self, env, retry_env, row):
        # A retry chain on every run would pile up; a later Check servers run lists the file again instead.
        from media_preview_generator.markers import reconcile

        env.job.config = {"reconcile": True, "source": "reconcile"}
        retry_env.results.append(("/m/a.mkv", "markers_waiting", [row]))
        listing = MagicMock(spec=reconcile.CheckServersListing, items=[_item("/m/a.mkv")], warnings=[])
        listing.confirmed_gone_items.return_value = set()  # no item confirmed gone
        self._run(listing=listing)
        retry_env.create.assert_not_called()
        env.jm.complete_job.assert_called_once_with("j1", warning=None)
        listing.confirmed_gone_items.assert_called_once_with(env.registry, "/m/a.mkv", [row])

    @staticmethod
    def _check_servers_file(env, confirmed_gone):
        from media_preview_generator.markers import reconcile

        env.job.config = {"reconcile": True, "source": "reconcile"}
        env.job.library_name = reconcile.RECONCILE_JOB_NAME
        listing = reconcile.CheckServersListing([_item("/m/a.mkv")], [], {"/m/a.mkv": frozenset({("jf-1", "x")})})
        return listing, patch.object(reconcile, "_confirmed_missing", return_value=confirmed_gone)

    @pytest.mark.parametrize("confirmed_gone", [True, False], ids=["item-confirmed-gone", "item-not-confirmed-gone"])
    def test_check_servers_retries_once_a_file_whose_old_item_the_server_confirmed_gone(
        self, env, retry_env, confirmed_gone
    ):
        # The server deleted the old item but may not have indexed the new one yet: the file gets the retry a normal
        # job queues, and only then leaves Check servers. An item not confirmed gone is read back next run.
        listing, confirmed_missing = self._check_servers_file(env, confirmed_gone)
        retry_env.results.append(("/m/a.mkv", "markers_waiting", [NOT_IN_LIBRARY_ROW]))
        order = []
        retry_env.create.side_effect = lambda **kw: order.append("retry") or MagicMock(id="retry-1")
        env.ctx.store.mark_item_gone.side_effect = lambda *args: order.append(("marked", *args))
        with confirmed_missing as confirmed:
            self._run(listing=listing)
        confirmed.assert_called_once_with(env.registry, "jf-1", "x")
        env.jm.record_file_result.assert_called_once_with(
            "j1", "/m/a.mkv", "markers_waiting", "", "Lookup", servers=[NOT_IN_LIBRARY_ROW], server_messages=True
        )
        if confirmed_gone:
            assert order == ["retry", ("marked", "jf-1", "x")]  # marked gone only once its retry exists
            retry_env.create.assert_called_once_with(
                library_name="Retry: Intro & Credits · Check servers",
                priority=3,
                source="reconcile",
                file_paths=["/m/a.mkv"],
                item_id_hints=None,
                retry_attempt=1,
                retry_delay_s=60,
                verify_chain=False,
                parent_job_id="j1",
                max_retries=3,
                start=False,
            )
        else:
            assert order == []
        env.jm.complete_job.assert_called_once_with("j1", warning=None)

    @pytest.mark.parametrize("ending", ["cancelled", "retries-off", "retry-not-created", "job-failed"])
    def test_a_confirmed_gone_item_stays_in_check_servers_when_no_retry_was_queued(self, env, retry_env, ending):
        # Marked gone without a retry, the file would never be tried again: the next run confirms it again instead.
        listing, confirmed_missing = self._check_servers_file(env, True)
        retry_env.results.append(("/m/a.mkv", "markers_waiting", [NOT_IN_LIBRARY_ROW]))
        if ending == "cancelled":
            env.tracker.get_result.return_value = {**env.tracker.get_result.return_value, "cancelled": True}
        elif ending == "retries-off":
            retry_env.settings["webhook_retry_count"] = 0
        elif ending == "retry-not-created":
            retry_env.create.side_effect = RuntimeError("jobs.db locked")
        else:
            # The run fails before its retry is queued (the retry comes before completing, as for preview jobs).
            env.jm.set_job_outcome.side_effect = RuntimeError("jobs.db locked")
        with confirmed_missing:
            self._run(listing=listing)
        env.ctx.store.mark_item_gone.assert_not_called()
        assert retry_env.create.call_count == (1 if ending == "retry-not-created" else 0)
        if ending == "retries-off":
            logs = [c.args[1] for c in env.jm.add_log.call_args_list]
            assert (
                "WARNING - 1 file(s) not in a server's library yet; retries are off, so Check servers checks them "
                "again on its next job"
            ) in logs, logs

    @pytest.mark.parametrize("failing", ["server-lookup", "marking-gone"])
    def test_a_store_or_lookup_error_still_records_the_file_and_completes(self, env, retry_env, failing):
        from media_preview_generator.markers import reconcile

        listing, confirmed_missing = self._check_servers_file(env, True)
        retry_env.results.append(("/m/a.mkv", "markers_waiting", [NOT_IN_LIBRARY_ROW]))
        if failing == "server-lookup":
            confirmed_missing = patch.object(reconcile, "_confirmed_missing", side_effect=RuntimeError("boom"))
        else:
            env.ctx.store.mark_item_gone.side_effect = sqlite3.OperationalError("database is locked")
        with confirmed_missing:
            self._run(listing=listing)
        env.jm.record_file_result.assert_called_once_with(
            "j1", "/m/a.mkv", "markers_waiting", "", "Lookup", servers=[NOT_IN_LIBRARY_ROW], server_messages=True
        )
        # A lookup that raised confirms nothing (no retry, listed again); a failed mark leaves the queued retry.
        assert retry_env.create.call_count == (0 if failing == "server-lookup" else 1)
        env.jm.complete_job.assert_called_once_with("j1", warning=None)

    def test_a_retry_check_servers_queued_chains_not_in_library_retries_only(self, env, retry_env):
        # Its files were on disk and nothing was just replaced: no not-on-disk retry and no verify job.
        env.job.config = {"source": "reconcile", "file_paths": ["/m/a.mkv", "/m/b.mkv"], "retry_attempt": 1}
        env.job.library_name = "Retry: Intro & Credits · Check servers"
        replaced_row = _row("markers_written", "2 marker(s)", verify_later=True)
        retry_env.results += [
            ("/m/a.mkv", "markers_waiting", [NOT_IN_LIBRARY_ROW]),
            ("/m/b.mkv", "skipped_file_not_found", []),
            ("/m/c.mkv", "markers_published", [replaced_row]),
        ]
        with patch.object(job_runner, "_queue_verify") as verify:
            self._run(["/m/a.mkv", "/m/b.mkv", "/m/c.mkv"])
        verify.assert_not_called()
        retry_env.create.assert_called_once()
        kwargs = retry_env.create.call_args.kwargs
        assert (kwargs["file_paths"], kwargs["retry_attempt"], kwargs["source"]) == (["/m/a.mkv"], 2, "reconcile")
        assert kwargs["library_name"] == "Retry: Intro & Credits · Check servers"

    def test_other_jobs_forget_no_items(self, env, retry_env):
        from media_preview_generator.markers import reconcile

        retry_env.results.append(("/m/a.mkv", "markers_waiting", [NOT_IN_LIBRARY_ROW]))
        with patch.object(reconcile.CheckServersListing, "confirmed_gone_items") as forget:
            self._run()
        forget.assert_not_called()

    def test_cancelled_job_gets_no_retry(self, env, retry_env):
        retry_env.results.append(("/m/a.mkv", "markers_waiting", [NOT_IN_LIBRARY_ROW]))
        env.tracker.get_result.return_value = {**env.tracker.get_result.return_value, "cancelled": True}
        self._run(["/m/a.mkv"])
        retry_env.create.assert_not_called()

    def test_retry_that_cant_be_created_leaves_the_job_completed(self, env, retry_env):
        retry_env.results.append(("/m/a.mkv", "markers_waiting", [NOT_IN_LIBRARY_ROW]))
        retry_env.create.side_effect = RuntimeError("jobs.db locked")
        self._run(["/m/a.mkv"])
        env.jm.complete_job.assert_called_once_with("j1", warning=None)

    def test_file_results_are_still_recorded(self, env, retry_env):
        retry_env.results.append(("/m/a.mkv", "markers_waiting", [NOT_IN_LIBRARY_ROW]))
        self._run(["/m/a.mkv"])
        env.jm.record_file_result.assert_called_once_with(
            "j1", "/m/a.mkv", "markers_waiting", "", "Lookup", servers=[NOT_IN_LIBRARY_ROW], server_messages=True
        )


class TestLaterJobNamesCountTheirOwnFiles:
    """A retry or verify job is named after the job it follows, with the number of files it runs itself
    ("Retry: Intro & Credits · 7 files" ran 1 file)."""

    @pytest.fixture
    def create(self, env, follow_ups):
        env.job.config = {"libraries": [], "source": "sonarr"}
        return follow_ups.create

    @pytest.mark.parametrize(
        ("parent_name", "waiting", "expected"),
        [
            ("Intro & Credits · 7 files", ["/m/a.mkv"], "Retry: Intro & Credits · 1 file"),
            ("Intro & Credits · 6 files", ["/m/a.mkv", "/m/b.mkv", "/m/c.mkv"], "Retry: Intro & Credits · 3 files"),
            # A retry's own retry: one prefix, and its own count again.
            ("Retry: Intro & Credits · 3 files", ["/m/a.mkv"], "Retry: Intro & Credits · 1 file"),
            # A name that isn't a file count is kept.
            ("Intro & Credits · Pilot", ["/m/a.mkv"], "Retry: Intro & Credits · Pilot"),
        ],
        ids=["one-of-seven", "three-of-six", "retry-of-retry", "title-kept"],
    )
    def test_a_retry_is_named_for_the_files_it_runs(self, env, create, parent_name, waiting, expected):
        env.job.library_name = parent_name

        listed = job_runner._queue_retry(env.job, env.job.config, {job_runner.NOT_ON_DISK: set(waiting)}, {})

        kwargs = create.call_args.kwargs
        assert kwargs["library_name"] == expected
        assert kwargs["file_paths"] == listed == waiting

    def test_a_verify_job_is_named_for_the_files_it_checks(self, env, create):
        env.job.library_name = "Intro & Credits · 7 files"

        job_runner._queue_verify(env.job, env.job.config, {"/m/a.mkv", "/m/b.mkv"}, {})

        kwargs = create.call_args.kwargs
        assert kwargs["library_name"] == "Verify: Intro & Credits · 2 files"
        assert kwargs["file_paths"] == ["/m/a.mkv", "/m/b.mkv"]


class TestRetryChain:
    """A job with files still waiting heads a retry chain like a preview job.

    Its hidden retry runs, and its row shows it.
    """

    @pytest.fixture
    def chain_env(self, env, follow_ups):
        env.job.library_name = "Intro & Credits · Pilot"
        env.job.config = {"libraries": [], "file_paths": ["/m/a.mkv"], "source": "sonarr"}
        follow_ups.create.return_value.config["retry_not_before"] = "2026-09-23T10:01:00+00:00"
        order = []
        env.jm.upsert_retry_chain_job.side_effect = lambda **kw: order.append(("chain", kw["outcome"]))
        env.jm.complete_job.side_effect = lambda job_id, **kw: order.append(("complete", job_id))
        return SimpleNamespace(
            settings=follow_ups.settings, create=follow_ups.create, order=order, rows=follow_ups.results
        )

    def _run(self):
        with patch.object(job_runner, "build_items", return_value=([_item("/m/a.mkv")], [], {})):
            job_runner.run_intro_credits_job("j1")

    def _chain_calls(self, env):
        return [c.kwargs for c in env.jm.upsert_retry_chain_job.call_args_list]

    def test_a_job_with_a_file_waiting_is_scheduled_as_its_own_chain_head_before_it_completes(self, env, chain_env):
        chain_env.rows.append(("/m/a.mkv", "markers_waiting", [NOT_IN_LIBRARY_ROW]))
        self._run()
        assert chain_env.create.call_args.kwargs["parent_job_id"] == "j1"
        assert chain_env.create.call_args.kwargs["max_retries"] == 3
        assert self._chain_calls(env) == [
            {
                "canonical_path": "",
                "basename": "",
                "attempt": 1,
                "max_attempts": 3,
                "next_run_at": "2026-09-23T10:01:00+00:00",
                "wait_seconds": 60,
                "outcome": "scheduled",
                "originating_job_id": "j1",
                "reason": None,
            }
        ]
        # complete_job then keeps the row pending ("chain drives lifecycle") and only settles the run.
        assert chain_env.order == [("chain", "scheduled"), ("complete", "j1")]

    def test_no_retry_is_queued_while_the_app_is_stopping_and_the_chain_stays_open(self, env, chain_env):
        # A stop kills this run's files: the attempt stays for the next start to revive, and the head isn't settled.
        self._as_retry(env)
        chain_env.rows.append(("/m/a.mkv", "markers_waiting", [NOT_IN_LIBRARY_ROW]))
        with patch.object(job_runner, "is_shutting_down", return_value=True):
            self._run()
        chain_env.create.assert_not_called()
        assert [c["outcome"] for c in self._chain_calls(env)] == ["running"]

    def test_a_retry_whose_only_files_failed_is_left_for_revival_while_the_app_stops(self, env, chain_env):
        # The stop kills FFmpeg, so the file fails with nothing waiting: it is unfinished, not a result.
        self._as_retry(env)
        env.tracker.get_result.return_value = {
            **env.tracker.get_result.return_value,
            "outcome": {"failed": 1},
        }
        with patch.object(job_runner, "is_shutting_down", return_value=True):
            self._run()
        env.jm.leave_for_revive.assert_called_once_with("j1")
        env.jm.complete_job.assert_not_called()
        chain_env.create.assert_not_called()
        assert "completed" not in [c["outcome"] for c in self._chain_calls(env)]

    @pytest.mark.parametrize("stopping", [False, True], ids=["running", "stopping"])
    def test_a_job_with_files_waiting_and_no_error_is_left_for_revival_while_the_app_stops(
        self, env, chain_env, stopping
    ):
        # markers_waiting counts as a success, so the job has no error or warning to keep it RUNNING on its own.
        chain_env.rows.append(("/m/a.mkv", "markers_published", [_row("markers_written", "2 marker(s)")]))
        chain_env.rows.append(("/m/b.mkv", "markers_waiting", [NOT_IN_LIBRARY_ROW]))
        chain_env.rows.append(("/m/c.mkv", "markers_waiting", [NOT_IN_LIBRARY_ROW]))
        env.job.config = {**env.job.config, "file_paths": ["/m/a.mkv", "/m/b.mkv", "/m/c.mkv"]}
        items = [_item("/m/a.mkv"), _item("/m/b.mkv"), _item("/m/c.mkv")]
        with (
            patch.object(job_runner, "build_items", return_value=(items, [], {})),
            patch.object(job_runner, "is_shutting_down", return_value=stopping),
        ):
            job_runner.run_intro_credits_job("j1")

        if stopping:
            env.jm.leave_for_revive.assert_called_once_with("j1")
            env.jm.complete_job.assert_not_called()
            chain_env.create.assert_not_called()
            assert "completed" not in [c["outcome"] for c in self._chain_calls(env)]
        else:
            env.jm.leave_for_revive.assert_not_called()
            env.jm.complete_job.assert_called_once()
            chain_env.create.assert_called_once()

    def test_a_duplicate_retry_returns_only_the_paths_the_existing_one_covers(self, env, chain_env):
        twin = SimpleNamespace(
            status="pending",
            config={"is_retry": True, "parent_job_id": "head-1", "retry_attempt": 2, "file_paths": ["/m/a.mkv"]},
        )
        env.jm.live_retries = {("head-1", 2): twin}
        env.job.config = {"libraries": [], "source": "sonarr", "parent_job_id": "head-1", "retry_attempt": 1}
        waiting = {job_runner.NOT_ON_DISK: {"/m/a.mkv", "/m/b.mkv"}}

        listed = job_runner._queue_retry(env.job, env.job.config, waiting, {})

        assert listed == ["/m/a.mkv"]
        chain_env.create.assert_not_called()

    def test_a_retry_for_another_attempt_is_still_created(self, env, chain_env):
        twin = SimpleNamespace(
            status="pending",
            config={"is_retry": True, "parent_job_id": "head-1", "retry_attempt": 3, "file_paths": ["/m/a.mkv"]},
        )
        env.jm.live_retries = {("head-1", 3): twin}
        env.job.config = {"libraries": [], "source": "sonarr", "parent_job_id": "head-1", "retry_attempt": 1}

        listed = job_runner._queue_retry(env.job, env.job.config, {job_runner.NOT_ON_DISK: {"/m/a.mkv"}}, {})

        assert listed == ["/m/a.mkv"]
        assert chain_env.create.call_args.kwargs["retry_attempt"] == 2

    def test_a_retry_already_pending_for_the_attempt_leaves_the_head_open_and_creates_none(self, env, chain_env):
        self._as_retry(env)
        twin = SimpleNamespace(
            status="pending",
            config={"is_retry": True, "parent_job_id": "head-1", "retry_attempt": 2, "file_paths": ["/m/a.mkv"]},
        )
        env.jm.live_retries = {("head-1", 2): twin}
        chain_env.rows.append(("/m/a.mkv", "markers_waiting", [NOT_IN_LIBRARY_ROW]))
        self._run()
        chain_env.create.assert_not_called()
        # Neither rescheduled nor ended: the pending retry settles the head.
        assert [c["outcome"] for c in self._chain_calls(env)] == ["running"]

    def test_a_job_with_nothing_waiting_starts_no_chain(self, env, chain_env):
        chain_env.rows.append(("/m/a.mkv", "markers_published", [_row("markers_written", "2 marker(s)")]))
        self._run()
        chain_env.create.assert_not_called()
        env.jm.upsert_retry_chain_job.assert_not_called()
        env.jm.complete_job.assert_called_once_with("j1", warning=None)

    def _as_retry(self, env, attempt=1):
        env.job.library_name = "Retry: Intro & Credits · Pilot"
        env.job.config = {
            "libraries": [],
            "file_paths": ["/m/a.mkv"],
            "source": "sonarr",
            "retry_attempt": attempt,
            "is_retry": True,
            "parent_job_id": "head-1",
            "max_retries": 3,
        }

    def test_a_retry_shows_its_run_on_the_head_and_records_its_files_there(self, env, chain_env):
        self._as_retry(env)
        chain_env.rows.append(("/m/a.mkv", "markers_published", [_row("markers_written", "2 marker(s)")]))
        self._run()
        running, completed = self._chain_calls(env)
        assert (running["originating_job_id"], running["outcome"], running["attempt"], running["max_attempts"]) == (
            "head-1",
            "running",
            1,
            3,
        )
        env.jm.record_file_result.assert_called_once_with(
            "head-1",
            "/m/a.mkv",
            "markers_published",
            "",
            "Lookup",
            servers=[_row("markers_written", "2 marker(s)")],
            server_messages=True,
            uncapped=True,
        )
        # Nothing left waiting: the chain ends completed, as a preview chain does.
        assert (completed["originating_job_id"], completed["outcome"], completed["reason"]) == (
            "head-1",
            "completed",
            None,
        )
        env.jm.complete_job.assert_called_once_with("j1", warning=None)
        chain_env.create.assert_not_called()

    def test_the_heads_counts_are_left_alone_when_its_file_rows_are_capped(self, env, chain_env):
        # Past the Files panel's per-outcome limit the rows no longer list every file: counting them again would
        # drop a big job's totals to the capped number.
        self._as_retry(env)
        env.job.progress.outcome = {"markers_published": 900}
        env.job.progress.marker_sources = {"chapters": 900}
        env.jm.get_file_results.return_value = [
            {"file": "", "outcome": "truncated:markers_up_to_date"},
            {"file": "/m/b.mkv", "outcome": "markers_published"},
        ]
        chain_env.rows.append(("/m/a.mkv", "markers_published", [_row("markers_written", "2 marker(s)")]))
        self._run()
        [outcome] = [c.args[1] for c in env.jm.set_job_outcome.call_args_list if c.args[0] == "head-1"]
        [sources] = [c.args[1] for c in env.jm.set_marker_sources.call_args_list if c.args[0] == "head-1"]
        assert (outcome, sources) == ({"markers_published": 900}, {"chapters": 900})

    def test_a_retry_with_the_file_still_waiting_schedules_the_next_retry_of_the_same_chain(self, env, chain_env):
        self._as_retry(env)
        chain_env.rows.append(("/m/a.mkv", "markers_waiting", [NOT_IN_LIBRARY_ROW]))
        self._run()
        kwargs = chain_env.create.call_args.kwargs
        assert (kwargs["parent_job_id"], kwargs["retry_attempt"], kwargs["retry_delay_s"]) == ("head-1", 2, 120)
        assert kwargs["library_name"] == "Retry: Intro & Credits · Pilot"
        scheduled = self._chain_calls(env)[-1]
        assert (scheduled["originating_job_id"], scheduled["outcome"], scheduled["attempt"]) == (
            "head-1",
            "scheduled",
            2,
        )
        assert [c["outcome"] for c in self._chain_calls(env)] == ["running", "scheduled"]

    @pytest.mark.parametrize("count", [3, 0], ids=["past-the-count", "retries-turned-off"])
    def test_the_last_retry_ends_the_chain_exhausted_with_the_reason(self, env, chain_env, count):
        # Past the retry count, or retries turned off since the chain started: the head fails like a preview chain.
        chain_env.settings["webhook_retry_count"] = count
        self._as_retry(env, attempt=3)
        chain_env.rows.append(("/m/a.mkv", "markers_waiting", [NOT_IN_LIBRARY_ROW]))
        self._run()
        chain_env.create.assert_not_called()
        exhausted = self._chain_calls(env)[-1]
        assert (exhausted["originating_job_id"], exhausted["outcome"], exhausted["attempt"]) == (
            "head-1",
            "exhausted",
            3,
        )
        assert exhausted["reason"] == (
            "1 file(s) still not in a server's library after 3 retries. Check the Files panel for the affected paths."
        )

    def test_a_chain_head_waiting_on_its_retry_is_not_run_again_when_the_queue_resumes(self, env, chain_env):
        env.job.config = {"file_paths": ["/m/a.mkv"], "is_retry_chain": True, "last_outcome": "scheduled"}
        self._run()
        env.gate.acquire.assert_not_called()
        env.dispatcher.submit_items.assert_not_called()
        env.jm.start_job.assert_not_called()

    @pytest.mark.parametrize("last_outcome", ["completed", "exhausted"])
    def test_a_summary_whose_chain_ended_still_cannot_execute(self, env, chain_env, last_outcome):
        env.job.config = {"file_paths": ["/m/a.mkv"], "is_retry_chain": True, "last_outcome": last_outcome}
        self._run()
        env.dispatcher.submit_items.assert_not_called()
        env.jm.start_job.assert_not_called()


class TestCheckServersUsesChecksAsFilesRun:
    """Check servers uses a server recheck, or a failed item's retry, when a file listed for it has its result, not
    when it lists the file: over a real markers store and the real listing."""

    NOW = datetime(2026, 9, 15, 12, tzinfo=UTC)

    @pytest.fixture
    def check_env(self, env, monkeypatch, tmp_path):
        from media_preview_generator.markers import reconcile

        clock = {"t": self.NOW - timedelta(days=2)}
        store = MarkerStore(str(tmp_path / "markers.db"), clock=lambda: clock["t"])
        root = tmp_path / "media"
        root.mkdir()

        def on_disk(name):
            path = root / name
            path.write_bytes(b"x")
            st = path.stat()
            identity = FileIdentity(str(path), st.st_size, st.st_mtime_ns)
            return str(path), store.upsert_file(identity, duration_ms=1_000_000, season_key=None, is_movie=True)

        # Credits decided; Jellyfin had no markers of its own two days ago: its answer is due to be read again.
        recheck, rec = on_disk("recheck.mkv")
        credits = Marker(MarkerType.CREDITS, 900_000, 1_000_000, ("introdb", "skipdb"))
        decided = TypeDecision(MarkerType.CREDITS, DecisionStatus.DECIDED, (credits,), None, "introdb")
        store.save_decisions(rec.id, {MarkerType.CREDITS: decided}, settings_fingerprint="f")
        store.replace_evidence(rec.id, Source.SERVER_MARKERS, [], origin="jf-1")
        # Plex item 7's last publish failed two days ago: its retry is due.
        failed, failed_rec = on_disk("failed.mkv")
        intro = Marker(MarkerType.INTRO, 10_000, 40_000, ("chapters",))
        store.set_publish_state(failed_rec.id, "plex-1", item_id="7", markers=[intro], status="written")
        store.set_item_publish_state("plex-1", "7", [intro], "written")
        store.set_item_publish_state("plex-1", "7", None, "failed")
        clock["t"] = self.NOW
        registry = FakeRegistry(
            {
                "plex-1": server_config("plex-1", ServerType.PLEX, root=str(root)),
                "jf-1": server_config("jf-1", ServerType.JELLYFIN, root=str(root)),
            }
        )
        monkeypatch.setattr(job_runner, "_build_multi_server_registry", lambda: registry)
        monkeypatch.setattr(reconcile, "_utcnow", lambda: clock["t"])
        monkeypatch.setattr(job_runner, "start_fingerprint_sweep", MagicMock(return_value=True))
        env.ctx.store = store
        env.job.config = {"reconcile": True, "source": "reconcile"}
        env.job.library_name = reconcile.RECONCILE_JOB_NAME
        # While the job waits: ("cancel") or (path, outcome, reason) file results, in order.
        steps: list = []

        def report(record):
            for step in steps:
                if step == "cancel":
                    env.jm.is_cancellation_requested.return_value = True
                    env.tracker.get_result.return_value = {**env.tracker.get_result.return_value, "cancelled": True}
                else:
                    record(*step, "Lookup", servers=[])

        _while_files_run(env, monkeypatch, report)

        def counters():
            """(rereads, taken_at) of the recheck, (retries, retried_at) of item 7; None where nothing is stored."""
            reread = store._conn.execute(
                "SELECT rereads, taken_at FROM server_marker_rereads WHERE file_id=? AND server_id='jf-1'", (rec.id,)
            ).fetchone()
            retry = store._conn.execute(
                "SELECT retries, retried_at FROM failed_item_retries WHERE server_id='plex-1' AND item_id='7'"
            ).fetchone()
            return (tuple(reread) if reread else None), (tuple(retry) if retry else None)

        yield SimpleNamespace(
            store=store, registry=registry, recheck=recheck, failed=failed, steps=steps, counters=counters, clock=clock
        )
        store.close()

    def _submitted(self, env):
        return [item.canonical_path for item in env.dispatcher.submit_items.call_args.kwargs["items"]]

    def test_a_run_that_completes_uses_each_files_checks_once_its_result_is_in(self, env, check_env):
        check_env.steps += [(check_env.recheck, "markers_up_to_date", ""), (check_env.failed, "markers_published", "")]
        job_runner.run_intro_credits_job("j1")
        assert sorted(self._submitted(env)) == sorted([check_env.recheck, check_env.failed])
        now = self.NOW.isoformat()
        assert check_env.counters() == ((0, now), (1, now))
        env.jm.complete_job.assert_called_once_with("j1", warning=None)

    def test_a_run_cancelled_before_any_file_ran_uses_nothing(self, env, check_env, monkeypatch):
        from media_preview_generator.markers import reconcile

        listed = reconcile.check_servers_listing

        def cancelled_right_after(**kwargs):
            listing = listed(**kwargs)
            env.jm.is_cancellation_requested.return_value = True
            return listing

        monkeypatch.setattr(reconcile, "check_servers_listing", cancelled_right_after)
        job_runner.run_intro_credits_job("j1")
        env.dispatcher.submit_items.assert_not_called()
        env.jm.cancel_job.assert_called_once_with("j1")
        assert check_env.counters() == (None, None)

    def test_a_run_cancelled_midway_uses_only_the_checks_of_the_files_that_ran(self, env, check_env):
        # The cancel stops item 7's file part way: its result says so, and its retry stays due.
        check_env.steps += [
            (check_env.recheck, "markers_up_to_date", ""),
            "cancel",
            (check_env.failed, "failed", "cancelled by user"),
        ]
        job_runner.run_intro_credits_job("j1")
        assert check_env.counters() == ((0, self.NOW.isoformat()), None)
        env.jm.cancel_job.assert_called_once_with("j1")
        assert [c.args[1] for c in env.jm.record_file_result.call_args_list] == [check_env.recheck, check_env.failed]

    def test_a_file_that_fails_without_a_cancel_uses_its_retry(self, env, check_env):
        # It ran: a failure that stays counts toward the item's backoff like any retry (at most 5).
        check_env.steps.append((check_env.failed, "failed", "ffmpeg exited 1"))
        job_runner.run_intro_credits_job("j1")
        assert check_env.counters() == (None, (1, self.NOW.isoformat()))
        env.jm.cancel_job.assert_not_called()

    def test_a_revived_run_uses_the_checks_of_the_files_it_runs(self, env, check_env):
        from media_preview_generator.markers import reconcile

        # The first run listed both files and ran the recheck file before the restart.
        first = reconcile.check_servers_listing(registry=check_env.registry, store=check_env.store, max_files=500)
        first.count_checked(check_env.store, check_env.recheck)
        env.job.config[reconcile.LISTING_CONFIG_KEY] = json.loads(json.dumps(first.to_config()))
        env.jm.get_file_results.return_value = [{"file": check_env.recheck, "outcome": "markers_up_to_date"}]
        check_env.clock["t"] = self.NOW + timedelta(minutes=10)
        check_env.steps.append((check_env.failed, "markers_published", ""))
        job_runner.run_intro_credits_job("j1")
        assert self._submitted(env) == [check_env.failed]
        assert check_env.counters() == ((0, self.NOW.isoformat()), (1, check_env.clock["t"].isoformat()))


class TestVerifyReplacedFilesLater:
    """A replaced file is checked once more a while after its publish: servers rescan it and can drop our markers."""

    @pytest.fixture
    def verify_env(self, env, follow_ups):
        env.job.library_name = "Show - S01E01.mkv"
        env.job.config = {
            "libraries": [],
            "file_paths": ["/data/tv/a.mkv", "/data/tv/b.mkv"],
            "webhook_item_id_hints": {"/data/tv/a.mkv": {"jf-1": "abc"}},
            "source": "sonarr",
        }
        create = follow_ups.create
        create.side_effect = lambda **kw: MagicMock(id=f"job-{create.call_count}", config={})
        sent = {"/m/a.mkv": "/data/tv/a.mkv", "/m/b.mkv": "/data/tv/b.mkv"}
        return SimpleNamespace(settings=follow_ups.settings, create=create, results=follow_ups.results, sent=sent)

    def _run(self, verify_env, paths=("/m/a.mkv", "/m/b.mkv")):
        with patch.object(job_runner, "build_items", return_value=([_item(p) for p in paths], [], verify_env.sent)):
            job_runner.run_intro_credits_job("j1")

    WRITTEN_LATER = _row("markers_written", "2 marker(s)", verify_later=True)
    UP_TO_DATE_LATER = _row("markers_up_to_date", "Up to date", sid="plex-1", verify_later=True)

    @pytest.mark.parametrize(("retry_delay", "delay"), [(30, 600), (10, 600), (300, 1800)])
    def test_one_verify_job_for_the_replaced_files(self, env, verify_env, retry_delay, delay):
        verify_env.settings["webhook_retry_delay"] = retry_delay
        verify_env.results += [
            ("/m/b.mkv", "markers_published", [self.WRITTEN_LATER]),
            ("/m/a.mkv", "markers_up_to_date", [self.UP_TO_DATE_LATER, self.WRITTEN_LATER]),
        ]
        self._run(verify_env)
        verify_env.create.assert_called_once_with(
            library_name="Verify: Show - S01E01.mkv",
            priority=3,
            source="sonarr",
            file_paths=["/data/tv/a.mkv", "/data/tv/b.mkv"],
            item_id_hints={"/data/tv/a.mkv": {"jf-1": "abc"}},
            retry_delay_s=delay,
            verify=True,
            chain_attempt=0,
        )
        logs = [c.args[1] for c in env.jm.add_log.call_args_list]
        assert f"INFO - 2 replaced file(s) are checked again in {delay}s (job job-1)" in logs, logs

    @pytest.mark.parametrize("later", ["verify", "retry"])
    def test_the_later_job_carries_the_item_ids_of_every_sender_of_a_file(self, env, verify_env, later):
        # build_items merged a second sender's Plex id into the first sender's ids for the one file both reported.
        merged = {"jf-1": "abc", "plex-1": "42"}
        item = ProcessableItem("/m/a.mkv", "", dict(merged), title="a.mkv")
        row = self.WRITTEN_LATER if later == "verify" else NOT_IN_LIBRARY_ROW
        verify_env.results.append(("/m/a.mkv", row["status"], [row]))
        with patch.object(job_runner, "build_items", return_value=([item], [], verify_env.sent)):
            job_runner.run_intro_credits_job("j1")
        kwargs = verify_env.create.call_args.kwargs
        assert kwargs["library_name"].startswith("Verify: " if later == "verify" else "Retry: ")
        assert (kwargs["file_paths"], kwargs["item_id_hints"]) == (["/data/tv/a.mkv"], {"/data/tv/a.mkv": merged})

    def test_rows_without_the_flag_queue_nothing(self, env, verify_env):
        verify_env.results.append(("/m/a.mkv", "markers_published", [_row("markers_written", "2 marker(s)")]))
        self._run(verify_env)
        verify_env.create.assert_not_called()

    @pytest.mark.parametrize(
        "chain", [{"verify": True}, {"verify_chain": True, "retry_attempt": 2}], ids=["verify", "its-retry"]
    )
    def test_a_verify_job_and_its_retries_never_queue_another(self, env, verify_env, chain):
        env.job.config.update(chain)
        verify_env.results.append(("/m/a.mkv", "markers_published", [self.WRITTEN_LATER]))
        self._run(verify_env)
        verify_env.create.assert_not_called()

    @pytest.mark.parametrize(
        ("source", "file_paths", "verified"),
        [
            ("sonarr", ["/data/tv/a.mkv"], True),
            ("retry", ["/data/tv/a.mkv"], True),
            # A listing's "replaced" file may have changed days ago; the servers have long since rescanned it.
            ("schedule", [], False),
            ("manual", [], False),
            ("manual", ["/data/tv/a.mkv"], False),
            ("inspector", ["/data/tv/a.mkv"], False),
            ("inspector_season", ["/data/tv/Show/Season 01"], False),
        ],
    )
    def test_only_sent_files_are_checked_again_later(self, env, verify_env, source, file_paths, verified):
        env.job.config = {"libraries": [], "file_paths": file_paths, "source": source}
        verify_env.results.append(("/m/a.mkv", "markers_published", [self.WRITTEN_LATER]))
        self._run(verify_env, ["/m/a.mkv"])
        assert verify_env.create.call_count == int(verified)

    @pytest.mark.parametrize(("attempt_done", "chain_attempt"), [(None, 0), (2, 2)])
    def test_the_verify_carries_the_retries_already_used(self, env, verify_env, attempt_done, chain_attempt):
        if attempt_done is not None:
            env.job.config["retry_attempt"] = attempt_done
        verify_env.results.append(("/m/a.mkv", "markers_published", [self.WRITTEN_LATER]))
        self._run(verify_env, ["/m/a.mkv"])
        assert verify_env.create.call_args.kwargs["chain_attempt"] == chain_attempt

    @pytest.mark.parametrize(("chain_attempt", "attempt", "delay"), [(None, 1, 60), (1, 2, 120), (2, 3, 300)])
    def test_a_retry_from_a_verify_job_goes_on_counting(self, env, verify_env, chain_attempt, attempt, delay):
        env.job.library_name = "Verify: Show - S01E01.mkv"
        env.job.config.update({"verify": True, **({"chain_attempt": chain_attempt} if chain_attempt else {})})
        verify_env.results.append(("/m/a.mkv", "markers_waiting", [NOT_IN_LIBRARY_ROW]))
        self._run(verify_env, ["/m/a.mkv"])
        verify_env.create.assert_called_once_with(
            library_name="Retry: Show - S01E01.mkv",
            priority=3,
            source="sonarr",
            file_paths=["/data/tv/a.mkv"],
            item_id_hints={"/data/tv/a.mkv": {"jf-1": "abc"}},
            retry_attempt=attempt,
            retry_delay_s=delay,
            verify_chain=True,
            parent_job_id="j1",
            max_retries=3,
            start=False,
        )

    def test_a_retry_of_a_retry_in_a_verify_chain_stays_in_the_chain(self, env, verify_env):
        env.job.library_name = "Retry: Show - S01E01.mkv"
        env.job.config.update({"verify_chain": True, "retry_attempt": 1})
        verify_env.results.append(("/m/a.mkv", "markers_waiting", [NOT_IN_LIBRARY_ROW]))
        self._run(verify_env, ["/m/a.mkv"])
        kwargs = verify_env.create.call_args.kwargs
        assert (kwargs["library_name"], kwargs["retry_attempt"], kwargs["verify_chain"]) == (
            "Retry: Show - S01E01.mkv",
            2,
            True,
        )

    def test_a_retry_from_a_verify_job_stops_at_the_retry_count(self, env, verify_env):
        env.job.config.update({"verify": True, "chain_attempt": 3})
        verify_env.results.append(("/m/a.mkv", "markers_waiting", [NOT_IN_LIBRARY_ROW]))
        self._run(verify_env, ["/m/a.mkv"])
        verify_env.create.assert_not_called()

    def test_a_verify_job_doesnt_retry_a_file_gone_from_disk(self, env, verify_env):
        env.job.config["verify"] = True
        verify_env.results.append(("/m/a.mkv", "skipped_file_not_found", []))
        self._run(verify_env, ["/m/a.mkv"])
        verify_env.create.assert_not_called()

    def test_retries_turned_off_turn_the_verify_off_too(self, env, verify_env):
        verify_env.settings["webhook_retry_count"] = 0
        verify_env.results.append(("/m/a.mkv", "markers_published", [self.WRITTEN_LATER]))
        self._run(verify_env)
        verify_env.create.assert_not_called()

    def test_a_file_waiting_on_one_server_gets_its_retry_and_its_verify(self, env, verify_env):
        verify_env.results.append(
            ("/m/a.mkv", "markers_published", [self.WRITTEN_LATER, {**NOT_IN_LIBRARY_ROW, "server_id": "plex-1"}])
        )
        self._run(verify_env, ["/m/a.mkv"])
        assert [c.kwargs.get("verify", False) for c in verify_env.create.call_args_list] == [False, True]
        assert all(c.kwargs["file_paths"] == ["/data/tv/a.mkv"] for c in verify_env.create.call_args_list)

    def test_the_verify_takes_at_most_500_files_and_says_so(self, env, verify_env):
        paths = [f"/m/{i:04d}.mkv" for i in range(501)]
        verify_env.sent = {}
        verify_env.results += [(p, "markers_published", [self.WRITTEN_LATER]) for p in paths]
        self._run(verify_env, paths)
        assert verify_env.create.call_args.kwargs["file_paths"] == paths[:500]
        logs = [c.args[1] for c in env.jm.add_log.call_args_list]
        assert "INFO - 1 more replaced file(s) aren't checked again later; the next job for them checks them" in logs

    def test_a_cancelled_job_queues_no_verify(self, env, verify_env):
        verify_env.results.append(("/m/a.mkv", "markers_published", [self.WRITTEN_LATER]))
        env.tracker.get_result.return_value = {**env.tracker.get_result.return_value, "cancelled": True}
        self._run(verify_env)
        verify_env.create.assert_not_called()

    @pytest.fixture
    def before_restart(self, env, tmp_path):
        """Files this job published before a restart revived it, with their Files-panel rows (as the JSONL keeps
        them) and the markers store's identity of each."""
        records = {}

        def make(name, *, verify_later):
            path = tmp_path / name
            path.write_bytes(b"x" * 10)
            st = os.stat(path)
            records[str(path)] = SimpleNamespace(id=len(records) + 1, size=st.st_size, mtime_ns=st.st_mtime_ns)
            server = {"id": "jf-1", "status": "markers_written", **({"verify_later": True} if verify_later else {})}
            env.jm.get_file_results.return_value.append(
                {"file": str(path), "outcome": "markers_published", "servers": [server]}
            )
            return str(path)

        env.jm.get_file_results.return_value = []
        env.ctx.store.get_file.side_effect = records.get
        return make

    @pytest.mark.parametrize("others", [False, True], ids=["every-file-carried", "some-files-left"])
    def test_a_revived_job_queues_the_verify_of_replaced_files_it_published_before_the_restart(
        self, env, verify_env, before_restart, others
    ):
        replaced = before_restart("a.mkv", verify_later=True)
        plain = before_restart("b.mkv", verify_later=False)
        paths = [replaced, plain] + (["/m/c.mkv"] if others else [])
        verify_env.sent = {replaced: "/data/tv/a.mkv", plain: "/data/tv/b.mkv"}
        self._run(verify_env, paths)
        assert env.dispatcher.submit_items.called is others
        verify_env.create.assert_called_once()
        kwargs = verify_env.create.call_args.kwargs
        assert (kwargs["library_name"], kwargs["file_paths"], kwargs["verify"]) == (
            "Verify: Show - S01E01.mkv",
            ["/data/tv/a.mkv"],
            True,
        )

    @pytest.mark.parametrize("config", [{"verify": True}, {"source": "manual"}], ids=["verify-job", "manual-job"])
    def test_a_revived_job_that_checks_nothing_later_queues_no_verify_for_carried_files(
        self, env, verify_env, before_restart, config
    ):
        env.job.config.update(config)
        path = before_restart("a.mkv", verify_later=True)
        self._run(verify_env, [path])
        verify_env.create.assert_not_called()


class TestReadBackFailures:
    """Files left "Up to date" because a server's markers couldn't be read back make the job say so."""

    def test_the_job_warns_per_server_how_many_files_it_couldnt_check(self, env, monkeypatch):
        unread = {"status": "markers_up_to_date", "message": "Up to date", "read_back_failed": True}
        results = [
            ("/m/a.mkv", [{**unread, "server_id": "plex-1", "server_name": "Home Plex"}]),
            (
                "/m/b.mkv",
                [
                    {**unread, "server_id": "plex-1", "server_name": "Home Plex"},
                    {**unread, "server_id": "jf-1", "server_name": "Home Jellyfin"},
                ],
            ),
            ("/m/c.mkv", [{"server_id": "plex-1", "server_name": "Home Plex", "status": "markers_up_to_date"}]),
        ]
        _report_rows(env, monkeypatch, [(path, "markers_up_to_date", rows) for path, rows in results])
        items = [_item(p) for p, _rows in results]
        with patch.object(job_runner, "build_items", return_value=(items, ["Couldn't list X"], {})):
            job_runner.run_intro_credits_job("j1")
        env.jm.complete_job.assert_called_once_with(
            "j1",
            warning="Couldn't list X | Couldn't check what 1 file(s) show on Home Jellyfin | "
            "Couldn't check what 2 file(s) show on Home Plex",
        )


class TestBudgetExhaustedCompletionWarning:
    """The job's completion warning includes ``pipeline.budget_exhausted_warnings(ctx)``."""

    _TIDB_WARNING = (
        "TheIntroDB's daily lookup limit was reached: 39 files were checked without it. "
        "Run an Intro & Credits job again after it resets at 2026-12-11 14:32 UTC, or let its schedule do it (or add "
        "a TheIntroDB API key for a higher limit)."
    )

    def test_the_jobs_warning_includes_it(self, env, monkeypatch):
        monkeypatch.setattr(job_runner, "budget_exhausted_warnings", lambda ctx: [self._TIDB_WARNING])
        with patch.object(job_runner, "build_items", return_value=([_item()], [], {})):
            job_runner.run_intro_credits_job("j1")
        env.jm.complete_job.assert_called_once_with("j1", warning=self._TIDB_WARNING)

    def test_it_is_joined_after_build_items_warnings(self, env, monkeypatch):
        monkeypatch.setattr(job_runner, "budget_exhausted_warnings", lambda ctx: [self._TIDB_WARNING])
        with patch.object(job_runner, "build_items", return_value=([_item()], ["Couldn't list X"], {})):
            job_runner.run_intro_credits_job("j1")
        env.jm.complete_job.assert_called_once_with("j1", warning=f"Couldn't list X | {self._TIDB_WARNING}")

    def test_no_warning_when_nothing_ran_out(self, env, monkeypatch):
        monkeypatch.setattr(job_runner, "budget_exhausted_warnings", lambda ctx: [])
        with patch.object(job_runner, "build_items", return_value=([_item()], [], {})):
            job_runner.run_intro_credits_job("j1")
        env.jm.complete_job.assert_called_once_with("j1", warning=None)


class TestClosingLogLines:
    """The job's log ends with the pipeline's closing line (the totals)."""

    LINES = ["Done: 3 files · 0 sent to Plex · 3 nothing found"]

    def test_they_are_logged_from_the_jobs_counts_before_the_job_completes(self, env):
        order = []
        env.ctx.summary_lines.return_value = self.LINES
        env.jm.add_log.side_effect = lambda job_id, line: order.append((job_id, line))
        env.jm.complete_job.side_effect = lambda job_id, **kwargs: order.append((job_id, "completed"))
        with patch.object(job_runner, "build_items", return_value=([_item()], [], {})):
            job_runner.run_intro_credits_job("j1")
        env.ctx.summary_lines.assert_called_once_with({"markers_published": 1})
        assert order[-2:] == [("j1", f"INFO - {line}") for line in self.LINES] + [("j1", "completed")]

    def test_lines_that_cant_be_made_leave_the_job_completed(self, env):
        env.ctx.summary_lines.side_effect = RuntimeError("boom")
        with patch.object(job_runner, "build_items", return_value=([_item()], [], {})):
            job_runner.run_intro_credits_job("j1")
        env.jm.complete_job.assert_called_once_with("j1", warning=None)


class TestRetryCarriesTheSenderPath:
    """A retry resolves the path the sender gave again, so it finds the disk the file landed on."""

    RAW = "/data/tv/Show/Season 01/Show - S01E01.mkv"
    TAIL = ("Show", "Season 01", "Show - S01E01.mkv")

    @pytest.fixture
    def disks(self, tmp_path, env, follow_ups, monkeypatch):
        for disk in ("disk1", "disk2"):
            (tmp_path / disk / "tv").mkdir(parents=True)
        # One "TV Shows" library spread over two disks, both reached from Sonarr's /data/tv.
        cfg = ServerConfig(
            id="plex-1",
            type=ServerType.PLEX,
            name="Plex",
            enabled=True,
            url="http://plex",
            auth={},
            libraries=[Library("2", "TV Shows", ("/tv",), enabled=True)],
            path_mappings=[
                {"remote_prefix": "/tv", "local_prefix": str(tmp_path / d / "tv"), "webhook_prefixes": ["/data/tv"]}
                for d in ("disk1", "disk2")
            ],
            markers={"enabled": True, "library_ids": None, "plex": {"db_write_confirmed_at": "x"}},
        )
        reg = FakeRegistry({"plex-1": cfg})
        monkeypatch.setattr(job_runner, "_build_multi_server_registry", lambda: reg)
        env.job.library_name = "Show - S01E01.mkv"
        return SimpleNamespace(tmp=tmp_path, registry=reg, create=follow_ups.create, results=follow_ups.results)

    def _local(self, disks, disk):
        return str(disks.tmp.joinpath(disk, "tv", *self.TAIL))

    @pytest.mark.parametrize(
        ("result", "on_disk"),
        [
            (("skipped_file_not_found", []), None),  # Sonarr's import is still copying to one of the disks
            (("markers_waiting", [NOT_IN_LIBRARY_ROW]), "disk2"),  # on disk2, the server hasn't scanned it yet
        ],
        ids=["not-on-disk", "not-indexed"],
    )
    @pytest.mark.parametrize(
        ("source", "hints"), [("sonarr", {}), ("jellyfin", {"jf-1": "abc"})], ids=["no-hints", "vendor-hints"]
    )
    def test_retry_gets_the_sender_path_and_its_hints(self, env, disks, result, on_disk, source, hints):
        if on_disk:
            Path(self._local(disks, on_disk)).parent.mkdir(parents=True)
            Path(self._local(disks, on_disk)).write_bytes(b"x")
        canonical = self._local(disks, on_disk or "disk1")
        env.job.config = {
            "libraries": [],
            "file_paths": [self.RAW],
            "webhook_item_id_hints": {self.RAW: hints} if hints else {},
            "source": source,
        }

        disks.results.append((canonical, *result))
        job_runner.run_intro_credits_job("j1")

        assert [i.canonical_path for i in env.dispatcher.submit_items.call_args.kwargs["items"]] == [canonical]
        disks.create.assert_called_once_with(
            library_name="Retry: Show - S01E01.mkv",
            priority=3,
            source=source,
            file_paths=[self.RAW],
            item_id_hints={self.RAW: hints} if hints else None,
            retry_attempt=1,
            retry_delay_s=60,
            verify_chain=False,
            parent_job_id="j1",
            max_retries=3,
            start=False,
        )

        # Sonarr's copy lands on the second disk before the retry runs: the retry reads it there.
        landed = Path(self._local(disks, "disk2"))
        landed.parent.mkdir(parents=True, exist_ok=True)
        landed.write_bytes(b"x")
        kwargs = disks.create.call_args.kwargs
        retry_config = {"file_paths": kwargs["file_paths"], "webhook_item_id_hints": kwargs["item_id_hints"] or {}}
        items, _warnings, _sent = job_runner.build_items(retry_config, registry=disks.registry)
        assert [(i.canonical_path, i.item_id_by_server) for i in items] == [(str(landed), hints)]

    def test_files_from_a_library_listing_are_retried_by_their_local_path(self, env, disks):
        local = self._local(disks, "disk2")
        env.job.config = {"libraries": [], "file_paths": [], "source": "schedule"}

        disks.results.append((local, "markers_waiting", [NOT_IN_LIBRARY_ROW]))
        with patch.object(job_runner, "build_items", return_value=([_item(local)], [], {})):
            job_runner.run_intro_credits_job("j1")

        assert disks.create.call_args.kwargs["file_paths"] == [local]
        assert disks.create.call_args.kwargs["item_id_hints"] is None

    def test_build_items_maps_each_local_path_to_the_path_it_was_sent_as(self, disks):
        (disks.tmp / "other.mkv").write_bytes(b"x")
        local_pick = str(disks.tmp / "other.mkv")

        items, _warnings, sent = job_runner.build_items({"file_paths": [self.RAW, local_pick]}, registry=disks.registry)

        assert sent == {self._local(disks, "disk1"): self.RAW, local_pick: local_pick}
        assert sorted(i.canonical_path for i in items) == sorted(sent)
        _items, _warnings, listed = job_runner.build_items({}, registry=disks.registry)
        assert listed == {}


class TestRetryWait:
    """A retry job waits out its delay before the gate: no slot, cancellable."""

    def _clock(self, monkeypatch, start):
        now = {"t": start}
        monkeypatch.setattr(job_runner, "_utcnow", lambda: now["t"])
        return now

    @pytest.mark.parametrize(
        ("kind", "waiting_for"),
        [
            ({"retry_attempt": 2}, "Retry starting in 120s. Waiting for these files to appear on disk or on a server."),
            (
                {"verify": True},
                "Check starting in 120s. Servers often rescan a replaced file after its markers are sent.",
            ),
            ({}, "Starting in 120s to give the servers time to add these files"),
        ],
        ids=["retry", "verify", "webhook-delay"],
    )
    def test_waits_until_the_retry_is_due_without_a_slot(self, env, monkeypatch, kind, waiting_for):
        start = datetime(2026, 9, 14, 10, 0, tzinfo=UTC)
        now = self._clock(monkeypatch, start)
        due = start + timedelta(seconds=120)
        env.job.config = {
            "file_paths": ["/m/a.mkv"],
            **kind,
            "retry_delay": 120,
            "retry_not_before": due.isoformat(),
        }
        sleeps = []

        def fake_sleep(seconds):
            sleeps.append(seconds)
            env.gate.acquire.assert_not_called()
            now["t"] += timedelta(seconds=60)

        monkeypatch.setattr(job_runner, "time", SimpleNamespace(sleep=fake_sleep))
        with patch.object(job_runner, "build_items", return_value=([_item()], [], {})):
            job_runner.run_intro_credits_job("j1")
        assert len(sleeps) == 2
        env.gate.acquire.assert_called_once()
        first = env.jm.update_progress.call_args_list[0].kwargs
        assert first["retry_eta"] == due.isoformat() and first["retry_wait_total"] == 120
        assert first["current_item"] == waiting_for
        env.jm.update_progress.assert_any_call("j1", retry_eta=None)
        env.dispatcher.submit_items.assert_called_once()

    @pytest.mark.parametrize("not_before", ["2026-09-14T09:00:00+00:00", "not a time", None])
    def test_due_or_unreadable_retry_time_starts_straight_away(self, env, monkeypatch, not_before):
        self._clock(monkeypatch, datetime(2026, 9, 14, 10, 0, tzinfo=UTC))
        env.job.config = {"file_paths": ["/m/a.mkv"], "retry_attempt": 1, "retry_not_before": not_before}
        with patch.object(job_runner, "build_items", return_value=([_item()], [], {})):
            job_runner.run_intro_credits_job("j1")
        env.dispatcher.submit_items.assert_called_once()
        assert not any("retry_eta" in c.kwargs for c in env.jm.update_progress.call_args_list)

    def test_a_file_that_joins_during_the_countdown_moves_the_start(self, env, monkeypatch):
        start = datetime(2026, 9, 14, 10, 0, tzinfo=UTC)
        now = self._clock(monkeypatch, start)
        env.job.config = {"file_paths": ["/m/a.mkv"], "webhook_files": True, "retry_delay": 60,
                          "retry_not_before": (start + timedelta(seconds=60)).isoformat()}  # fmt: skip
        moved = (start + timedelta(seconds=90)).isoformat()
        sleeps = []

        def fake_sleep(_seconds):
            sleeps.append(1)
            env.job.config = {**env.job.config, "retry_not_before": moved}
            now["t"] += timedelta(seconds=30)

        monkeypatch.setattr(job_runner, "time", SimpleNamespace(sleep=fake_sleep))
        with patch.object(job_runner, "build_items", return_value=([_item()], [], {})):
            job_runner.run_intro_credits_job("j1")

        assert len(sleeps) == 3
        assert any(c.kwargs.get("retry_eta") == moved for c in env.jm.update_progress.call_args_list)
        env.gate.acquire.assert_called_once()

    def test_a_file_that_joins_during_the_slot_wait_sends_the_job_back_to_waiting(self, env, monkeypatch):
        start = datetime(2026, 9, 14, 10, 0, tzinfo=UTC)
        now = self._clock(monkeypatch, start)
        env.job.config = {"file_paths": ["/m/a.mkv"], "webhook_files": True, "retry_delay": 60,
                          "retry_not_before": start.isoformat()}  # fmt: skip
        events = []

        def acquire(**_kwargs):
            events.append("acquire")
            if events.count("acquire") == 1:
                env.job.config = {**env.job.config, "retry_not_before": (start + timedelta(seconds=60)).isoformat()}
            return True

        def fake_sleep(_seconds):
            events.append("sleep")
            now["t"] += timedelta(seconds=60)

        env.gate.acquire.side_effect = acquire
        env.gate.release.side_effect = lambda: events.append("release")
        monkeypatch.setattr(job_runner, "time", SimpleNamespace(sleep=fake_sleep))
        with patch.object(job_runner, "build_items", return_value=([_item()], [], {})):
            job_runner.run_intro_credits_job("j1")

        assert events[:4] == ["acquire", "release", "sleep", "acquire"]
        env.dispatcher.submit_items.assert_called_once()

    def test_retry_now_on_the_chain_head_skips_the_rest_of_the_wait(self, env, monkeypatch):
        # POST /api/jobs/<head>/retry-now flags the chain's pending retry, as it does a preview retry.

        start = datetime(2026, 9, 14, 10, 0, tzinfo=UTC)
        self._clock(monkeypatch, start)
        env.job.config = {
            "file_paths": ["/m/a.mkv"],
            "retry_attempt": 1,
            "retry_not_before": (start + timedelta(hours=1)).isoformat(),
        }
        sleeps = []

        def fake_sleep(_seconds):
            sleeps.append(1)
            env.job.config["force_fire_now"] = True

        monkeypatch.setattr(job_runner, "time", SimpleNamespace(sleep=fake_sleep))
        with patch.object(job_runner, "build_items", return_value=([_item()], [], {})):
            job_runner.run_intro_credits_job("j1")
        assert sleeps == [1]
        env.jm.add_log.assert_any_call("j1", "INFO - Retry started now, as you asked")
        env.dispatcher.submit_items.assert_called_once()

    def test_the_countdown_stands_still_while_everything_is_paused(self, env, monkeypatch):
        # As a preview retry's countdown does (Pause all, quiet hours): 60 s waited, 180 s paused, then the other 60 s.
        start = datetime(2026, 9, 14, 10, 0, tzinfo=UTC)
        now = self._clock(monkeypatch, start)
        due = start + timedelta(seconds=120)
        env.job.config = {"file_paths": ["/m/a.mkv"], "retry_attempt": 1, "retry_delay": 120,
                          "retry_not_before": due.isoformat()}  # fmt: skip
        sleeps: list[bool] = []

        def fake_sleep(_seconds):
            sleeps.append(env.sm.processing_paused)
            env.gate.acquire.assert_not_called()
            now["t"] += timedelta(seconds=60)
            if len(sleeps) == 1:
                env.sm.processing_paused = True  # everything is paused 60 s into the wait
            if len(sleeps) == 4:
                env.sm.processing_paused = False  # resumed 180 s later: past the original due time

        monkeypatch.setattr(job_runner, "time", SimpleNamespace(sleep=fake_sleep))
        with patch.object(job_runner, "build_items", return_value=([_item()], [], {})):
            job_runner.run_intro_credits_job("j1")
        assert sleeps == [False, True, True, True, False]
        env.gate.acquire.assert_called_once()
        moved = (due + timedelta(seconds=180)).isoformat()
        env.jm.update_progress.assert_any_call("j1", retry_eta=moved)  # the countdown shows the moved time

    def test_cancelled_while_waiting_never_takes_a_slot(self, env, monkeypatch):
        start = datetime(2026, 9, 14, 10, 0, tzinfo=UTC)
        self._clock(monkeypatch, start)
        env.job.config = {
            "file_paths": ["/m/a.mkv"],
            "retry_attempt": 1,
            "retry_not_before": (start + timedelta(hours=1)).isoformat(),
        }

        def fake_sleep(_seconds):
            env.jm.is_cancellation_requested.return_value = True

        monkeypatch.setattr(job_runner, "time", SimpleNamespace(sleep=fake_sleep))
        job_runner.run_intro_credits_job("j1")
        env.jm.cancel_job.assert_called_once_with("j1")
        env.gate.acquire.assert_not_called()
        env.dispatcher.submit_items.assert_not_called()


class TestLeftoverJobsAfterRestart:
    """Interrupted Intro & Credits jobs that no thread will run must not block their schedule or absorb webhooks."""

    SERVERS = [
        {
            "id": "jf-1",
            "type": "jellyfin",
            "name": "JF",
            "enabled": True,
            "markers": {"enabled": True},
            "libraries": [{"id": "1", "name": "TV", "remote_paths": ["/media/tv"], "enabled": True}],
        }
    ]

    def _boot(self, tmp_path, monkeypatch, *, auto_requeue, age_hours):
        from media_preview_generator.web import app as app_mod
        from media_preview_generator.web.jobs import JobManager

        config_dir = str(tmp_path)
        before = JobManager(config_dir=config_dir)
        scheduled = before.create_job(
            library_name="weekly",
            kind=JOB_KIND_INTRO_CREDITS,
            priority=3,
            parent_schedule_id="sched-1",
            config={"kind": JOB_KIND_INTRO_CREDITS, "libraries": [], "file_paths": []},
        )
        follow_up = before.create_job(
            library_name="follow-up",
            kind=JOB_KIND_INTRO_CREDITS,
            priority=2,
            config={"kind": JOB_KIND_INTRO_CREDITS, "file_paths": ["/media/tv/S/X.mkv"], "follows_job_id": "p"},
        )
        preview = before.create_job(library_name="preview", config={"webhook_paths": ["/media/tv/S/X.mkv"]})

        after = JobManager(config_dir=config_dir)
        # jobs.db never rewrites created_at, so age the loaded rows the way a long wait in the queue would.
        stamp = (datetime.now(UTC) - timedelta(hours=age_hours)).isoformat()
        for job in after.get_all_jobs():
            job.created_at = stamp
        monkeypatch.setattr(app_mod, "get_job_manager", lambda: after)
        settings = {
            "auto_requeue_on_restart": auto_requeue,
            "requeue_max_age_minutes": 720,
            "media_servers": self.SERVERS,
        }
        sm = MagicMock(processing_paused=False)
        sm.get.side_effect = lambda key, default=None: settings.get(key, default)
        monkeypatch.setattr("media_preview_generator.web.settings_manager.get_settings_manager", lambda *a: sm)
        with patch("media_preview_generator.web.routes._start_job_async") as start:
            app_mod._requeue_interrupted_on_startup(config_dir)
        return after, sm, start, (scheduled.id, follow_up.id, preview.id)

    @pytest.mark.parametrize(("auto_requeue", "age_hours"), [(False, 0), (True, 13)], ids=["requeue-off", "too-old"])
    def test_unrevived_jobs_are_failed_so_schedules_and_webhooks_start_new_ones(
        self, tmp_path, monkeypatch, auto_requeue, age_hours
    ):
        from media_preview_generator.markers import triggers
        from media_preview_generator.web.jobs import JobStatus
        from media_preview_generator.web.scheduler import _start_scheduled_intro_credits_job

        after, sm, start, (scheduled_id, follow_up_id, preview_id) = self._boot(
            tmp_path, monkeypatch, auto_requeue=auto_requeue, age_hours=age_hours
        )

        start.assert_not_called()
        for job_id in (scheduled_id, follow_up_id):
            job = after.get_job(job_id)
            assert job.status is JobStatus.FAILED
            assert job.error == "Interrupted by a restart and not resumed"
            assert job.completed_at
        # Settled too: left PENDING with no thread, the next resume would start it.
        assert after.get_job(preview_id).status is JobStatus.FAILED
        stored = type(after)(config_dir=str(tmp_path)).get_job(scheduled_id)
        assert stored.status is JobStatus.FAILED

        create = MagicMock()
        with (
            patch("media_preview_generator.web.jobs.get_job_manager", lambda *a, **k: after),
            patch("media_preview_generator.markers.triggers.create_intro_credits_job", create),
        ):
            _start_scheduled_intro_credits_job(MagicMock(), "sched-1", [], "TV", None, None)
        create.assert_called_once()

        with (
            patch.object(triggers, "get_settings_manager", lambda: sm),
            patch.object(triggers, "get_job_manager", lambda: after),
            patch.object(triggers, "start_intro_credits_job_async"),
        ):
            new_follow_up = triggers.submit_webhook_follow_up(
                preview_job_id="p2", paths=["/media/tv/S/X.mkv"], source="sonarr"
            )
        assert new_follow_up is not None

    def test_revived_jobs_are_not_failed(self, tmp_path, monkeypatch):
        from media_preview_generator.web.jobs import JobStatus

        after, _sm, start, (scheduled_id, follow_up_id, preview_id) = self._boot(
            tmp_path, monkeypatch, auto_requeue=True, age_hours=0
        )
        assert {c.args[0] for c in start.call_args_list} == {scheduled_id, follow_up_id, preview_id}
        assert all(after.get_job(j).status is JobStatus.PENDING for j in (scheduled_id, follow_up_id, preview_id))


class TestStartAsync:
    @pytest.fixture(autouse=True)
    def existing_job(self, monkeypatch):
        jm = MagicMock()
        from media_preview_generator.web.jobs import Job

        jm.get_job.side_effect = lambda job_id: Job(id=job_id, kind=JOB_KIND_INTRO_CREDITS)
        monkeypatch.setattr(job_runner, "get_job_manager", lambda: jm)

    def test_starts_one_daemon_thread_and_forgets_the_job_when_it_ends(self, monkeypatch):
        runs = []
        monkeypatch.setattr(job_runner, "run_intro_credits_job", runs.append)
        with patch.object(admission, "threading") as threading_mod:
            job_runner.start_intro_credits_job_async("start-1")
        threading_mod.Thread.assert_called_once()
        assert threading_mod.Thread.call_args.kwargs["daemon"] is True
        assert "start-1" in admission._inflight_jobs
        threading_mod.Thread.call_args.kwargs["target"]()
        assert runs == ["start-1"]
        assert "start-1" not in admission._inflight_jobs

    def test_duplicate_start_while_in_flight_is_ignored(self, monkeypatch):
        monkeypatch.setattr(job_runner, "run_intro_credits_job", MagicMock(side_effect=AssertionError("ran twice")))
        with admission._inflight_lock:
            admission._inflight_jobs.add("start-3")
        try:
            with patch.object(admission, "threading") as threading_mod:
                job_runner.start_intro_credits_job_async("start-3")
            threading_mod.Thread.assert_not_called()
        finally:
            admission._inflight_jobs.discard("start-3")

    def test_a_crashing_run_still_forgets_the_job(self, monkeypatch):
        monkeypatch.setattr(job_runner, "run_intro_credits_job", MagicMock(side_effect=RuntimeError("boom")))
        with pytest.raises(RuntimeError):
            job_runner.start_intro_credits_job_async("start-4")
        assert "start-4" not in admission._inflight_jobs

    def test_a_thread_that_cant_start_raises_and_leaves_the_job_startable(self, monkeypatch):
        runs = []
        monkeypatch.setattr(job_runner, "run_intro_credits_job", runs.append)
        with patch.object(admission, "threading") as threading_mod:
            threading_mod.Thread.return_value.start.side_effect = RuntimeError("can't start new thread")
            with pytest.raises(RuntimeError, match="can't start new thread"):
                job_runner.start_intro_credits_job_async("start-6")
        assert "start-6" not in admission._inflight_jobs
        job_runner.start_intro_credits_job_async("start-6")
        assert runs == ["start-6"]

    @pytest.mark.parametrize(
        ("overrides", "updated"),
        [
            (None, None),
            ({}, None),
            ({"force": False}, None),
            ({"force": True, "libraries": []}, {"force": True}),
            ({"retry_not_before": "t"}, {"retry_not_before": "t"}),
            # A resume's snapshot must not bring back an old pause, resource wait or checkpoint.
            (
                {
                    "pause_reasons": ["schedule"],
                    "paused_by_schedule": True,
                    "resource_wait": {"reason": "x"},
                    "parked_checkpoint": "c1",
                },
                None,
            ),
        ],
    )
    def test_config_overrides_are_merged_only_when_they_change_something(self, monkeypatch, overrides, updated):
        jm = MagicMock()
        jm.get_job.return_value = MagicMock(config={"force": False, "libraries": []})
        monkeypatch.setattr(job_runner, "get_job_manager", lambda: jm)
        monkeypatch.setattr(job_runner, "run_intro_credits_job", lambda jid: None)
        job_runner.start_intro_credits_job_async("start-5", overrides)
        jm.update_job_config.assert_not_called()
        if updated is None:
            jm.merge_job_config.assert_not_called()
        else:
            jm.merge_job_config.assert_called_once_with("start-5", updated)

    def test_a_key_another_thread_writes_while_the_overrides_merge_is_kept(self, tmp_path, monkeypatch):
        from media_preview_generator.web.jobs import PAUSED_BY_SCHEDULE, JobManager

        jm = JobManager(config_dir=str(tmp_path))
        job = jm.create_job(library_name="A", kind=JOB_KIND_INTRO_CREDITS, config={"libraries": [], "force": False})
        jm.start_job(job.id)
        last_active_at = job.config["last_active_at"]
        # A stop tick between the resume's read of the config and its write (either writer).
        for writer in ("update_job_config", "merge_job_config"):
            real = getattr(jm, writer)

            def pause_then_write(*args, _real=real, **kwargs):
                jm.request_pause(job.id, by_schedule=True)
                return _real(*args, **kwargs)

            monkeypatch.setattr(jm, writer, pause_then_write)
        monkeypatch.setattr(job_runner, "get_job_manager", lambda: jm)
        monkeypatch.setattr(job_runner, "run_intro_credits_job", lambda jid: None)
        job_runner.start_intro_credits_job_async(job.id, {"libraries": [], "force": True})
        assert jm.get_job(job.id).config == {
            "libraries": [],
            "force": True,
            "last_active_at": last_active_at,
            PAUSED_BY_SCHEDULE: True,
            "pause_reasons": ["schedule"],
        }


@pytest.mark.parametrize(("kind", "delegated"), [(JOB_KIND_INTRO_CREDITS, True), (JOB_KIND_PREVIEWS, False)])
def test_start_job_async_delegates_by_kind(kind, delegated, monkeypatch):
    jm = MagicMock()
    jm.get_job.return_value = MagicMock(kind=kind, config={})
    monkeypatch.setattr(preview_runner, "get_job_manager", lambda: jm)
    job_id = f"job-delegation-{kind}"
    with (
        patch("media_preview_generator.markers.job_runner.start_intro_credits_job_async") as start,
        patch.object(admission, "threading") as threading_mod,
    ):
        preview_runner._start_job_async(job_id, {"a": 1})
    admission._inflight_jobs.discard(job_id)
    if delegated:
        start.assert_called_once_with(job_id, {"a": 1})
        threading_mod.Thread.assert_not_called()
    else:
        start.assert_not_called()
        threading_mod.Thread.assert_called_once()
        threading_mod.Thread.return_value.start.assert_called_once()


@pytest.mark.parametrize("lookup", [None, RuntimeError("jobs.db locked")])
def test_start_job_async_does_not_start_when_the_job_cant_be_read(lookup, monkeypatch):
    jm = MagicMock()
    if isinstance(lookup, Exception):
        jm.get_job.side_effect = lookup
    else:
        jm.get_job.return_value = lookup
    monkeypatch.setattr(preview_runner, "get_job_manager", lambda: jm)
    job_id = f"job-delegation-fallback-{type(lookup).__name__}"
    with (
        patch("media_preview_generator.markers.job_runner.start_intro_credits_job_async") as start,
        patch.object(admission, "threading") as threading_mod,
        patch.object(preview_runner, "logger") as log,
    ):
        preview_runner._start_job_async(job_id, None)
    start.assert_not_called()
    threading_mod.Thread.assert_not_called()
    assert job_id not in admission._inflight_jobs
    if isinstance(lookup, Exception):
        log.error.assert_called_once()


@pytest.mark.parametrize("current_status", [None, "cancelled", "completed", "failed", "pending"])
def test_start_job_async_rechecks_terminal_or_deleted_job_before_spawning(current_status, monkeypatch):
    from media_preview_generator.web.jobs import Job

    queued = Job(id=f"job-reread-{current_status}", kind=JOB_KIND_PREVIEWS, status=JobStatus.PENDING)
    current = Job(id=queued.id, status=JobStatus(current_status)) if current_status else None
    jm = MagicMock()
    jm.get_job.side_effect = [queued, current]
    monkeypatch.setattr(preview_runner, "get_job_manager", lambda: jm)
    job_id = f"job-reread-{current_status}"
    with (
        patch("media_preview_generator.web.webhooks.ensure_pending_webhook", return_value=False) as debounce,
        patch.object(admission, "threading") as threading_mod,
    ):
        try:
            preview_runner._start_job_async(job_id)
            debounce.assert_called_once_with(job_id)
            assert jm.get_job.call_args_list == [call(job_id), call(job_id)]
            if current_status == "pending":
                threading_mod.Thread.return_value.start.assert_called_once()
            else:
                threading_mod.Thread.assert_not_called()
                assert job_id not in admission._inflight_jobs
        finally:
            admission._inflight_jobs.discard(job_id)


@pytest.mark.parametrize("known_status", ["pending", "cancelled", "completed", "failed"])
def test_start_job_async_uses_last_known_status_when_locked_reread_fails(known_status, monkeypatch):
    from media_preview_generator.web.jobs import Job

    queued = Job(id=f"job-reread-failure-{known_status}", kind=JOB_KIND_PREVIEWS, status=JobStatus(known_status))
    jm = MagicMock()
    jm.get_job.side_effect = [queued, RuntimeError("jobs.db locked")]
    monkeypatch.setattr(preview_runner, "get_job_manager", lambda: jm)
    job_id = f"job-reread-failure-{known_status}"
    with (
        patch("media_preview_generator.web.webhooks.ensure_pending_webhook", return_value=False),
        patch.object(admission, "threading") as threading_mod,
    ):
        try:
            preview_runner._start_job_async(job_id)
            assert jm.get_job.call_args_list == [call(job_id), call(job_id)]
            if known_status == "pending":
                threading_mod.Thread.return_value.start.assert_called_once()
            else:
                threading_mod.Thread.assert_not_called()
                assert job_id not in admission._inflight_jobs
        finally:
            admission._inflight_jobs.discard(job_id)


class TestShareStep:
    """The job ends by sending what is due to TheIntroDB; its warnings reach the job's completion."""

    WARNING = "Couldn't share with TheIntroDB: it refused your key."

    def _run(self, env, send):
        with (
            patch.object(job_runner.share, "send_ready", send),
            patch.object(job_runner, "build_items", return_value=([_item()], [], {})),
        ):
            job_runner.run_intro_credits_job("j1")

    def test_it_runs_before_the_job_finishes_and_its_warning_reaches_the_completion(self, env):
        order = []
        send = MagicMock(side_effect=lambda **kw: order.append("share") or [self.WARNING])
        env.jm.complete_job.side_effect = lambda *a, **kw: order.append("complete")
        self._run(env, send)
        assert order == ["share", "complete"]
        env.jm.complete_job.assert_called_once_with("j1", warning=self.WARNING)

    def test_it_passes_the_jobs_store_settings_and_checks(self, env):
        send = MagicMock(return_value=[])
        self._run(env, send)
        kwargs = send.call_args.kwargs
        assert kwargs["store"] is env.ctx.store and kwargs["settings"] is env.ctx.settings
        env.jm.is_pause_requested.return_value = False
        env.sm.processing_paused = False
        assert kwargs["cancel_check"]() is False and kwargs["pause_check"]() is False
        env.jm.is_pause_requested.return_value = True
        assert kwargs["pause_check"]() is True
        env.jm.is_pause_requested.return_value = False
        env.sm.processing_paused = True
        assert kwargs["pause_check"]() is True

    def test_the_step_itself_sends_nothing_once_the_job_is_cancelled(self, env):
        send = MagicMock(return_value=[])
        with patch.object(job_runner.share, "send_ready", send):
            assert job_runner._share_step(env.jm, "j1", env.ctx, lambda: True) == []
        send.assert_not_called()

    def test_a_job_cancelled_while_its_files_run_shares_nothing(self, env):
        env.tracker.wait.side_effect = lambda timeout=None: (
            setattr(env.jm.is_cancellation_requested, "return_value", True) or True
        )
        send = MagicMock(return_value=[])
        self._run(env, send)
        env.dispatcher.submit_items.assert_called_once()
        env.jm.cancel_job.assert_called_once_with("j1")
        send.assert_not_called()

    def test_a_step_that_fails_never_fails_the_job(self, env):
        self._run(env, MagicMock(side_effect=RuntimeError("boom")))
        env.jm.complete_job.assert_called_once_with("j1", warning=None)

    def test_a_job_with_nothing_to_check_does_not_share(self, env):
        send = MagicMock(return_value=[])
        with (
            patch.object(job_runner.share, "send_ready", send),
            patch.object(job_runner, "build_items", return_value=([], [], {})),
        ):
            job_runner.run_intro_credits_job("j1")
        send.assert_not_called()

    def test_a_job_whose_files_all_finished_before_a_restart_still_shares(self, env, tmp_path):
        item = _item(str(tmp_path / "a.mkv"))
        send = MagicMock(return_value=[self.WARNING])
        with (
            patch.object(job_runner.share, "send_ready", send),
            patch.object(job_runner, "build_items", return_value=([item], [], {})),
            patch.object(
                job_runner, "_skip_finished_before_restart", return_value=([], {"markers_published": 1}, set(), {})
            ),
            patch.object(job_runner, "start_fingerprint_sweep"),
        ):
            job_runner.run_intro_credits_job("j1")
        send.assert_called_once()
        env.jm.complete_job.assert_called_once_with("j1", warning=self.WARNING)
