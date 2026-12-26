"""When a preview job queues a retry, and what it records about why."""

# ruff: noqa: F811 - imported fixtures

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.jobs.run_result import RunResult
from media_preview_generator.jobs.start import start_job_async
from media_preview_generator.web.job_models import JobStatus
from media_preview_generator.web.jobs import get_job_manager
from tests.journeys.start_job_helpers import (  # noqa: F401 - fixtures
    _all_resolved,
    _chain_ends,
    _chain_env,
    _chain_head_id,
    _instant_retry_countdown,
    _plex_row,
    _retries_of,
    _retry_children_of,
    app,
    no_retry_wait,
)

pytestmark = pytest.mark.journey


# ---------------------------------------------------------------------------
# Branch 2: skipped_file_not_found triggers a retry-job spawn (commit e31d051)
# ---------------------------------------------------------------------------


class TestStartJobAsyncRetryBranch:
    """Pin the retry-spawn contract that landed in commit e31d051.

    When ``run_processing`` returns ``outcome.skipped_file_not_found > 0``
    AND the job has webhook_paths AND retry budget remains, a CHILD job
    must be created via ``_spawn_retry_job`` with:
      - ``is_retry=True``
      - ``retry_attempt=1``
      - ``parent_job_id=<original>``
      - ``webhook_paths`` matching the parent's

    Without coverage here, a regression that drops the retry path silently
    abandons every webhook for files mid-copy by Plex (a common Sonarr +
    fast-link race). Asserts on the SHAPE of the child job + assertions
    that the retry was scheduled (not fired immediately, not lost)."""

    def test_skipped_file_not_found_spawns_child_retry_job(self, app, tmp_path):
        run_calls: list[dict] = []

        # First call: file not found on disk (Plex returned a stale path).
        # Second call (retry): treat as the second invocation — pretend
        # everything generated, so we don't recurse forever. start_job_async
        # spawns a *new* run_job thread for the retry; the synchronous
        # threading shim runs it inline, so both invocations happen during
        # this test.
        def fake_run_processing(config, selected_gpus, **kwargs):
            run_calls.append({"webhook_paths": list(getattr(config, "webhook_paths", []) or [])})
            if len(run_calls) == 1:
                # Parent job: Plex returned a stale path for the file.
                # Trigger the not-found-on-disk branch.
                jm = get_job_manager()
                job_id = kwargs.get("job_id")
                # Simulate the worker's record_file_result for the missing file.
                jm.record_file_result(
                    job_id,
                    "/data/tv/Show/S01E01.mkv",
                    "skipped_file_not_found",
                    "file gone",
                    "[GPU 0]",
                )
                return RunResult(
                    outcome={"skipped_file_not_found": 1, "generated": 0, "failed": 0},
                    webhook_resolution=_all_resolved(1),
                )
            # Retry path: write a fresh "resolved" row on the parent's
            # JSONL so the retry-decision scan in job_runner doesn't see
            # the stale skipped_file_not_found row and re-spawn forever.
            # Real workers write a fresh row on each dispatch; this fake
            # has to do the same. Retry children write to the parent's
            # JSONL via the _file_result_cb redirect.
            jm = get_job_manager()
            parent_id = (jm.get_job(kwargs.get("job_id")).config or {}).get("parent_job_id") or kwargs.get("job_id")
            jm.record_file_result(
                parent_id,
                "/data/tv/Show/S01E01.mkv",
                "generated",
                "",
                "[GPU 0]",
            )
            return RunResult(outcome={"generated": 1}, webhook_resolution=_all_resolved(1))

        # _chain_env shrinks BACKOFF_SCHEDULE, which sets the actual wait; webhook_retry_delay only scales it.
        with _chain_env(app, fake_run_processing):
            job = get_job_manager().create_job(
                library_name="The Show",
                config={"source": "sonarr"},
                server_id="emby-1",
                server_name="Living Room Emby",
                server_type="emby",
            )
            start_job_async(
                job.id,
                config_overrides={
                    "webhook_paths": ["/data/tv/Show/S01E01.mkv"],
                    "webhook_retry_count": 3,
                    "webhook_retry_delay": 30,
                },
            )

        # Both runs happened (parent + retry).
        assert len(run_calls) == 2, (
            f"Expected the parent run plus exactly 1 retry-spawn run; got {len(run_calls)} runs. runs={run_calls!r}"
        )

        # Find the spawned retry job in the JobManager. There must be exactly
        # one with is_retry=True + parent_job_id pointing at the original.
        all_jobs = get_job_manager().get_all_jobs()
        retry_jobs = _retry_children_of(all_jobs, job.id)
        assert len(retry_jobs) == 1, (
            f"Exactly 1 retry job must be spawned with parent_job_id={job.id!r} and is_retry=True; "
            f"found {len(retry_jobs)}. All jobs: "
            f"{[(j.id, j.library_name, (j.config or {}).get('is_retry')) for j in all_jobs]}"
        )
        retry = retry_jobs[0]
        assert (retry.server_id, retry.server_name, retry.server_type) == ("emby-1", "Living Room Emby", "emby"), (
            "the retry must stay scoped to the server that fired the webhook"
        )
        assert retry.config.get("retry_attempt") == 1, (
            f"First retry must carry retry_attempt=1; got {retry.config.get('retry_attempt')!r}"
        )
        # The retry must inherit the PARENT's library_name (so the row in
        # the Jobs UI reads identically — "The Show" → "Retry: The Show",
        # NOT "Retry: S01E01.mkv"). Original behaviour used the raw
        # filename which produced ugly mismatched rows like:
        #   parent: Chelsea vs Nottingham Forest    [Sportarr]
        #   retry:  Retry: English Premier League - S2025E348 - Chelsea vs Nottingham Forest - HDTV-2160p.mkv
        # Inheriting the parent's library_name keeps the two visually
        # aligned and lets the user trace the retry back to its parent
        # at a glance.
        assert retry.library_name == "Retry: The Show", (
            f"Retry library_name must be 'Retry: <parent.library_name>' — got {retry.library_name!r}. "
            f"A regression that falls back to the raw filename produces ugly "
            f"'Retry: episode-file-with-codec-tags.mkv' rows that don't match "
            f"the parent's clean Sonarr-derived title."
        )

        # The retry's run_processing call carried the ORIGINAL webhook path
        # — pinned forward through _spawn_retry_job's retry_paths build.
        retry_run = run_calls[1]
        assert retry_run["webhook_paths"] == ["/data/tv/Show/S01E01.mkv"], (
            f"Retry's run_processing must receive the original webhook_paths verbatim "
            f"(retry_paths logic must not drop them); got {retry_run['webhook_paths']!r}"
        )

    def test_a_retry_already_queued_for_the_attempt_is_not_queued_again(self, app, tmp_path):
        run_calls: list[str] = []

        def fake_run_processing(config, selected_gpus, **kwargs):
            run_calls.append(kwargs.get("job_id"))
            get_job_manager().record_file_result(
                kwargs.get("job_id"), "/data/tv/Show/S01E01.mkv", "skipped_file_not_found", "file gone", "[GPU 0]"
            )
            return RunResult(
                outcome={"skipped_file_not_found": 1, "generated": 0, "failed": 0}, webhook_resolution=_all_resolved(1)
            )

        with _chain_env(app, fake_run_processing, backoff=False):
            jm = get_job_manager()
            job = jm.create_job(library_name="The Show", config={"source": "sonarr"})
            twin = jm.create_job(
                library_name="Retry: The Show",
                config={"is_retry": True, "parent_job_id": job.id, "retry_attempt": 1},
            )
            start_job_async(
                job.id,
                config_overrides={
                    "webhook_paths": ["/data/tv/Show/S01E01.mkv"],
                    "webhook_retry_count": 3,
                    "webhook_retry_delay": 30,
                },
            )

        retries = _retry_children_of(jm.get_all_jobs(), job.id)
        assert [j.id for j in retries] == [twin.id]
        assert run_calls == [job.id]

    def test_file_missing_when_the_worker_reaches_it_spawns_a_retry(self, app, tmp_path):
        """The file was there for the checking stage and gone when a processing worker ran it. The worker must record
        ``skipped_file_not_found`` (not ``failed``) so job_runner retries it like any other not-found file.
        """
        from media_preview_generator.jobs.worker import Worker
        from media_preview_generator.processing.publish_results import MultiServerResult, MultiServerStatus
        from media_preview_generator.processing.types import ProcessableItem

        path = "/data/tv/Show/Season 01/Show - S01E01.mkv"
        not_found = MultiServerResult(
            canonical_path=path,
            status=MultiServerStatus.SKIPPED_FILE_NOT_FOUND,
            message=f"Source file not found: {path}",
        )
        published = MultiServerResult(canonical_path=path, status=MultiServerStatus.PUBLISHED)
        run_calls: list[dict] = []

        def fake_run_processing(config, selected_gpus, **kwargs):
            job_id = kwargs.get("job_id")
            run_calls.append({"job_id": job_id, "webhook_paths": list(getattr(config, "webhook_paths", []) or [])})
            worker = Worker(0, "CPU")
            worker.assign_task(
                ProcessableItem(canonical_path=path, server_id="plex-1"), MagicMock(), MagicMock(), job_id=job_id
            )
            worker.current_thread.join(timeout=5)
            return RunResult(
                outcome={key: count for key, count in worker.outcome_counts.items() if count},
                webhook_resolution=_all_resolved(1),
            )

        with (
            _chain_env(app, fake_run_processing),
            patch(
                "media_preview_generator.processing.multi_server.process_canonical_path",
                side_effect=[not_found, published],
            ),
        ):
            job = get_job_manager().create_job(library_name="The Show", config={"source": "sonarr"})
            start_job_async(
                job.id,
                config_overrides={"webhook_paths": [path], "webhook_retry_count": 3, "webhook_retry_delay": 30},
            )

        retry_jobs = _retry_children_of(get_job_manager().get_all_jobs(), job.id)
        assert len(retry_jobs) == 1
        assert retry_jobs[0].config.get("retry_attempt") == 1
        assert run_calls == [
            {"job_id": job.id, "webhook_paths": [path]},
            {"job_id": retry_jobs[0].id, "webhook_paths": [path]},
        ]
        rows = list(get_job_manager().get_file_results(job.id, dedup_by_path=False))
        assert [(r["file"], r["outcome"]) for r in rows] == [(path, "skipped_file_not_found"), (path, "generated")]


class TestRetryReasonPersistedOnSpawn:
    """When a retry is spawned, the structured reason that triggered it
    MUST land on the spawned child's ``config["retry_reason"]``. The
    modal's "Retried N× because…" banner reads this field instead of
    re-deriving from the live ``publishers`` snapshot — so a chain that
    SUCCEEDS still shows why it ever needed to retry (once, the
    chain completed but the modal banner was blank because
    ``merge_chain_publishers_best_per_path`` had refreshed every snapshot
    to ``published`` / ``skipped_output_exists`` and ``_pending_servers()``
    correctly returned ``[]``).

    Three categories the spawner must capture, mirroring the WARNING log
    line built immediately above the ``_spawn_retry_job`` call:
        * ``pending_by_server`` — per-server ``{name: count}`` for files
          stuck in publisher-pending status (the publisher case).
        * ``stale_paths`` — count of paths Plex returned but that don't
          exist on disk (skipped_file_not_found).
        * ``unresolved`` — count of paths Plex couldn't resolve at all.

    Covered here: each publisher status alone, and a mix of a pending server and a stale path. A stale path alone
    is in TestRetryRunsOnlyTheUnresolvedFiles; unresolved alone is in
    TestAFileThatFailedIsAFailureNotAFileNoServerFound.
    """

    @pytest.mark.parametrize(
        "publisher_status",
        [
            "published_pending_registration",
            "skipped_not_indexed",
            "skipped_not_in_library",
            "published_pending_chapters",
        ],
    )
    def test_publisher_pending_persists_pending_by_server(self, app, tmp_path, publisher_status):
        """Each retry-eligible publisher status must persist a
        ``pending_by_server`` entry naming the actual blocker server.
        The modal's chain-summary subtitle aggregates these across
        attempts to render "Retried Nx because <server> was still indexing".
        """

        run_calls: list[dict] = []

        def fake_run_processing(config, selected_gpus, **kwargs):
            run_calls.append({"webhook_paths": list(config.webhook_paths or [])})
            jm = get_job_manager()
            target = (jm.get_job(kwargs.get("job_id")).config or {}).get("parent_job_id") or kwargs.get("job_id")
            if len(run_calls) == 1:
                # Initial dispatch: file's publisher returned the
                # retry-eligible status. Use FULL publisher keys
                # (``server_id``/``server_name``/``server_type``) — that's
                # the contract ``record_file_result`` translates from.
                jm.record_file_result(
                    target,
                    "/data/tv/Show/S01E01.mkv",
                    "generated",
                    "",
                    "[GPU 0]",
                    servers=[
                        {
                            "server_id": "jelly-1",
                            "server_name": "JellyTest",
                            "server_type": "jellyfin",
                            "status": publisher_status,
                            "message": f"server returned {publisher_status}",
                        }
                    ],
                )
            else:
                # Retry: registration succeeds — fresh row so the
                # retry-decision scan doesn't loop forever.
                jm.record_file_result(
                    target,
                    "/data/tv/Show/S01E01.mkv",
                    "generated",
                    "",
                    "[GPU 0]",
                    servers=[
                        {
                            "server_id": "jelly-1",
                            "server_name": "JellyTest",
                            "server_type": "jellyfin",
                            "status": "published",
                            "message": "registered after retry",
                        }
                    ],
                )
            return RunResult(outcome={"generated": 1}, webhook_resolution=_all_resolved(1))

        with _chain_env(app, fake_run_processing):
            jm = get_job_manager()
            job = jm.create_job(library_name="The Show", config={"source": "sonarr"})
            start_job_async(
                job.id,
                config_overrides={
                    "webhook_paths": ["/data/tv/Show/S01E01.mkv"],
                    "webhook_retry_count": 3,
                    "webhook_retry_delay": 30,
                },
            )

        assert [c["webhook_paths"] for c in run_calls] == [["/data/tv/Show/S01E01.mkv"]] * 2, run_calls
        all_jobs = get_job_manager().get_all_jobs()
        retry_children = _retry_children_of(all_jobs, job.id)
        assert len(retry_children) == 1, (
            f"{publisher_status} must spawn exactly 1 retry; got {len(retry_children)}: "
            f"{[(j.id, j.library_name) for j in retry_children]}"
        )
        reason = (retry_children[0].config or {}).get("retry_reason")
        assert reason is not None, (
            f"{publisher_status}: child must carry retry_reason in config so the modal "
            f"banner can render after chain success; got config={retry_children[0].config!r}"
        )
        # Publisher-pending case: pending_by_server populated, the
        # other two categories zero. Asserting on every field — not just
        # pending_by_server — so a regression that fills this dict but
        # also accidentally double-counts paths into stale_paths fails
        # here instead of producing a confusing UI line.
        assert reason["pending_by_server"] == {"JellyTest": 1}, (
            f"pending_by_server must name the actual blocker; got {reason['pending_by_server']!r}"
        )
        # Only the chapter status is a chapter wait; the rest are "server hasn't indexed the file yet".
        expected_chapter_waits = {"JellyTest": 1} if publisher_status == "published_pending_chapters" else {}
        assert reason["chapter_waits_by_server"] == expected_chapter_waits
        assert reason["unresolved"] == 0, (
            f"Publisher-pending case must report 0 unresolved; got {reason['unresolved']!r}"
        )
        assert reason["stale_paths"] == 0, (
            f"Publisher-pending case must report 0 stale_paths; got {reason['stale_paths']!r}"
        )

    def test_a_pending_server_and_a_stale_path_are_both_persisted(self, app, no_retry_wait):
        waiting, gone = "/data/tv/Show/S01E01.mkv", "/data/tv/Show/S01E02.mkv"
        run_calls: list[list[str]] = []

        def fake_run_processing(config, selected_gpus, **kwargs):
            run_calls.append(sorted(config.webhook_paths))
            jm = get_job_manager()
            head_id = _chain_head_id(jm, kwargs["job_id"])
            if len(run_calls) == 1:
                jm.record_file_result(
                    head_id, waiting, "generated", "", "[GPU 0]", servers=_plex_row("skipped_not_indexed")
                )
                jm.record_file_result(head_id, gone, "skipped_file_not_found", "file gone", "Checking")
                return RunResult(
                    outcome={"generated": 1, "skipped_file_not_found": 1}, webhook_resolution=_all_resolved(2)
                )
            for path in (waiting, gone):
                jm.record_file_result(head_id, path, "generated", "", "[GPU 0]")
            return RunResult(outcome={"generated": 2}, webhook_resolution=_all_resolved(2))

        with _chain_env(app, fake_run_processing, backoff=False):
            jm = get_job_manager()
            job = jm.create_job(library_name="2 files", config={"source": "sonarr"})
            start_job_async(job.id, config_overrides={"webhook_paths": [waiting, gone], "webhook_retry_count": 1})
            (retry,) = _retries_of(jm, job.id)

        assert run_calls == [[waiting, gone], [waiting, gone]]
        assert retry.config["retry_reason"]["pending_by_server"] == {"Plex Main": 1}
        assert retry.config["retry_reason"]["stale_paths"] == 1
        assert retry.config["retry_reason"]["unresolved"] == 0


@pytest.mark.parametrize(
    "status,retryable,expect_retry",
    [
        ("published_chapters_failed", True, True),
        ("published_chapters_failed", False, False),
        ("published_pending_chapters", True, True),
        ("published_pending_chapters", False, False),
        ("published_pending_chapters", None, True),
        ("published_chapters_failed", None, False),
    ],
)
def test_chapter_retry_scan_uses_eligibility_and_dispatches_only_the_affected_path(
    app, no_retry_wait, status, retryable, expect_retry
):
    from media_preview_generator.jobs.file_results import notify_file_result
    from media_preview_generator.jobs.orchestrator import fold_publisher_rows_into_aggregate
    from media_preview_generator.processing.failures import ProcessingResult

    path = "/data/movies/Chapter movie.mkv"
    calls = []

    def processing(config, selected_gpus, **kwargs):
        calls.append((list(config.webhook_paths), config.server_id_filter, kwargs["job_id"]))
        chapter = {
            "status": "failed" if status.endswith("failed") else "waiting",
            "message": "Plex has not indexed this source yet",
        }
        if retryable is not None:
            chapter["retryable"] = retryable
        done = len(calls) > 1
        row = {
            "server_id": "plex-1",
            "server_name": "Plex Main",
            "server_type": "plex",
            "status": "skipped_output_exists" if done else status,
            "artifacts": {"chapters": {"status": "ready", "retryable": False} if done else chapter},
        }
        notify_file_result(path, ProcessingResult.SKIPPED_BIF_EXISTS, "", "Checking", servers=[row])
        aggregate = {}
        fold_publisher_rows_into_aggregate(aggregate, [row])
        get_job_manager().set_publishers(kwargs["job_id"], list(aggregate.values()))
        return RunResult(outcome={"skipped_bif_exists": 1}, webhook_resolution=_all_resolved(1, {path: path}))

    with app.app_context(), patch("media_preview_generator.jobs.orchestrator.run_processing", side_effect=processing):
        manager = get_job_manager()
        job = manager.create_job(library_name="Chapter movie", config={"source": "manual"})
        start_job_async(
            job.id,
            config_overrides={"webhook_paths": [path], "server_id": "plex-1", "webhook_retry_count": 1},
        )
        retries = _retries_of(manager, job.id)

    assert calls[0] == ([path], "plex-1", job.id)
    assert len(retries) == int(expect_retry)
    if expect_retry:
        assert calls[1:] == [([path], "plex-1", retries[0].id)]
        assert retries[0].config["webhook_paths"] == [path]
        assert retries[0].config["retry_reason"] == {
            "unresolved": 0,
            "stale_paths": 0,
            "pending_by_server": {"Plex Main": 1},
            "chapter_waits_by_server": {"Plex Main": 1},
            "wait_reasons_by_server": {"Plex Main": {"chapter thumbnails: Plex has not indexed this source yet": 1}},
        }
        # The retry's own log says why it waits (#451), not only which server.
        assert any(
            line.endswith(
                "before retry (Plex Main needs another attempt; chapter thumbnails: Plex has not indexed this source yet)"
            )
            for line in manager.get_logs(retries[0].id) or []
        )
    else:
        assert len(calls) == 1


def _pending_registration_processing(path):
    from media_preview_generator.jobs.file_results import notify_file_result
    from media_preview_generator.jobs.orchestrator import fold_publisher_rows_into_aggregate
    from media_preview_generator.processing.failures import ProcessingResult

    def processing(config, selected_gpus, **kwargs):
        row = {
            "server_id": "plex-1",
            "server_name": "Plex Main",
            "server_type": "plex",
            "status": "published_pending_registration",
        }
        notify_file_result(path, ProcessingResult.GENERATED, "", "Checking", servers=[row])
        aggregate = {}
        fold_publisher_rows_into_aggregate(aggregate, [row])
        get_job_manager().set_publishers(kwargs["job_id"], list(aggregate.values()))
        return RunResult(outcome={"generated": 1}, webhook_resolution=_all_resolved(1, {path: path}))

    return processing


@pytest.mark.parametrize("stopping", [False, True], ids=["running", "stopping"])
def test_a_job_waiting_only_on_registration_stays_revivable_while_the_app_stops(app, no_retry_wait, stopping):
    path = "/data/movies/Waiting movie.mkv"
    with (
        app.app_context(),
        patch(
            "media_preview_generator.jobs.orchestrator.run_processing",
            side_effect=_pending_registration_processing(path),
        ),
        patch("media_preview_generator.jobs.preview_outcome.is_shutting_down", return_value=stopping),
    ):
        manager = get_job_manager()
        job = manager.create_job(library_name="Waiting movie", config={"source": "manual"})
        start_job_async(
            job.id,
            config_overrides={"webhook_paths": [path], "server_id": "plex-1", "webhook_retry_count": 1},
        )
        retries = _retries_of(manager, job.id)
        status = manager.get_job(job.id).status

    if stopping:
        assert (status, retries) == (JobStatus.RUNNING, [])
        assert any("app is stopping" in line for line in manager.get_logs(job.id))
    else:
        assert len(retries) == 1


class TestJobCreationIsLoggedForTheAppNotTheJob:
    """A job that queues a retry creates it on its own thread. That belongs in app.log (a job that never starts leaves
    no other trace there), not in the Logs panel of the job that queued it."""

    def test_a_retry_queued_by_a_job_is_in_the_app_log_and_in_no_jobs_own_log(self, app, tmp_path, no_retry_wait):
        from loguru import logger

        late = "/data/tv/Dateline/S34E01.mkv"
        run_calls: list[str] = []

        def fake_run_processing(config, selected_gpus, **kwargs):
            run_calls.append(kwargs["job_id"])
            jm = get_job_manager()
            done = len(run_calls) > 1
            outcome = "skipped_bif_exists" if done else "skipped_not_indexed"
            row = _plex_row("skipped_output_exists" if done else "skipped_not_indexed")
            jm.record_file_result(_chain_head_id(jm, kwargs["job_id"]), late, outcome, "", "[GPU 0]", servers=row)
            return RunResult(outcome={outcome: 1}, webhook_resolution=_all_resolved(1, {late: late}))

        app_log: list[tuple[str, str]] = []
        sink = logger.add(lambda m: app_log.append((m.record["level"].name, m.record["message"])), level="INFO")
        try:
            with _chain_env(app, fake_run_processing, backoff=False):
                jm = get_job_manager()
                job = jm.create_job(library_name="TV Shows", server_name="Plex", config={})
                start_job_async(job.id, config_overrides=None)
                (retry,) = _retries_of(jm, job.id)
                job_logs = (jm.get_logs(job.id) or []) + (jm.get_logs(retry.id) or [])
        finally:
            logger.remove(sink)

        assert len(run_calls) == 2, f"the scan plus one retry expected; got {len(run_calls)} runs"
        assert [message for level, message in app_log if level == "INFO" and message.startswith("Created ")] == [
            f"Created previews job {job.id} for library TV Shows (server=Plex)",
            f"Created previews job {retry.id} for library Retry: TV Shows (server=Plex)",
        ]
        assert job_logs, "the jobs' own logs were captured"
        assert not [line for line in job_logs if "Created " in line], job_logs


class TestDefaultRetryCount:
    """An install that never stored a retry count gets 5 retries: the whole backoff schedule (about 83 minutes)."""

    def test_a_job_with_no_stored_retry_count_retries_five_times(self, app, tmp_path, no_retry_wait):
        from media_preview_generator.web.settings_manager import get_settings_manager

        late = "/data/tv/Dateline/S34E01.mkv"
        run_calls: list[str] = []

        def fake_run_processing(config, selected_gpus, **kwargs):
            run_calls.append(kwargs["job_id"])
            jm = get_job_manager()
            jm.record_file_result(
                _chain_head_id(jm, kwargs["job_id"]),
                late,
                "skipped_not_indexed",
                "",
                "[GPU 0]",
                servers=_plex_row("skipped_not_indexed"),
            )
            return RunResult(outcome={"skipped_not_indexed": 1}, webhook_resolution=_all_resolved(1, {late: late}))

        with _chain_env(app, fake_run_processing, backoff=False):
            get_settings_manager().apply_changes(deletes=["webhook_retry_count"])
            jm = get_job_manager()
            job = jm.create_job(library_name="TV Shows", config={})
            with _chain_ends(jm) as ends:
                start_job_async(job.id, config_overrides=None)
            retries = _retries_of(jm, job.id)

        assert len(run_calls) == 6, f"the scan plus 5 retries expected; got {len(run_calls)} runs"
        assert [(r.config["retry_attempt"], r.config["max_retries"]) for r in retries] == [(n, 5) for n in range(1, 6)]
        assert ends == [
            (
                "exhausted",
                "failed",
                "1 file(s) still need attention after 5 retries, so no more retries are queued. "
                "The next scheduled scan will pick them up. Check the Files panel for the affected paths.",
                0,
            )
        ]


def test_proven_chapter_corruption_settles_with_warning_without_spawning_retry(app, no_retry_wait):
    from media_preview_generator.jobs.file_results import notify_file_result
    from media_preview_generator.jobs.orchestrator import fold_publisher_rows_into_aggregate
    from media_preview_generator.processing.chapters import ChapterSourceCorruptionError, chapter_failure
    from media_preview_generator.processing.failures import ProcessingResult

    path = "/data/movies/Invalid seek index.mkv"
    chapter = chapter_failure(ChapterSourceCorruptionError("Matroska seek index points to invalid Cues data"), 8, 36)
    row = {
        "server_id": "plex-1",
        "server_name": "Plex Main",
        "server_type": "plex",
        "status": "published_chapters_failed",
        "artifacts": {"bif": {"status": "skipped_output_exists"}, "chapters": chapter.to_dict()},
    }

    def processing(config, selected_gpus, **kwargs):
        notify_file_result(path, ProcessingResult.SKIPPED_BIF_EXISTS, chapter.message, "Checking", servers=[row])
        aggregate = {}
        fold_publisher_rows_into_aggregate(aggregate, [row])
        get_job_manager().set_publishers(kwargs["job_id"], list(aggregate.values()))
        return RunResult(outcome={"skipped_bif_exists": 1}, webhook_resolution=_all_resolved(1, {path: path}))

    with (
        app.app_context(),
        patch("media_preview_generator.jobs.orchestrator.run_processing", side_effect=processing) as run,
    ):
        manager = get_job_manager()
        job = manager.create_job(library_name="Chapter corruption", config={"source": "manual"})
        start_job_async(
            job.id, config_overrides={"webhook_paths": [path], "server_id": "plex-1", "webhook_retry_count": 5}
        )
        assert _retries_of(manager, job.id) == []
        assert job.status is JobStatus.COMPLETED
        assert "chapter thumbnails failed for 1" in job.error
        assert job.progress.outcome == {"skipped_bif_exists": 1}
        assert manager.get_file_results(job.id)[0]["servers"][0]["artifacts"]["chapters"] == chapter.to_dict()
    run.assert_called_once()
    assert run.call_args.args[0].webhook_paths == [path]
    assert run.call_args.kwargs["job_id"] == job.id
