"""What ``start_job_async`` forwards to the run and keeps of its answer."""

# ruff: noqa: F811 - imported fixtures

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from media_preview_generator.jobs.run_result import RunResult
from media_preview_generator.jobs.start import start_job_async
from media_preview_generator.web.job_models import JobStatus
from media_preview_generator.web.jobs import get_job_manager
from tests.journeys.start_job_helpers import _chain_env, _instant_retry_countdown, app  # noqa: F401 - fixtures

pytestmark = pytest.mark.journey


# ---------------------------------------------------------------------------
# Branch 1: happy path — start_job_async actually invokes run_processing
# ---------------------------------------------------------------------------


class TestStartJobAsyncHappyPath:
    """Real job → real ``start_job_async`` → orchestrator ``run_processing``
    invoked with a real Config carrying the legacy Plex view derived from
    ``media_servers[0]``. This is the bare-bones contract the function has
    promised since day 1. No retry, no overrides, no pin."""

    def test_basic_dispatch_invokes_run_processing_with_real_config(self, app, tmp_path):
        captured: dict = {}

        def fake_run_processing(config, selected_gpus, **kwargs):
            captured["config"] = config
            captured["selected_gpus"] = list(selected_gpus or [])
            captured["kwargs"] = dict(kwargs)
            return RunResult(outcome={"generated": 0})

        with _chain_env(app, fake_run_processing, backoff=False):
            job = get_job_manager().create_job(library_name="Movies", config={})
            start_job_async(job.id, config_overrides=None)

        assert "config" in captured, "run_processing was never invoked — start_job_async wiring broken"

        # Legacy Plex view derived from media_servers[0] — confirms
        # derive_legacy_plex_view actually ran on the path through
        # start_job_async.
        assert captured["config"].plex_url == "http://plex:32400", (
            f"plex_url should be hydrated from media_servers[0].url; got {captured['config'].plex_url!r}. "
            f"A regression that stops calling derive_legacy_plex_view would leave it empty/None."
        )
        assert captured["config"].plex_token == "tok", (
            f"plex_token should be hydrated from media_servers[0].auth.token; got {captured['config'].plex_token!r}"
        )

        # Critical kwarg: job_id must be threaded all the way through so
        # the dispatcher can route worker outcomes back to this job.
        assert captured["kwargs"].get("job_id") == job.id, (
            f"run_processing must receive job_id={job.id!r} so dispatcher can attribute worker outcomes; "
            f"got {captured['kwargs'].get('job_id')!r}"
        )

        # Cancel + pause checks must be wired so the job is interruptible.
        assert callable(captured["kwargs"].get("cancel_check")), (
            "cancel_check callable must be passed to run_processing; otherwise cancel API can't stop the job"
        )
        assert callable(captured["kwargs"].get("pause_check")), (
            "pause_check callable must be passed to run_processing; otherwise pause API can't quiesce dispatch"
        )

        # Job ended in a terminal state (not stuck pending).
        final = get_job_manager().get_job(job.id)
        assert final is not None
        assert final.status is JobStatus.COMPLETED, f"got {final.status.value!r}: {final.error}"

    def test_job_is_running_by_the_time_run_processing_is_entered(self, app, tmp_path):
        """A job is PENDING while it waits (gate, retry backoff, pause) and RUNNING once it is admitted, before
        library listing and path resolution. A job still PENDING inside ``run_processing`` would show "Pending"
        through a long listing. PENDING while queued is covered in test_journey_startup_gate.py.
        """

        status_snapshots: list[str] = []

        def fake_run_processing(config, selected_gpus, **kwargs):
            # Snapshot status as seen AT the moment run_processing is
            # invoked. By then the gate has admitted us AND
            # start_job has flipped the status — so we must see
            # RUNNING here, NOT PENDING.
            jm = get_job_manager()
            for jid in list(jm._jobs.keys()):
                status_snapshots.append(jm._jobs[jid].status.value)
            return RunResult(outcome={"generated": 0})

        with _chain_env(app, fake_run_processing, backoff=False):
            job = get_job_manager().create_job(library_name="Movies", config={})
            start_job_async(job.id, config_overrides=None)

        assert status_snapshots, "run_processing never ran — test setup broken"
        # Must be RUNNING by the time run_processing is entered (gate
        # was passed + start_job fired just before). A PENDING value
        # here means the gate-acquire isn't calling start_job and the
        # user would see "Pending" during library enumeration —
        # the exact regression this pins.
        assert all(s == JobStatus.RUNNING.value for s in status_snapshots), (
            f"Job must be RUNNING by the time run_processing is entered "
            f"(gate-acquire transitions PENDING → RUNNING). "
            f"Status snapshots during run_processing: {status_snapshots}. "
            f"A PENDING value here means a large-library scan would sit "
            f"at 'Pending' for 30-120s while actively querying — the "
            f"exact regression this test pins."
        )


# ---------------------------------------------------------------------------
# Branch 3: regenerate=True propagates to Config.regenerate_thumbnails
# ---------------------------------------------------------------------------


class TestStartJobAsyncRegeneratePropagation:
    """``config_overrides['force_generate'] = True`` must flip
    ``Config.regenerate_thumbnails`` on for this job. A regression that
    drops the override would silently re-use stale .meta journal entries
    and skip files the user explicitly asked to regenerate (the Force
    Regenerate button on the Jobs page)."""

    def test_force_generate_override_sets_regenerate_thumbnails_on_config(self, app, tmp_path):
        captured: dict = {}

        def fake_run_processing(config, selected_gpus, **kwargs):
            captured["regenerate_thumbnails"] = bool(config.regenerate_thumbnails)
            return RunResult(outcome={"generated": 0})

        with _chain_env(app, fake_run_processing, backoff=False):
            job = get_job_manager().create_job(library_name="Movies", config={})
            start_job_async(job.id, config_overrides={"force_generate": True})

        assert captured.get("regenerate_thumbnails") is True, (
            f"force_generate=True override must set Config.regenerate_thumbnails=True; "
            f"got {captured.get('regenerate_thumbnails')!r}. A regression here silently ignores "
            f"the user clicking Force Regenerate."
        )


# ---------------------------------------------------------------------------
# Branch 4: webhook_item_id_hints propagate to Config.webhook_item_id_hints
# ---------------------------------------------------------------------------


class TestStartJobAsyncWebhookHintsPropagation:
    """Vendor webhooks (Plex/Emby/Jellyfin) carry ``{path: {server_id:
    item_id}}`` hints so the orchestrator skips a slow Plex round trip.
    A regression that drops hints silently degrades to "look this file up
    in Plex" — fatal on a Plex-less install (Emby/Jellyfin only) where
    Plex isn't even configured. Pin the propagation contract."""

    def test_webhook_item_id_hints_land_on_config(self, app, tmp_path):
        captured: dict = {}
        hints_in = {"/data/tv/Show/S01E01.mkv": {"emby-1": "abc123"}}

        def fake_run_processing(config, selected_gpus, **kwargs):
            captured["hints"] = getattr(config, "webhook_item_id_hints", None)
            return RunResult(outcome={"generated": 0})

        with _chain_env(app, fake_run_processing, backoff=False):
            job = get_job_manager().create_job(library_name="Show", config={})
            start_job_async(
                job.id,
                config_overrides={
                    "webhook_paths": ["/data/tv/Show/S01E01.mkv"],
                    "webhook_item_id_hints": hints_in,
                },
            )

        # Strict equality: the hints dict must arrive byte-for-byte the same.
        assert captured.get("hints") == hints_in, (
            f"webhook_item_id_hints override must reach Config.webhook_item_id_hints unchanged; "
            f"got {captured.get('hints')!r}. A regression here means Emby/Jellyfin webhooks would "
            f"fall back to a Plex lookup and 500 on Plex-less installs."
        )


# ---------------------------------------------------------------------------
# Branch 5: server_id pin → Config.server_id_filter
# ---------------------------------------------------------------------------


class TestStartJobAsyncServerIdPin:
    """``config_overrides['server_id'] = 'emby-1'`` must:
    1. set ``Config.server_id_filter = 'emby-1'`` (downstream dispatch
       filters publishers to this id)
    2. project the legacy Plex view from the pinned server when it is a Plex server. A pin to Emby or
       Jellyfin has no Plex view of its own, so the first enabled Plex is used; publishing is still limited
       to the pinned server by the filter."""

    def test_server_id_pin_to_emby_sets_filter_and_keeps_the_first_plex_view(self, app, tmp_path):
        captured: dict = {}

        def fake_run_processing(config, selected_gpus, **kwargs):
            captured["server_id_filter"] = getattr(config, "server_id_filter", None)
            captured["plex_url"] = config.plex_url
            return RunResult(outcome={"generated": 0})

        with _chain_env(app, fake_run_processing, backoff=False):
            job = get_job_manager().create_job(library_name="Movies", config={})
            start_job_async(
                job.id,
                config_overrides={
                    "webhook_paths": ["/data/movies/x.mkv"],
                    "server_id": "emby-1",
                },
            )

        assert captured.get("server_id_filter") == "emby-1", (
            f"server_id override must reach Config.server_id_filter exactly; "
            f"got {captured.get('server_id_filter')!r}. A regression silently fans out to every "
            f"configured server, which is the multi-server publisher-mismatch class of bug."
        )
        assert captured["plex_url"] == "http://plex:32400"

    def test_server_id_pin_to_plex_projects_pinned_server_view(self, app, tmp_path):
        """With two Plex servers, a job pinned to the second gets the second's URL, token, config folder and name,
        not the first enabled Plex's."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        second_folder = tmp_path / "second_plex_cfg"
        (second_folder / "Media" / "localhost").mkdir(parents=True)
        settings = get_settings_manager()
        settings.set(
            "media_servers",
            [
                *settings.get("media_servers"),
                {
                    "id": "plex-2",
                    "type": "plex",
                    "name": "Plex Second",
                    "enabled": True,
                    "url": "http://plex-second:32400",
                    "auth": {"token": "tok-second"},
                    "libraries": [{"id": "1", "name": "Movies", "enabled": True}],
                    "output": {"adapter": "plex_bundle", "plex_config_folder": str(second_folder)},
                },
            ],
        )
        captured: dict = {}

        def fake_run_processing(config, selected_gpus, **kwargs):
            captured.update(
                server_id_filter=config.server_id_filter,
                plex_url=config.plex_url,
                plex_token=config.plex_token,
                plex_config_folder=config.plex_config_folder,
                server_display_name=config.server_display_name,
            )
            return RunResult(outcome={"generated": 0})

        with _chain_env(app, fake_run_processing, backoff=False):
            job = get_job_manager().create_job(library_name="Movies", config={})
            start_job_async(job.id, config_overrides={"webhook_paths": ["/data/movies/x.mkv"], "server_id": "plex-2"})

        assert captured == {
            "server_id_filter": "plex-2",
            "plex_url": "http://plex-second:32400",
            "plex_token": "tok-second",
            "plex_config_folder": str(second_folder),
            "server_display_name": "Plex Second",
        }


# ---------------------------------------------------------------------------
# Branch 6: the webhook_resolution payload
# ---------------------------------------------------------------------------


class TestStartJobAsyncSimplifiedPayload:
    """What the job does with the orchestrator's ``webhook_resolution`` payload: each unresolved path gets a
    Files-panel row carrying its own path-mapping hint, and a file a node failed stays a failure."""

    def test_a_file_its_node_failed_is_a_failure_not_a_file_no_server_found(self, app, tmp_path):
        """A file a node dropped twice was found and owned: the job said "no configured library matches
        it" and "5 not found on any server". Its failed row stays, it gets no "not found" row or hint, and the retry
        line names the node."""

        path = "/media/tv/Show/S01E07.mkv"
        why = "node lab-gpu unavailable (it dropped the file twice)"
        runs: list[str] = []

        def fake_run_processing(config, selected_gpus, **kwargs):
            runs.append("run")
            jm = get_job_manager()
            target = (jm.get_job(kwargs.get("job_id") or "") or SimpleNamespace(config={})).config.get(
                "parent_job_id"
            ) or kwargs.get("job_id")
            if target:
                jm.record_file_result(target, path, "failed", why, "GPU 0")
            return RunResult(
                outcome={"generated": 0, "failed": 1},
                webhook_resolution={
                    "unresolved_paths": [],
                    "node_failed": {path: why},
                    "resolved_count": 1,
                    "total_paths": 1,
                    "path_hints": [],
                },
            )

        with _chain_env(app, fake_run_processing):
            jm = get_job_manager()
            job = jm.create_job(library_name="TV", config={"source": "sonarr"})
            start_job_async(job.id, config_overrides={"webhook_paths": [path], "webhook_retry_count": 1})
            logs = jm.get_logs(job.id) or []
            rows = [r for r in jm.get_file_results(job.id) if r.get("file") == path]

        assert not any("not found on any server" in line or "no configured library" in line for line in logs)
        assert any(f"1 failed: {why}, retry scheduled in" in line for line in logs), logs
        assert rows and all(r["outcome"] == "failed" for r in rows)
        assert len(runs) == 2  # still retried once, as any failed webhook file is

    def test_multi_path_webhook_each_row_gets_its_own_hint(self, app, tmp_path):
        """Multi-path webhook with DIFFERENT mismatches per
        path: each file_result row must carry the hint for THAT path,
        not slot 0 of the flat list.

        Pre-fix bug: ``unresolved_detail = path_hints[0]`` smeared the
        same hint across every row in the Files panel. A user looking
        at a 2-path webhook (one Movies, one TV with different prefix
        mismatches) saw both rows reporting the Movies hint — wrong
        diagnosis on N-1 of N rows.
        """

        movies_hint = "Possible prefix mismatch: webhook sends '/mnt/movies' …"
        tv_hint = "Possible prefix mismatch: webhook sends '/mnt/tv' …"

        def fake_run_processing(config, selected_gpus, **kwargs):
            return RunResult(
                outcome={"generated": 0, "failed": 0},
                webhook_resolution={
                    "unresolved_paths": ["/mnt/movies/Foo.mkv", "/mnt/tv/Bar.mkv"],
                    "resolved_count": 0,
                    "total_paths": 2,
                    "path_hints": [movies_hint, tv_hint],
                    "path_hint_map": {
                        "/mnt/movies/Foo.mkv": movies_hint,
                        "/mnt/tv/Bar.mkv": tv_hint,
                    },
                },
            )

        with _chain_env(app, fake_run_processing, backoff=False):
            job = get_job_manager().create_job(library_name="Movies", config={})
            start_job_async(
                job.id,
                config_overrides={
                    "webhook_paths": ["/mnt/movies/Foo.mkv", "/mnt/tv/Bar.mkv"],
                    "webhook_retry_count": 0,
                },
            )

        results = get_job_manager().get_file_results(job.id)
        by_path = {r["file"]: r for r in results}
        # The outcome key is what the Files panel filters on.
        assert [r["outcome"] for r in results] == ["unresolved_vendor"] * 2, results

        assert "/mnt/movies/Foo.mkv" in by_path and "/mnt/tv/Bar.mkv" in by_path, (
            f"both unresolved paths must produce file_result rows; got {list(by_path.keys())!r}"
        )
        movies_reason = by_path["/mnt/movies/Foo.mkv"].get("reason") or ""
        tv_reason = by_path["/mnt/tv/Bar.mkv"].get("reason") or ""
        assert "/mnt/movies" in movies_reason, (
            f"Movies row must show Movies hint, not the TV one. row.reason={movies_reason!r}"
        )
        assert "/mnt/tv" in tv_reason, (
            f"TV row must show TV hint, not the Movies one. row.reason={tv_reason!r}. "
            "A row that takes "
            "path_hints[0] shows that hint whichever path it is about."
        )


class TestPathOutsideMediaRoot:
    """A webhook path outside MEDIA_ROOT can never pass, so it gets its row and no retry."""

    def test_the_file_gets_its_row_and_no_retry(self, app):
        path = "/elsewhere/Foo.mkv"
        runs: list = []

        def fake_run_processing(config, selected_gpus, **kwargs):
            runs.append(config)
            return RunResult(
                outcome={},
                webhook_resolution={
                    "unresolved_paths": [],
                    "outside_media_root": [path],
                    "path_hint_map": {path: "That path is outside the media folder."},
                    "resolved_count": 0,
                    "total_paths": 1,
                },
            )

        with _chain_env(app, fake_run_processing):
            jm = get_job_manager()
            job = jm.create_job(library_name="Movies", config={"source": "sonarr"})
            start_job_async(job.id, config_overrides={"webhook_paths": [path], "webhook_retry_count": 3})
            done = jm.get_job(job.id)
            rows = jm.get_file_results(job.id)

        assert len(runs) == 1
        assert [(row["file"], row["outcome"]) for row in rows] == [(path, "unresolved_vendor")]
        assert "outside the media folder" in rows[0]["reason"]
        assert done.error == "0/1 processed; 1 path(s) outside the media folder"


def test_chapter_progress_survives_job_runner_status_and_socket_serialization(app):
    snapshot = {"stage": "extracting", "processed": 2, "total": 5, "ready": 1, "failed": 1}
    observed = []

    def processing(_config, _selected_gpus, **kwargs):
        callback = kwargs["worker_callback"]
        callback(
            [
                {
                    "worker_id": 0,
                    "worker_type": "GPU",
                    "worker_name": "GPU Worker 1",
                    "status": "processing",
                    "ffmpeg_started": False,
                    "chapter_progress": snapshot,
                }
            ]
        )
        manager = get_job_manager()
        observed.extend(status.to_dict() for status in manager.get_worker_statuses())
        return RunResult(outcome={"skipped_bif_exists": 1})

    with app.app_context(), patch("media_preview_generator.jobs.orchestrator.run_processing", side_effect=processing):
        manager = get_job_manager()
        job = manager.create_job(library_name="Chapter progress", config={})
        with patch.object(manager, "_emit_event") as emit:
            start_job_async(job.id)

    assert len(observed) == 1
    assert observed[0]["chapter_progress"] == snapshot
    assert observed[0]["ffmpeg_started"] is False
    worker_events = [call.args[1] for call in emit.call_args_list if call.args[0] == "worker_update"]
    assert any(event["workers"] and event["workers"][0]["chapter_progress"] == snapshot for event in worker_events)


class TestJobStartedLoggedOnce:
    """Every job log had two "Job started" lines: one when the job took its slot, one when its files began."""

    def test_one_job_started_line(self, app, tmp_path):
        def fake_run_processing(config, selected_gpus, **kwargs):
            kwargs["on_dispatch_start"]()
            return RunResult(outcome={"generated": 1})

        with _chain_env(app, fake_run_processing, backoff=False):
            jm = get_job_manager()
            job = jm.create_job(library_name="Movies", config={})
            start_job_async(job.id, config_overrides=None)
            logs = jm.get_logs(job.id) or []

        assert len([line for line in logs if line.endswith("INFO - Job started")]) == 1, logs
