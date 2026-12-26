"""Which files an Intro & Credits job takes, and how the job is started."""

from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.job_kinds import JOB_KIND_INTRO_CREDITS, JOB_KIND_PREVIEWS
from media_preview_generator.jobs import admission, job_files, lifecycle, preview_job
from media_preview_generator.jobs import start as preview_runner
from media_preview_generator.markers import job_runner
from media_preview_generator.processing.types import ProcessableItem
from media_preview_generator.scan_filters import ScanFilters
from media_preview_generator.servers.base import Library, ServerConfig, ServerType
from tests.markers.fakes import (
    FakeRegistry,
    list_marker_files,
    server_config,
)


def _fake_listing(paths=lambda cfg: [], failures=()):
    """A stand-in for ``orchestrator.enumerate_items_for_servers`` that lists ``paths(cfg)`` on each server.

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
            "media_preview_generator.jobs.orchestrator.resolve_webhook_path_to_canonical",
            side_effect=lambda p, configs, log_resolution=True: (p, []),
        ) as resolve:
            items, warnings, _sent = list_marker_files(cfg, registry=reg)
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
        with patch("media_preview_generator.jobs.orchestrator.enumerate_items_for_servers") as enumerate_items:
            items, warnings, sent = list_marker_files({key: True}, registry=reg)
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
            "media_preview_generator.jobs.orchestrator.resolve_webhook_path_to_canonical",
            return_value=("/media/tv/Show/S01E01.mkv", []),
        ):
            items, _, sent = list_marker_files(cfg, registry=reg)
        assert [(i.canonical_path, i.item_id_by_server) for i in items] == [
            ("/media/tv/Show/S01E01.mkv", {"jf-1": "jf-item", "plex-1": "4242"})  # the first sender's id wins a clash
        ]
        assert sent == {"/media/tv/Show/S01E01.mkv": "/sonarr/tv/Show/S01E01.mkv"}

    def test_file_paths_are_resolved_to_the_canonical_local_path(self):
        reg = FakeRegistry({"jf-1": server_config("jf-1", ServerType.JELLYFIN)})
        with patch(
            "media_preview_generator.jobs.orchestrator.resolve_webhook_path_to_canonical",
            return_value=("/media/tv/Show/S01E01.mkv", []),
        ):
            items, _, _sent = list_marker_files(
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
            "media_preview_generator.jobs.orchestrator.enumerate_items_for_servers", side_effect=fake_enumerate
        ) as enum:
            items, warnings, _sent = list_marker_files(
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
            patch("media_preview_generator.jobs.orchestrator.enumerate_items_for_servers", side_effect=fake_enumerate),
            patch.object(job_files.random, "Random", return_value=MagicMock(shuffle=shuffled)),
        ):
            items, _, _ = list_marker_files({"libraries": []}, registry=reg, sort_by=sort_by)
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
        with patch("media_preview_generator.jobs.orchestrator.enumerate_items_for_servers", side_effect=fake_enumerate):
            list_marker_files(cfg, registry=reg)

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
        with patch("media_preview_generator.jobs.orchestrator.enumerate_items_for_servers", side_effect=fake_enumerate):
            _items, warnings, _sent = list_marker_files(cfg, registry=reg)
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
            "media_preview_generator.jobs.orchestrator.enumerate_items_for_servers", side_effect=fake_enumerate
        ) as enum:
            items, warnings, _sent = list_marker_files({}, registry=reg)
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
            "media_preview_generator.jobs.orchestrator.enumerate_items_for_servers", return_value=([], [])
        ) as enum:
            items, warnings, _sent = list_marker_files(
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

        items, warnings, sent = list_marker_files({"file_paths": [raw]}, registry=reg)

        assert [i.canonical_path for i in items] == [str(episode)]
        assert sent == {str(episode): raw}
        assert list(marker_matches(items[0].canonical_path, reg.configs())) == ["jf-1"]
        assert warnings == []

    def test_a_cancelled_job_builds_no_items_from_a_folder(self, tmp_path):
        season = tmp_path / "tv" / "Show" / "Season 01"
        season.mkdir(parents=True)
        (season / "S01E01.mkv").write_bytes(b"x")
        reg = FakeRegistry({"jf-1": server_config("jf-1", ServerType.JELLYFIN)})

        items, _warnings, sent = list_marker_files(
            {"file_paths": [str(tmp_path / "tv" / "Show")]}, registry=reg, cancel_check=lambda: True
        )

        assert items == [] and sent == {}

    def test_enumerated_duplicates_keep_the_first_item(self):
        reg = FakeRegistry({"jf-1": server_config("jf-1", ServerType.JELLYFIN)})
        first = ProcessableItem("/media/tv/S/a.mkv", "jf-1", {"jf-1": "x"})
        with patch(
            "media_preview_generator.jobs.orchestrator.enumerate_items_for_servers",
            return_value=([(None, first), (None, ProcessableItem("/media/tv/S/a.mkv", "jf-1"))], []),
        ):
            items, _, _sent = list_marker_files({}, registry=reg)
        assert items == [first]


class TestStartAsync:
    @pytest.fixture(autouse=True)
    def existing_job(self, monkeypatch):
        jm = MagicMock()
        from media_preview_generator.web.job_models import Job

        jm.get_job.side_effect = lambda job_id: Job(id=job_id, kind=JOB_KIND_INTRO_CREDITS)
        monkeypatch.setattr(job_runner, "get_job_manager", lambda: jm)
        monkeypatch.setattr(lifecycle, "get_job_manager", lambda: jm)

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
            # What a pause left of the countdown is the waiting job's own.
            ({"retry_wait_left_s": 90, "retry_held_until": "t"}, None),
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
        monkeypatch.setattr(lifecycle, "get_job_manager", lambda: jm)
        monkeypatch.setattr(job_runner, "run_intro_credits_job", lambda jid: None)
        job_runner.start_intro_credits_job_async("start-5", overrides)
        if updated is None:
            jm.merge_job_config.assert_not_called()
        else:
            jm.merge_job_config.assert_called_once_with("start-5", updated)

    def test_an_older_snapshot_does_not_move_a_due_time_back(self, monkeypatch):
        jm = MagicMock()
        jm.get_job.return_value = MagicMock(config={"force": False, "retry_not_before": "later"})
        monkeypatch.setattr(job_runner, "get_job_manager", lambda: jm)
        monkeypatch.setattr(lifecycle, "get_job_manager", lambda: jm)
        monkeypatch.setattr(job_runner, "run_intro_credits_job", lambda jid: None)
        job_runner.start_intro_credits_job_async("start-7", {"force": False, "retry_not_before": "earlier"})
        jm.merge_job_config.assert_not_called()

    def test_a_key_another_thread_writes_while_the_overrides_merge_is_kept(self, tmp_path, monkeypatch):
        from media_preview_generator.web.job_models import PAUSED_BY_SCHEDULE
        from media_preview_generator.web.jobs import JobManager

        jm = JobManager(config_dir=str(tmp_path))
        job = jm.create_job(library_name="A", kind=JOB_KIND_INTRO_CREDITS, config={"libraries": [], "force": False})
        jm.start_job(job.id)
        last_active_at = job.config["last_active_at"]
        # A stop tick between the resume's read of the config and its write (either writer).
        for writer in ("update_job_config_if_pending", "merge_job_config"):
            real = getattr(jm, writer)

            def pause_then_write(*args, _real=real, **kwargs):
                jm.request_pause(job.id, by_schedule=True)
                return _real(*args, **kwargs)

            monkeypatch.setattr(jm, writer, pause_then_write)
        monkeypatch.setattr(job_runner, "get_job_manager", lambda: jm)
        monkeypatch.setattr(lifecycle, "get_job_manager", lambda: jm)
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
    monkeypatch.setattr(preview_job, "get_job_manager", lambda: jm)
    job_id = f"job-delegation-{kind}"
    with (
        patch("media_preview_generator.markers.job_runner.start_intro_credits_job_async") as start,
        patch.object(admission, "threading") as threading_mod,
    ):
        preview_runner.start_job_async(job_id, {"a": 1})
    admission._inflight_jobs.discard(job_id)
    if delegated:
        start.assert_called_once_with(job_id, {"a": 1})
        threading_mod.Thread.assert_not_called()
    else:
        start.assert_not_called()
        threading_mod.Thread.assert_called_once()
        threading_mod.Thread.return_value.start.assert_called_once()
