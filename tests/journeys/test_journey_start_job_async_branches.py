""":func:`start_job_async` from a real Job to the orchestrator and back.

Each test drives a real Job through ``start_job_async`` with the real Flask app and JobManager, stubs
``run_processing`` (or, further down, the dispatcher or ``process_canonical_path``) and asserts what was forwarded
to it and how the job and its retry chain ended. Covers: the Config built for a run, overrides and server pins,
retry spawning and its reasons, how a retry chain ends, and regenerate on retry.
"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.jobs.worker import resolve_per_item_regenerate
from media_preview_generator.web.jobs import JobManager, JobStatus, get_job_manager
from media_preview_generator.web.routes.job_runner import start_job_async

from .waiting import patch_job_runner_sleep

pytestmark = pytest.mark.journey


def _retry_children_of(all_jobs, parent_id: str) -> list:
    """The retry jobs the job ``parent_id`` queued, among ``all_jobs``."""
    return [
        j
        for j in all_jobs
        if (j.config or {}).get("is_retry") is True and (j.config or {}).get("parent_job_id") == parent_id
    ]


@contextmanager
def _chain_env(app, fake_run_processing, *, backoff=True):
    """App context with ``run_processing`` replaced by ``fake_run_processing``.

    ``backoff`` shrinks the retry backoff to 1 s entries so a retry's countdown ends at once.
    """
    with ExitStack() as stack:
        stack.enter_context(app.app_context())
        stack.enter_context(
            patch("media_preview_generator.jobs.orchestrator.run_processing", side_effect=fake_run_processing)
        )
        if backoff:
            stack.enter_context(
                patch("media_preview_generator.processing.retry_queue.BACKOFF_SCHEDULE", [1, 1, 1, 1, 1])
            )
        yield


@pytest.fixture(autouse=True)
def _instant_retry_countdown(monkeypatch):
    """Skip the real sleeps in the job runner's retry countdown; the loop still counts down every step."""
    patch_job_runner_sleep(monkeypatch, lambda seconds, real_sleep: real_sleep(min(seconds, 0.001)))


@pytest.fixture(autouse=True)
def _reset_job_gate():
    from media_preview_generator.web import job_gate

    job_gate.reset_job_gate()
    yield
    job_gate.reset_job_gate()


@pytest.fixture()
def app(plex_emby_app):
    return plex_emby_app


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
            return {"outcome": {"generated": 0}}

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
            return {"outcome": {"generated": 0}}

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
                return {
                    "outcome": {"skipped_file_not_found": 1, "generated": 0, "failed": 0},
                    "webhook_resolution": _all_resolved(1),
                }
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
            return {
                "outcome": {"generated": 1},
                "webhook_resolution": _all_resolved(1),
            }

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
            return {
                "outcome": {"skipped_file_not_found": 1, "generated": 0, "failed": 0},
                "webhook_resolution": _all_resolved(1),
            }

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
        from media_preview_generator.processing.multi_server import MultiServerResult, MultiServerStatus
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
            return {
                "outcome": {key: count for key, count in worker.outcome_counts.items() if count},
                "webhook_resolution": _all_resolved(1),
            }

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


class TestStartJobAsyncRetryBranchPublisherStatuses:
    """A retry is queued when any server's row for a file is waiting on that server, and keeps the parent's pin.

    Each waiting status is a case of TestRetryReasonPersistedOnSpawn; success alone queues nothing.
    """

    def test_retry_spawn_log_is_warning_with_server_attribution(self, app, tmp_path):
        """Retry-spawn log lines must:
          1. Carry the ``WARNING - `` level prefix (not ``INFO - ``).
          2. Name the actual blocker server in the reason text, e.g.
             ``WARNING - JellyTest needs another attempt × 1, retry scheduled in 30s``.

        Pre-2026-05-13 this line was INFO and named only generic counts
        — operators couldn't grep their Job log for "what's slow" and
        the warn-color treatment was reserved for actual failures.
        With the per-publisher pending data now flowing through the
        retry-decision scan, the log line carries both the level
        bump AND the server-name attribution.
        """

        run_calls: list[dict] = []

        def fake_run_processing(config, selected_gpus, **kwargs):
            run_calls.append({"job_id": kwargs.get("job_id")})
            jm = get_job_manager()
            target = (jm.get_job(kwargs.get("job_id")).config or {}).get("parent_job_id") or kwargs.get("job_id")
            # Real workers feed ``record_file_result`` the FULL publisher
            # shape (``server_id`` / ``server_name`` / ``server_type``);
            # ``record_file_result`` then re-maps that to the SLIM
            # ``{id, name, type, status}`` shape it persists in the JSONL.
            # Using FULL keys here is the contract the retry-decision
            # scan and the reason-text aggregation rely on.
            #
            # First TWO calls write Jellyfin-pending so the chain runs
            # across BOTH retry-spawn branches:
            #   - Run 1 (initial)   → first-retry-spawn branch fires
            #     (job_runner.py: "WARNING - …, retry scheduled in Xs")
            #   - Run 2 (retry 1)   → is_retry continuation branch fires
            #     (job_runner.py: "WARNING - Retry N/M: …, next retry in Xs")
            #   - Run 3 (retry 2)   → publisher resolved, chain succeeds
            if len(run_calls) <= 2:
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
                            "status": "published_pending_registration",
                            "message": "not indexed yet",
                        }
                    ],
                )
            else:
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
                            "message": "registered after 2 retries",
                        }
                    ],
                )
            return {
                "outcome": {"generated": 1},
                "webhook_resolution": _all_resolved(1),
            }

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

            parent_logs = jm.get_logs(job.id) or []
            # The is_retry continuation log line lives on the RETRY
            # CHILD's log file — each retry Job has its own log, and
            # ``add_log(job_id, ...)`` is keyed on the LOCAL job_id
            # (the child's UUID when running inside a retry child's
            # run_job thread). Aggregate logs across all retry
            # children of this chain so the assertion can target the
            # continuation branch.
            retry_children = _retry_children_of(jm.get_all_jobs(), job.id)
            child_logs: list[str] = []
            for child in retry_children:
                child_logs.extend(jm.get_logs(child.id) or [])

        # Three run_processing calls expected: initial + 2 retries.
        # Drives both the ``not is_retry`` and the
        # ``is_retry and retry_attempt < effective_max`` log-emission
        # branches.
        assert len(run_calls) == 3, f"Expected 3 runs (initial + 2 retries); got {len(run_calls)}: {run_calls!r}"

        # First-retry-spawn branch (``not is_retry`` block in
        # job_runner.py). Lands on the PARENT's log because the parent
        # is the job whose initial dispatch fired the first retry.
        # Format: "WARNING - {reason}, retry scheduled in Xs".
        first_spawn = [line for line in parent_logs if "WARNING - " in line and "retry scheduled" in line]
        assert first_spawn, (
            f"Expected at least one 'WARNING - … retry scheduled' line on the PARENT job's log "
            f"from the FIRST retry spawn; got parent_logs={parent_logs!r}"
        )
        assert any("JellyTest needs another attempt" in line for line in first_spawn), (
            f"First-retry-spawn log must name the blocker server; matching warn lines: {first_spawn!r}"
        )
        # The real first wait (the patched 1 s schedule step scaled by the 30 s setting), not the setting itself.
        assert any(line.endswith("retry scheduled in 1s (retry 1 of 3)") for line in first_spawn), (
            f"First-retry-spawn log must state the real wait and the retry count; got {first_spawn!r}"
        )

        # is_retry continuation branch (in-chain spawn). Lands on the
        # RETRY CHILD's log because the spawning thread is the child's
        # run_job. Format: "WARNING - Retry N/M: {reason}, next retry
        # in Xs". A regression that bumps only the FIRST spawn site and
        # leaves the continuation site at INFO passes the assertions
        # above but fails here.
        continuation = [line for line in child_logs if "WARNING - Retry " in line and "next retry in" in line]
        assert continuation, (
            f"Expected at least one 'WARNING - Retry N/M: …, next retry in …' line on a retry-child "
            f"log from the continuation branch; got child_logs={child_logs!r}"
        )
        assert any("JellyTest needs another attempt" in line for line in continuation), (
            f"Continuation-retry log must name the blocker server; matching warn lines: {continuation!r}"
        )

        # Defensive: no surviving INFO-level retry log lines from
        # either spawn site (parent OR child logs). Catches partial
        # regressions where only one of the two literal
        # "INFO - " → "WARNING - " bumps gets reverted.
        all_logs = parent_logs + child_logs
        info_retry_lines = [
            line for line in all_logs if "INFO - " in line and ("retry scheduled" in line or "next retry in" in line)
        ]
        assert not info_retry_lines, (
            f"No INFO-level retry log lines should remain from either spawn site; found: {info_retry_lines!r}"
        )

    def test_plex_source_retry_does_not_inherit_publish_pin(self, app, tmp_path):
        """Plex-source webhooks set the top-level ``server_id`` on the
        parent Job for display attribution ("which server fired the
        webhook"), but the parent's CONFIG.server_id stays unset so the
        worker fans out to all owning servers (Plex+Emby+Jellyfin).
        When the retry chain spawned a child Job for the publish-
        pending case, ``_spawn_retry_job`` was inheriting the parent's
        top-level ``server_id`` straight into ``retry_async_config``,
        which the worker then read as an explicit publish pin —
        re-running ONLY against Plex and leaving Jellyfin's pending
        registration un-retried.

        Live evidence: one chain (Plex
        media.added source). Initial dispatch hit all 3 servers;
        Jellyfin returned ``published_pending_registration``. The
        retry inherited ``config.server_id=plex-default`` and only
        re-published to Plex (which was already done). Jellyfin's
        pending state was never re-attempted.

        Contract: when the parent has no EXPLICIT ``config.server_id``,
        the retry must also have no ``config.server_id`` regardless
        of the parent's top-level (source-attribution) server_id.
        """

        run_calls: list[dict] = []

        def fake_run_processing(config, selected_gpus, **kwargs):
            run_calls.append(
                {
                    "job_id": kwargs.get("job_id"),
                    "server_id_filter": getattr(config, "server_id_filter", None),
                }
            )
            jm = get_job_manager()
            target = (jm.get_job(kwargs.get("job_id")).config or {}).get("parent_job_id") or kwargs.get("job_id")
            if len(run_calls) == 1:
                # Initial dispatch — Jellyfin pending; triggers a retry.
                jm.record_file_result(
                    target,
                    "/data/tv/Law & Order S04E12.mkv",
                    "generated",
                    "",
                    "[GPU 0]",
                    servers=[
                        {
                            "server_id": "jelly-1",
                            "server_name": "JellyTest",
                            "server_type": "jellyfin",
                            "status": "published_pending_registration",
                            "message": "not indexed yet",
                        }
                    ],
                )
            else:
                # Retry — succeeds.
                jm.record_file_result(
                    target,
                    "/data/tv/Law & Order S04E12.mkv",
                    "generated",
                    "",
                    "[GPU 0]",
                    servers=[
                        {
                            "server_id": "jelly-1",
                            "server_name": "JellyTest",
                            "server_type": "jellyfin",
                            "status": "published",
                            "message": "registered",
                        }
                    ],
                )
            return {
                "outcome": {"generated": 1},
                "webhook_resolution": _all_resolved(1),
            }

        with _chain_env(app, fake_run_processing):
            jm = get_job_manager()
            # Simulate the shape of a Plex media.added webhook: the
            # webhook-creation path sets the TOP-LEVEL server_id to
            # "plex-1" (source attribution for the row in the panel)
            # but the parent's CONFIG.server_id stays unset so the
            # initial dispatch fans out to all owning servers.
            job = jm.create_job(
                library_name="Law & Order S04E12",
                config={"source": "plex"},  # no config.server_id — Plex source fans out
                server_id="plex-1",
                server_name="Plex",
                server_type="plex",
            )
            start_job_async(
                job.id,
                config_overrides={
                    "webhook_paths": ["/data/tv/Law & Order S04E12.mkv"],
                    "webhook_retry_count": 3,
                    "webhook_retry_delay": 30,
                },
            )

        # A retry was spawned.
        retry_children = _retry_children_of(jm.get_all_jobs(), job.id)
        assert len(retry_children) == 1, (
            f"Plex-source pending_registration must still trigger a retry; got {len(retry_children)} children"
        )

        retry_child = retry_children[0]
        # Top-level server_id is preserved for display — the retry row
        # still attributes to "Plex" in the Jobs panel.
        assert retry_child.server_id == "plex-1", (
            f"Retry must preserve top-level server_id for display attribution; got {retry_child.server_id!r}"
        )
        # CRITICAL: retry's CONFIG.server_id must be absent / None.
        # Setting it pins the worker's publish path to Plex only and
        # the pending Jellyfin registration would never be retried.
        retry_config_pin = (retry_child.config or {}).get("server_id")
        assert not retry_config_pin, (
            f"Retry must NOT carry config.server_id when parent had no explicit pin; "
            f"got config.server_id={retry_config_pin!r}. This would restrict the retry to "
            f"Plex only and leave Jellyfin's pending registration un-retried — the production "
            f"bug observed on one chain."
        )
        # And at the orchestrator boundary: neither run was restricted to one server.
        assert [run["server_id_filter"] for run in run_calls] == [None, None]

    def test_explicit_config_pin_is_preserved_on_retry(self, app, tmp_path):
        """The complement to the previous test: when the parent DOES
        carry an explicit ``config.server_id`` (manual reprocess pinned
        to one server, or a multi-Plex install where the user wants
        the retry scoped), that pin MUST flow through to the retry.

        Dropping inheritance unconditionally would break the
        explicit-pin case — a user who manually pinned a retry to
        EmbyTest would see the retry fan out and write extra trickplay
        on the un-targeted servers.
        """

        run_calls: list[dict] = []

        def fake_run_processing(config, selected_gpus, **kwargs):
            run_calls.append(
                {
                    "job_id": kwargs.get("job_id"),
                    "server_id_filter": getattr(config, "server_id_filter", None),
                }
            )
            jm = get_job_manager()
            target = (jm.get_job(kwargs.get("job_id")).config or {}).get("parent_job_id") or kwargs.get("job_id")
            if len(run_calls) == 1:
                jm.record_file_result(
                    target,
                    "/data/tv/Show S01E01.mkv",
                    "generated",
                    "",
                    "[GPU 0]",
                    servers=[
                        {
                            "server_id": "emby-1",
                            "server_name": "EmbyTest",
                            "server_type": "emby",
                            "status": "published_pending_registration",
                            "message": "not indexed",
                        }
                    ],
                )
            else:
                jm.record_file_result(
                    target,
                    "/data/tv/Show S01E01.mkv",
                    "generated",
                    "",
                    "[GPU 0]",
                    servers=[
                        {
                            "server_id": "emby-1",
                            "server_name": "EmbyTest",
                            "server_type": "emby",
                            "status": "published",
                            "message": "registered",
                        }
                    ],
                )
            return {
                "outcome": {"generated": 1},
                "webhook_resolution": _all_resolved(1),
            }

        with _chain_env(app, fake_run_processing):
            jm = get_job_manager()
            # Parent carries an EXPLICIT config.server_id pin — e.g. a
            # manual reprocess scoped to EmbyTest. The retry MUST keep
            # it.
            job = jm.create_job(
                library_name="Show S01E01",
                config={"source": "manual", "server_id": "emby-1"},
                server_id="emby-1",
                server_name="EmbyTest",
                server_type="emby",
            )
            start_job_async(
                job.id,
                config_overrides={
                    "webhook_paths": ["/data/tv/Show S01E01.mkv"],
                    "server_id": "emby-1",  # the explicit pin from the manual reprocess
                    "webhook_retry_count": 3,
                    "webhook_retry_delay": 30,
                },
            )

        retry_children = _retry_children_of(jm.get_all_jobs(), job.id)
        assert len(retry_children) == 1, "Expected one retry"
        assert [run["server_id_filter"] for run in run_calls] == ["emby-1", "emby-1"]
        retry_child = retry_children[0]
        retry_config_pin = (retry_child.config or {}).get("server_id")
        assert retry_config_pin == "emby-1", (
            f"Explicit config.server_id pin must be preserved on retry; got {retry_config_pin!r}"
        )

    def test_multi_server_picks_are_kept_on_retry_without_a_single_pin(self, app, tmp_path):
        """A job that picked libraries on two servers has no ``server_id`` pin; its retry must keep the same
        ``libraries`` pairs (the allow-list for publishing) and still be unpinned."""

        pairs = [
            {"server_id": "plex-1", "library_id": "1"},
            {"server_id": "emby-1", "library_id": "e1"},
        ]
        run_calls: list[str] = []
        owed: list[dict] = []

        def fake_run_processing(config, selected_gpus, **kwargs):
            run_calls.append(kwargs.get("job_id"))
            owed.append(config.retry_owed)
            jm = get_job_manager()
            target = (jm.get_job(kwargs.get("job_id")).config or {}).get("parent_job_id") or kwargs.get("job_id")
            status = "published_pending_registration" if len(run_calls) == 1 else "published"
            jm.record_file_result(
                target,
                "/data/tv/Show S01E01.mkv",
                "generated",
                "",
                "[GPU 0]",
                servers=[
                    {
                        "server_id": "emby-1",
                        "server_name": "EmbyTest",
                        "server_type": "emby",
                        "status": status,
                        "message": "",
                    }
                ],
            )
            return {
                "outcome": {"generated": 1},
                "webhook_resolution": _all_resolved(1),
            }

        with _chain_env(app, fake_run_processing):
            jm = get_job_manager()
            job = jm.create_job(library_name="Picks", config={"source": "manual", "libraries": pairs})
            start_job_async(
                job.id,
                config_overrides={
                    "libraries": pairs,
                    "webhook_paths": ["/data/tv/Show S01E01.mkv"],
                    "webhook_retry_count": 3,
                    "webhook_retry_delay": 30,
                },
            )

        retry_children = _retry_children_of(jm.get_all_jobs(), job.id)
        assert len(retry_children) == 1, "Expected one retry"
        retry_config = retry_children[0].config or {}
        assert retry_config.get("libraries") == pairs
        assert "server_id" not in retry_config
        # The retry is told which of its files still have a preview to register.
        assert owed == [{}, {"/data/tv/Show S01E01.mkv": {"emby-1": "published_pending_registration"}}]

    def test_a_regenerate_retry_leaves_the_form_of_the_file_that_succeeded(self, app, tmp_path):
        """One sent path, two servers that see it under different folders: only the server that failed is redone."""
        sent, on_plex, on_emby = "/sent/a.mkv", "/plex/a.mkv", "/emby/a.mkv"
        regenerate: list[dict[str, object]] = []

        def fake_run_processing(config, selected_gpus, **kwargs):
            regenerate.append(
                {
                    path: resolve_per_item_regenerate(config, SimpleNamespace(canonical_path=path))
                    for path in (on_plex, on_emby)
                }
            )
            jm = get_job_manager()
            job_id = kwargs.get("job_id")
            target = (jm.get_job(job_id).config or {}).get("parent_job_id") or job_id
            failed = len(regenerate) == 1
            for path, server, outcome, status in (
                (on_plex, "plex-1", "generated", "published"),
                (on_emby, "emby-1", "failed" if failed else "generated", "failed" if failed else "published"),
            ):
                row = {"server_id": server, "server_name": server, "server_type": "plex", "status": status}
                jm.record_file_result(target, path, outcome, "", "[CPU 0]", servers=[{**row, "message": ""}])
            resolution = _all_resolved(1, {on_plex: sent, on_emby: sent})
            resolution["failed_paths"] = [sent] if failed else []
            return {"outcome": {"generated": 1}, "webhook_resolution": resolution}

        with _chain_env(app, fake_run_processing):
            jm = get_job_manager()
            job = jm.create_job(library_name="A", config={"source": "manual", "force_generate": True})
            start_job_async(
                job.id,
                config_overrides={
                    "force_generate": True,
                    "webhook_paths": [sent],
                    "webhook_retry_count": 3,
                    "webhook_retry_delay": 30,
                },
            )

        assert regenerate == [{on_plex: True, on_emby: True}, {on_plex: False, on_emby: frozenset({"emby-1"})}]

    def test_only_success_status_does_not_trigger_retry(self, app, tmp_path):
        """Negative case: a row whose publishers all reported
        ``published`` must NOT trigger a retry. Without this assertion,
        a regression that added ``published`` to the trigger set would
        silently retry every successful job.
        """

        run_calls: list[dict] = []

        def fake_run_processing(config, selected_gpus, **kwargs):
            run_calls.append({"job_id": kwargs.get("job_id")})
            jm = get_job_manager()
            jm.record_file_result(
                kwargs.get("job_id"),
                "/data/tv/Show/S01E01.mkv",
                "generated",
                "",
                "[GPU 0]",
                servers=_plex_row("published"),
            )
            return {
                "outcome": {"generated": 1},
                "webhook_resolution": _all_resolved(1),
            }

        with _chain_env(app, fake_run_processing, backoff=False):
            job = get_job_manager().create_job(
                library_name="The Show",
                config={"source": "sonarr"},
            )
            start_job_async(
                job.id,
                config_overrides={
                    "webhook_paths": ["/data/tv/Show/S01E01.mkv"],
                    "webhook_retry_count": 3,
                    "webhook_retry_delay": 30,
                },
            )

        # No retry should fire — only 1 run total.
        assert len(run_calls) == 1, f"Success status must NOT spawn a retry; got {len(run_calls)} runs"
        retry_jobs = _retry_children_of(get_job_manager().get_all_jobs(), job.id)
        assert retry_jobs == [], f"Success must spawn 0 retries; got {len(retry_jobs)}"

    def test_file_gone_from_disk_spawns_no_retry_and_completes_green(self, app, tmp_path):
        """Production: Plex's webhook named a file Sonarr had replaced
        a minute earlier. That row was ``skipped_file_not_found``, so the job rescanned Plex, retried for 16 minutes
        and failed on "check path mapping configuration". A ``skipped_source_gone`` row must end the job green on its
        first run: no retry job, no warning or error text.
        """

        webhook_path = "/data/tv/Slow Horses/Season 06/Slow Horses - S06E02-CAKES.mkv"
        reason = "Skipped: replaced by a newer file (Slow Horses - S06E02.mkv)"
        run_calls: list[dict] = []

        def fake_run_processing(config, selected_gpus, **kwargs):
            run_calls.append(
                {
                    "job_id": kwargs.get("job_id"),
                    "webhook_paths": list(getattr(config, "webhook_paths", []) or []),
                }
            )
            get_job_manager().record_file_result(
                kwargs.get("job_id"), webhook_path, "skipped_source_gone", reason, "Checking"
            )
            return {
                "outcome": {"skipped_source_gone": 1, "generated": 0, "failed": 0},
                "webhook_resolution": _all_resolved(1),
            }

        with _chain_env(app, fake_run_processing, backoff=False):
            job = get_job_manager().create_job(library_name="Slow Horses S06E02", config={"source": "plex"})
            start_job_async(
                job.id,
                config_overrides={
                    "webhook_paths": [webhook_path],
                    "webhook_retry_count": 3,
                    "webhook_retry_delay": 30,
                },
            )

        assert run_calls == [{"job_id": job.id, "webhook_paths": [webhook_path]}]
        retry_jobs = _retry_children_of(get_job_manager().get_all_jobs(), job.id)
        assert retry_jobs == []
        finished = get_job_manager().get_job(job.id)
        assert finished.status is JobStatus.COMPLETED
        assert finished.error is None
        assert "resolution_summary" not in (finished.config or {})
        rows = list(get_job_manager().get_file_results(job.id))
        assert [(r["file"], r["outcome"], r["reason"]) for r in rows] == [(webhook_path, "skipped_source_gone", reason)]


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
            return {"outcome": {"generated": 0}}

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
            return {"outcome": {"generated": 0}}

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
            return {"outcome": {"generated": 0}}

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
            return {"outcome": {"generated": 0}}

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
            return {
                "outcome": {"generated": 0, "failed": 1},
                "webhook_resolution": {
                    "unresolved_paths": [],
                    "node_failed": {path: why},
                    "resolved_count": 1,
                    "total_paths": 1,
                    "path_hints": [],
                },
            }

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
            return {
                "outcome": {"generated": 0, "failed": 0},
                "webhook_resolution": {
                    "unresolved_paths": ["/mnt/movies/Foo.mkv", "/mnt/tv/Bar.mkv"],
                    "resolved_count": 0,
                    "total_paths": 2,
                    "path_hints": [movies_hint, tv_hint],
                    "path_hint_map": {
                        "/mnt/movies/Foo.mkv": movies_hint,
                        "/mnt/tv/Bar.mkv": tv_hint,
                    },
                },
            }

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
            return {
                "outcome": {},
                "webhook_resolution": {
                    "unresolved_paths": [],
                    "outside_media_root": [path],
                    "path_hint_map": {path: "That path is outside the media folder."},
                    "resolved_count": 0,
                    "total_paths": 1,
                },
            }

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
            return {
                "outcome": {"generated": 1},
                "webhook_resolution": _all_resolved(1),
            }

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
                return {
                    "outcome": {"generated": 1, "skipped_file_not_found": 1},
                    "webhook_resolution": _all_resolved(2),
                }
            for path in (waiting, gone):
                jm.record_file_result(head_id, path, "generated", "", "[GPU 0]")
            return {"outcome": {"generated": 2}, "webhook_resolution": _all_resolved(2)}

        with _chain_env(app, fake_run_processing, backoff=False):
            jm = get_job_manager()
            job = jm.create_job(library_name="2 files", config={"source": "sonarr"})
            start_job_async(job.id, config_overrides={"webhook_paths": [waiting, gone], "webhook_retry_count": 1})
            (retry,) = _retries_of(jm, job.id)

        assert run_calls == [[waiting, gone], [waiting, gone]]
        assert retry.config["retry_reason"]["pending_by_server"] == {"Plex Main": 1}
        assert retry.config["retry_reason"]["stale_paths"] == 1
        assert retry.config["retry_reason"]["unresolved"] == 0


# ---------------------------------------------------------------------------
# How a job and its retry chain end: badge, message, and which files a retry runs
# ---------------------------------------------------------------------------


def _all_resolved(count: int, input_by_canonical: dict | None = None) -> dict:
    payload = {
        "unresolved_paths": [],
        "resolved_count": count,
        "total_paths": count,
        "path_hints": [],
    }
    if input_by_canonical is not None:
        payload["input_by_canonical"] = input_by_canonical
    return payload


def _chain_head_id(jm, job_id: str) -> str:
    return (jm.get_job(job_id).config or {}).get("parent_job_id") or job_id


def _retries_of(jm, head_id: str) -> list:
    return sorted(
        (j for j in jm.get_all_jobs() if (j.config or {}).get("parent_job_id") == head_id),
        key=lambda j: j.config["retry_attempt"],
    )


def _plex_row(status: str) -> list[dict]:
    return [{"server_id": "plex-1", "server_name": "Plex Main", "server_type": "plex", "status": status}]


@contextmanager
def _chain_ends(jm):
    """Record how each chain end left the chain head: ``(outcome, status, error, successes)``, the successes
    being those an exhausted chain was told of (None for a completed one: its status says what they were).

    Read at the moment the chain ends, not afterwards: under the sync-thread shim a retry runs nested inside the
    job that queued it, so that job's own completion lands after its chain has already ended (in production the
    retry starts on its own thread, after its delay).
    """
    ends: list[tuple] = []
    real = jm.upsert_retry_chain_job

    def record(**kwargs):
        job = real(**kwargs)
        if kwargs["outcome"] in ("completed", "exhausted"):
            successes = kwargs.get("successes", 0) if kwargs["outcome"] == "exhausted" else None
            ends.append((kwargs["outcome"], job.status.value, job.error, successes))
        return job

    with patch.object(jm, "upsert_retry_chain_job", side_effect=record):
        yield ends


@pytest.fixture()
def no_retry_wait():
    """Retries start at once instead of counting down their backoff."""
    with patch("media_preview_generator.web.routes.job_runner.is_force_fire_now_set", return_value=True):
        yield


class TestFilesNotFoundBesideSuccesses:
    """One nightly scan: 0 generated, 115,831 already existed, 6 not found, 2 failed. It ended red "Failed …
    check path mapping configuration", though working path mappings had found 115,831 files."""

    def test_scan_with_a_few_files_not_found_ends_amber_with_a_plain_message(self, app, tmp_path):
        def fake_run_processing(config, selected_gpus, **kwargs):
            get_job_manager().record_file_result(
                kwargs["job_id"], "/data/tv/Gone/S01E01.mkv", "skipped_file_not_found", "file gone", "Library scan"
            )
            return {"outcome": {"skipped_bif_exists": 115831, "skipped_file_not_found": 6, "failed": 2}}

        with _chain_env(app, fake_run_processing, backoff=False):
            jm = get_job_manager()
            job = jm.create_job(library_name="TV Shows", config={})
            start_job_async(job.id, config_overrides=None)
            finished = jm.get_job(job.id)
            logs = jm.get_logs(job.id) or []
            retries = _retries_of(jm, job.id)

        assert finished.status is JobStatus.COMPLETED
        summary = "2 file(s) failed. 6 file(s) weren't found on disk. 115,831 of 115,839 file(s) were fine"
        assert finished.error == summary
        # Said once in the job log, not clause by clause and then again joined.
        assert [line.split(" - ", 1)[1] for line in logs if "weren't found on disk" in line or "failed" in line] == [
            summary,
            f"Job {job.id} completed with warnings: {summary}",
        ], logs
        assert not any("path mapping" in line for line in logs), logs
        # A scan's own not-found files have no webhook path to resubmit: no retry is queued for them.
        assert retries == []

    def test_scan_where_nothing_succeeded_still_fails_and_points_at_the_files_panel(self, app, tmp_path):
        def fake_run_processing(config, selected_gpus, **kwargs):
            return {"outcome": {"skipped_file_not_found": 6}}

        with _chain_env(app, fake_run_processing, backoff=False):
            jm = get_job_manager()
            job = jm.create_job(library_name="TV Shows", config={})
            start_job_async(job.id, config_overrides=None)
            finished = jm.get_job(job.id)

        assert finished.status is JobStatus.FAILED
        assert finished.error == "6 of 6 item(s) weren't found on disk. See each file's reason in the Files panel"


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
    from media_preview_generator.processing.generator import ProcessingResult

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
        return {"outcome": {"skipped_bif_exists": 1}, "webhook_resolution": _all_resolved(1, {path: path})}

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
    from media_preview_generator.processing.generator import ProcessingResult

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
        return {"outcome": {"generated": 1}, "webhook_resolution": _all_resolved(1, {path: path})}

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
        patch("media_preview_generator.web.routes.job_runner.is_shutting_down", return_value=stopping),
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
        return {"outcome": {"skipped_bif_exists": 1}}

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


class TestRetryRunsOnlyTheUnresolvedFiles:
    """Two production chains: one ("10 files": 6 done, 4 not found, every retry re-ran all 10 and the chain ended
    "did not register 10 file(s)") and one ("Retry: 18 files" ran 6)."""

    @pytest.mark.parametrize("mapped", [False, True], ids=["same-path", "webhook-path-mapped"])
    def test_one_done_one_not_found_retries_just_the_missing_file(self, app, tmp_path, no_retry_wait, mapped):
        raw = {"done": "/data/tv/Show/S01E01.mkv", "missing": "/data/tv/Show/S01E02.mkv"}
        prefix = "/mnt/disk3" if mapped else ""
        canonical = {key: prefix + path for key, path in raw.items()}
        run_calls: list[list[str]] = []

        def resolution(keys):
            # The same-path cell also covers a payload without the map (file rows keyed by the webhook's own path).
            return _all_resolved(len(keys), {canonical[k]: raw[k] for k in keys} if mapped else None)

        def fake_run_processing(config, selected_gpus, **kwargs):
            run_calls.append(list(config.webhook_paths or []))
            jm = get_job_manager()
            head_id = _chain_head_id(jm, kwargs["job_id"])
            if len(run_calls) == 1:
                jm.record_file_result(head_id, canonical["done"], "skipped_bif_exists", "", "Checking")
                jm.record_file_result(head_id, canonical["missing"], "skipped_file_not_found", "file gone", "Checking")
                return {
                    "outcome": {"skipped_bif_exists": 1, "skipped_file_not_found": 1},
                    "webhook_resolution": resolution(["done", "missing"]),
                }
            jm.record_file_result(head_id, canonical["missing"], "generated", "", "[GPU 0]")
            return {"outcome": {"generated": 1}, "webhook_resolution": resolution(["missing"])}

        with _chain_env(app, fake_run_processing, backoff=False):
            jm = get_job_manager()
            job = jm.create_job(library_name="2 files", config={"source": "sonarr"})
            with _chain_ends(jm) as ends:
                start_job_async(
                    job.id,
                    config_overrides={
                        "webhook_paths": list(raw.values()),
                        "webhook_retry_count": 3,
                        "webhook_retry_delay": 30,
                    },
                )
            head_logs = jm.get_logs(job.id) or []
            retries = _retries_of(jm, job.id)

        assert run_calls == [list(raw.values()), [raw["missing"]]]
        assert [r.library_name for r in retries] == ["Retry: 1 file"]
        assert retries[0].config["path_count"] == 1
        assert retries[0].config["retry_reason"] == {
            "unresolved": 0,
            "stale_paths": 1,
            "pending_by_server": {},
            "chapter_waits_by_server": {},
        }
        assert any(line.endswith("1 file(s) weren't found on disk. 1 path(s) sent for retry") for line in head_logs), (
            head_logs
        )
        assert not any("2 path(s)" in line or "path mapping" in line for line in head_logs), head_logs
        # The job's own log is for its user: job bookkeeping stays out of it (the retry is announced in plain words).
        assert any("(retry 1 of 3)" in line for line in head_logs), head_logs
        assert not any("Created job" in line or "chain is active" in line for line in head_logs), head_logs
        assert ends == [("completed", "completed", None, None)]

    def test_a_scans_own_not_found_files_do_not_make_its_retry_run_again(self, app, tmp_path, no_retry_wait):
        """One scan had 27 files not on disk and 1 not indexed. Its retries ran the 1 file, but each one saw
        the scan's 27 not-found rows, resubmitted its own path and the chain ran out. The retry of the indexed-late
        file ends the chain; the scan's not-found files stay on its row as a warning, not wiped to green.
        """

        late = "/data/tv/Dateline/S34E01.mkv"
        run_calls: list[list[str]] = []

        def fake_run_processing(config, selected_gpus, **kwargs):
            run_calls.append(list(getattr(config, "webhook_paths", None) or []))
            jm = get_job_manager()
            head_id = _chain_head_id(jm, kwargs["job_id"])
            if len(run_calls) == 1:
                jm.record_file_result(head_id, "/data/tv/Old/S01E01.mkv", "skipped_bif_exists", "", "Library scan")
                jm.record_file_result(
                    head_id, "/data/tv/Gone/S01E01.mkv", "skipped_file_not_found", "file gone", "Library scan"
                )
                jm.record_file_result(
                    head_id, late, "skipped_not_indexed", "", "[GPU 0]", servers=_plex_row("skipped_not_indexed")
                )
                return {"outcome": {"skipped_bif_exists": 1, "skipped_file_not_found": 1, "skipped_not_indexed": 1}}
            jm.record_file_result(
                head_id, late, "skipped_bif_exists", "", "Checking", servers=_plex_row("skipped_output_exists")
            )
            return {"outcome": {"skipped_bif_exists": 1}, "webhook_resolution": _all_resolved(1, {late: late})}

        with _chain_env(app, fake_run_processing, backoff=False):
            jm = get_job_manager()
            job = jm.create_job(library_name="TV Shows", config={})
            with _chain_ends(jm) as ends:
                start_job_async(job.id, config_overrides=None)
            head_logs = jm.get_logs(job.id) or []
            retries = _retries_of(jm, job.id)

        assert run_calls == [[], [late]]
        assert [r.config["retry_reason"] for r in retries] == [
            {
                "unresolved": 0,
                "stale_paths": 0,
                "pending_by_server": {"Plex Main": 1},
                "chapter_waits_by_server": {},
                "wait_reasons_by_server": {"Plex Main": {"the server hasn't indexed the file yet": 1}},
            }
        ]
        assert any(
            line.endswith(
                "Plex Main needs another attempt × 1 (the server hasn't indexed the file yet), "
                "retry scheduled in 60s (retry 1 of 3)"
            )
            for line in head_logs
        )
        assert ends == [("completed", "completed", "1 file(s) weren't found on disk", None)]


class TestExhaustedChainEnd:
    """An exhausted chain is red only when none of its files succeeded, and counts only the files still missing."""

    GAVE_UP_ONE = (
        "1 file(s) still need attention after 2 retries, so no more retries are queued. "
        "The next scheduled scan will pick them up."
    )

    def _run_chain(self, app, first_rows: dict[str, str], retry_rows: dict[int, dict[str, str]], retry_count: int):
        """Run a webhook job whose files end as ``first_rows`` ({path: outcome}), then ``retry_rows[attempt]``."""

        run_calls: list[list[str]] = []

        def fake_run_processing(config, selected_gpus, **kwargs):
            run_calls.append(list(config.webhook_paths or []))
            jm = get_job_manager()
            head_id = _chain_head_id(jm, kwargs["job_id"])
            rows = first_rows if len(run_calls) == 1 else retry_rows[len(run_calls) - 1]
            outcome: dict[str, int] = {}
            for path, result in rows.items():
                servers = _plex_row("skipped_not_in_library") if result == "skipped_not_indexed" else None
                jm.record_file_result(head_id, path, result, "", "[GPU 0]", servers=servers)
                outcome[result] = outcome.get(result, 0) + 1
            return {"outcome": outcome, "webhook_resolution": _all_resolved(len(rows))}

        with _chain_env(app, fake_run_processing, backoff=False):
            jm = get_job_manager()
            job = jm.create_job(library_name=f"{len(first_rows)} files", config={"source": "sonarr"})
            with _chain_ends(jm) as ends:
                start_job_async(
                    job.id,
                    config_overrides={
                        "webhook_paths": list(first_rows),
                        "webhook_retry_count": retry_count,
                        "webhook_retry_delay": 30,
                    },
                )
            logs = {r.config["retry_attempt"]: jm.get_logs(r.id) or [] for r in _retries_of(jm, job.id)}
        return run_calls, ends, logs

    @pytest.mark.parametrize("still", ["skipped_file_not_found", "skipped_not_indexed"])
    @pytest.mark.parametrize(
        ("done_outcome", "status", "successes"),
        [("skipped_bif_exists", "completed", 1), ("generated", "completed", 1), (None, "failed", 0)],
        ids=["one-already-existed-amber", "one-generated-amber", "nothing-succeeded-red"],
    )
    def test_chain_head_badge_and_count(self, app, tmp_path, no_retry_wait, still, done_outcome, status, successes):
        a, b = "/data/tv/Show/S01E01.mkv", "/data/tv/Show/S01E02.mkv"
        first = {a: done_outcome, b: still} if done_outcome else {b: still}

        run_calls, ends, _logs = self._run_chain(app, first, {1: {b: still}, 2: {b: still}}, retry_count=2)

        assert run_calls == [list(first), [b], [b]]
        assert ends == [
            ("exhausted", status, f"{self.GAVE_UP_ONE} Check the Files panel for the affected paths.", successes)
        ]

    def test_a_file_a_retry_finished_counts_as_a_success_of_the_chain(self, app, tmp_path, no_retry_wait):
        """One chain: 8 files none indexed at first, 3 finished on retries, 5 never were. The head's own run
        had no successes, but the chain did: amber, counting the files still waiting."""
        a, b = "/data/tv/Show/S01E01.mkv", "/data/tv/Show/S01E02.mkv"
        waiting = "skipped_not_indexed"

        run_calls, ends, _logs = self._run_chain(
            app, {a: waiting, b: waiting}, {1: {a: "generated", b: waiting}, 2: {b: waiting}}, retry_count=2
        )

        assert run_calls == [[a, b], [a, b], [b]]
        assert ends == [
            ("exhausted", "completed", f"{self.GAVE_UP_ONE} Check the Files panel for the affected paths.", 1)
        ]

    @pytest.mark.parametrize(
        ("done_outcome", "status"),
        [("generated", "completed"), (None, "failed")],
        ids=["one-generated-amber", "nothing-succeeded-red"],
    )
    def test_a_chain_whose_retry_failed_its_file_is_red_only_when_nothing_succeeded(
        self, app, tmp_path, no_retry_wait, done_outcome, status
    ):
        """A webhook's file wasn't found, the retry found it and FFmpeg failed: nothing is left to retry, so the chain
        ends "completed" with the failure as its leftover. With no success in the chain that is a total failure."""
        a, b = "/data/tv/Show/S01E01.mkv", "/data/tv/Show/S01E02.mkv"
        first = {a: done_outcome, b: "skipped_file_not_found"} if done_outcome else {b: "skipped_file_not_found"}

        run_calls, ends, _logs = self._run_chain(app, first, {1: {b: "failed"}}, retry_count=2)

        assert run_calls == [list(first), [b]]
        assert ends == [("completed", status, "1 file(s) failed", None)]

    def test_the_gave_up_line_is_the_chains_one_warning(self, app, tmp_path, no_retry_wait):
        """The last retry says once, as a WARNING, that it gave up; the earlier retry doesn't say it at all."""
        b = "/data/tv/Show/S01E02.mkv"
        waiting = "skipped_not_indexed"

        _runs, _ends, logs = self._run_chain(app, {b: waiting}, {1: {b: waiting}, 2: {b: waiting}}, 2)

        # complete_job's own "Job <id> completed with warnings: …" app-log line repeats the text at INFO.
        said = {
            attempt: [
                line.split("] ", 1)[1]
                for line in lines
                if "still need attention" in line and "completed with warnings" not in line
            ]
            for attempt, lines in logs.items()
        }
        assert said == {1: [], 2: [f"WARNING - {self.GAVE_UP_ONE}"]}
        warnings = [line for line in logs[2] if "WARNING" in line and "still need attention" in line]
        assert len(warnings) == 1, warnings


class TestRetryRowPastTheFileResultsCap:
    """One scan: retries 2 and 3 found the late file's preview done, but the chain head's Files-panel bucket
    for "already existed" was full, their row was dropped, and the stale "not indexed" row kept the chain retrying
    until it failed."""

    def test_a_retrys_result_is_recorded_on_a_full_bucket_and_ends_the_chain(self, app, tmp_path, no_retry_wait):
        from media_preview_generator.jobs.file_results import notify_file_result
        from media_preview_generator.processing.generator import ProcessingResult

        late = "/data/tv/Dateline/S34E01.mkv"
        run_calls: list[str] = []

        def fake_run_processing(config, selected_gpus, **kwargs):
            # Through the job's own file-result callback, as the workers report: the retry's rows must reach the
            # chain head's file past its cap.
            run_calls.append(kwargs["job_id"])
            if len(run_calls) == 1:
                for i in range(4):
                    notify_file_result(f"/data/tv/Old/S01E0{i}.mkv", ProcessingResult.SKIPPED_BIF_EXISTS, "", "Scan")
                notify_file_result(
                    late, ProcessingResult.SKIPPED_NOT_INDEXED, "", "[GPU 0]", servers=_plex_row("skipped_not_indexed")
                )
                return {"outcome": {"skipped_bif_exists": 4, "skipped_not_indexed": 1}}
            notify_file_result(
                late, ProcessingResult.SKIPPED_BIF_EXISTS, "", "Checking", servers=_plex_row("skipped_output_exists")
            )
            return {"outcome": {"skipped_bif_exists": 1}, "webhook_resolution": _all_resolved(1, {late: late})}

        with (
            _chain_env(app, fake_run_processing, backoff=False),
            patch.object(JobManager, "_FILE_RESULTS_PER_OUTCOME_CAP", 2),
        ):
            jm = get_job_manager()
            job = jm.create_job(library_name="TV Shows", config={})
            with _chain_ends(jm) as ends:
                start_job_async(job.id, config_overrides=None)
            latest = {r["file"]: r["outcome"] for r in jm.get_file_results(job.id) if r["file"]}

        assert len(run_calls) == 2, f"the scan plus one retry expected; got {len(run_calls)} runs"
        assert latest[late] == "skipped_bif_exists"
        assert ends == [("completed", "completed", None, None)]

    @pytest.mark.parametrize(
        ("failed", "not_found", "warning"),
        [
            (3, 0, "3 file(s) failed"),
            (0, 3, "3 file(s) weren't found on disk"),
            (4, 3, "4 file(s) failed. 3 file(s) weren't found on disk"),
            (2, 1, "2 file(s) failed. 1 file(s) weren't found on disk"),  # at and under the cap of 2
        ],
    )
    def test_the_chains_leftover_warning_counts_files_whose_rows_the_cap_dropped(
        self, app, tmp_path, no_retry_wait, failed, not_found, warning
    ):
        """The Files panel lists 5,000 rows per outcome; a scan with more failures than that still failed them all."""
        from media_preview_generator.jobs.file_results import notify_file_result
        from media_preview_generator.processing.generator import ProcessingResult

        late = "/data/tv/Dateline/S34E01.mkv"
        run_calls: list[str] = []

        def fake_run_processing(config, selected_gpus, **kwargs):
            run_calls.append(kwargs["job_id"])
            if len(run_calls) == 1:
                notify_file_result("/data/tv/Old/S01E01.mkv", ProcessingResult.SKIPPED_BIF_EXISTS, "", "Scan")
                for i in range(failed):
                    notify_file_result(f"/data/tv/Bad/S01E0{i}.mkv", ProcessingResult.FAILED, "boom", "[GPU 0]")
                for i in range(not_found):
                    notify_file_result(
                        f"/data/tv/Gone/S01E0{i}.mkv", ProcessingResult.SKIPPED_FILE_NOT_FOUND, "", "Scan"
                    )
                notify_file_result(
                    late, ProcessingResult.SKIPPED_NOT_INDEXED, "", "[GPU 0]", servers=_plex_row("skipped_not_indexed")
                )
                return {
                    "outcome": {
                        "skipped_bif_exists": 1,
                        "failed": failed,
                        "skipped_file_not_found": not_found,
                        "skipped_not_indexed": 1,
                    }
                }
            notify_file_result(
                late, ProcessingResult.SKIPPED_BIF_EXISTS, "", "Checking", servers=_plex_row("skipped_output_exists")
            )
            return {"outcome": {"skipped_bif_exists": 1}, "webhook_resolution": _all_resolved(1, {late: late})}

        with (
            _chain_env(app, fake_run_processing, backoff=False),
            patch.object(JobManager, "_FILE_RESULTS_PER_OUTCOME_CAP", 2),
        ):
            jm = get_job_manager()
            job = jm.create_job(library_name="TV Shows", config={})
            with _chain_ends(jm) as ends:
                start_job_async(job.id, config_overrides=None)

        assert len(run_calls) == 2, f"the scan plus one retry expected; got {len(run_calls)} runs"
        assert ends == [("completed", "completed", warning, None)]


class TestJobStartedLoggedOnce:
    """Every job log had two "Job started" lines: one when the job took its slot, one when its files began."""

    def test_one_job_started_line(self, app, tmp_path):
        def fake_run_processing(config, selected_gpus, **kwargs):
            kwargs["on_dispatch_start"]()
            return {"outcome": {"generated": 1}}

        with _chain_env(app, fake_run_processing, backoff=False):
            jm = get_job_manager()
            job = jm.create_job(library_name="Movies", config={})
            start_job_async(job.id, config_overrides=None)
            logs = jm.get_logs(job.id) or []

        assert len([line for line in logs if line.endswith("INFO - Job started")]) == 1, logs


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
            return {"outcome": {outcome: 1}, "webhook_resolution": _all_resolved(1, {late: late})}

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
            return {"outcome": {"skipped_not_indexed": 1}, "webhook_resolution": _all_resolved(1, {late: late})}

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
    from media_preview_generator.processing.generator import ProcessingResult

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
        return {"outcome": {"skipped_bif_exists": 1}, "webhook_resolution": _all_resolved(1, {path: path})}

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


# Both servers' Movies libraries cover it once ``owned_movies`` has run.
LIBRARY = "/media/movies"


@pytest.fixture()
def owned_movies(app):
    from media_preview_generator.web.settings_manager import get_settings_manager

    manager = get_settings_manager()
    servers = manager.get("media_servers")
    for server in servers:
        for library in server["libraries"]:
            library["remote_paths"] = [LIBRARY]
    manager.set("media_servers", servers)


def _failing_dispatch(record, reason: str, worker: str, *, node_failure: bool):
    """A stand-in for ``_dispatch_processable_items`` that fails every file with ``reason``, writing the row a worker
    writes. ``record(paths, config)`` sees each dispatch; ``node_failure`` reports the files as their node's doing.
    """
    from media_preview_generator.jobs.file_results import notify_file_result
    from media_preview_generator.processing.generator import ProcessingResult

    def dispatch(pairs, **kwargs):
        paths = [item.canonical_path for _, item in pairs]
        record(paths, kwargs["config"])
        for failed in paths:
            notify_file_result(failed, ProcessingResult.FAILED, reason, worker)
        return {
            "completed": 0,
            "failed": len(paths),
            "cancelled": False,
            "outcome": {"failed": len(paths)},
            "failed_paths": [] if node_failure else paths,
            "node_failures": dict.fromkeys(paths, reason) if node_failure else {},
        }

    return dispatch


class TestAFileThatFailedIsAFailureNotAFileNoServerFound:
    """A node that couldn't use its temp folder refused every file: the job rewrote each file's row to "Not
    found on any configured media server … Add the webhook's path root" and said "N not found on any server, retry
    scheduled … (retry 1 of 5)", though every server owned the files. The orchestrator runs for real here; only the
    dispatcher is stood in for, writing the row a worker writes."""

    def _run(self, app, path: str, reason: str, worker: str):
        """Run a one-file webhook job (one retry allowed) whose every dispatch fails ``path`` with ``reason``."""
        dispatched: list[list[str]] = []
        dispatch = _failing_dispatch(lambda paths, config: dispatched.append(paths), reason, worker, node_failure=False)

        with (
            app.app_context(),
            patch("media_preview_generator.jobs.orchestrator._dispatch_processable_items", side_effect=dispatch),
        ):
            jm = get_job_manager()
            job = jm.create_job(library_name="Film (2024)", config={"source": "radarr"})
            start_job_async(job.id, config_overrides={"webhook_paths": [path], "webhook_retry_count": 1})
            logs = jm.get_logs(job.id) or []
            rows = [r for r in jm.get_file_results(job.id) if r.get("file") == path]
            retries = _retries_of(jm, job.id)
        return dispatched, logs, rows, retries

    @pytest.mark.parametrize(
        ("reason", "worker"),
        [
            ("Frame generation failed: FFmpeg exited with code 1 (Invalid data found when processing input)", "CPU 1"),
            ("NAS refused the task: The node couldn't make a folder for the task in its temp folder", "NAS CPU 1"),
        ],
        ids=["ffmpeg-failed-here", "node-refused-it"],
    )
    def test_a_file_every_server_owns_that_failed_keeps_its_failure_and_is_retried(
        self, app, owned_movies, no_retry_wait, reason, worker
    ):
        path = f"{LIBRARY}/Film (2024)/Film (2024).mkv"

        dispatched, logs, rows, retries = self._run(app, path, reason, worker)

        assert not any(
            "not found on any server" in line or "no configured library" in line or "path root" in line for line in logs
        ), logs
        assert any("1 failed, retry scheduled in" in line and "(retry 1 of 1)" in line for line in logs), logs
        assert rows and all(r["outcome"] == "failed" and r["reason"] == reason for r in rows), rows
        assert dispatched == [[path], [path]]  # still retried, as any failed webhook file is
        assert retries[0].config["retry_reason"] == {
            "unresolved": 0,
            "stale_paths": 0,
            "pending_by_server": {},
            "chapter_waits_by_server": {},
            "failed": 1,
        }

    def test_a_path_no_server_owns_is_still_not_found_with_its_hint_and_retried(self, app, owned_movies, no_retry_wait):
        path = "/downloads/complete/Film (2024).mkv"

        dispatched, logs, rows, retries = self._run(app, path, "never dispatched", "CPU 1")

        assert dispatched == []
        assert any(
            "1 not found on any server, retry scheduled in" in line and "(retry 1 of 1)" in line for line in logs
        )
        assert rows and all(r["outcome"] == "unresolved_vendor" for r in rows), rows
        assert rows[-1]["reason"].startswith(
            f"Not found on any configured media server: Webhook sent '{path}' but no configured library matches it."
        )
        assert "Add the webhook's path root (e.g. '/downloads')" in rows[-1]["reason"]
        assert retries[0].config["retry_reason"]["unresolved"] == 1
        assert "failed" not in retries[0].config["retry_reason"]


class TestARetryKeepsWhatTheJobAskedFor:
    """Lab: a Regenerate job (the Files panel's Regenerate) whose file a node couldn't see was retried without the
    force flag, found the old BIF and ended "skipped_bif_exists": the preview asked for was never made again. The
    orchestrator and start_job_async run for real; only the dispatcher is stood in for."""

    PATH = f"{LIBRARY}/Film (2024)/Film (2024).mkv"

    def _dispatches(self, app, asked: dict) -> list[tuple[bool, list[str] | None]]:
        """``(regenerate_thumbnails, webhook_deleted_paths)`` of each dispatch of a job (two retries allowed) whose
        every dispatch fails its one file."""
        seen: list[tuple[bool, list[str] | None]] = []
        dispatch = _failing_dispatch(
            lambda paths, config: seen.append((config.regenerate_thumbnails, config.webhook_deleted_paths)),
            "not visible on NAS",
            "NAS CPU 1",
            node_failure=True,
        )

        overrides = {"webhook_paths": [self.PATH], **asked}
        with (
            app.app_context(),
            patch("media_preview_generator.jobs.orchestrator._dispatch_processable_items", side_effect=dispatch),
        ):
            jm = get_job_manager()
            job = jm.create_job(library_name="Manual: Film (2024).mkv", config=dict(overrides))
            start_job_async(job.id, config_overrides={**overrides, "webhook_retry_count": 2})
            assert len(_retries_of(jm, job.id)) == 2
        return seen

    @pytest.mark.parametrize(
        ("asked", "regenerate"),
        [
            ({"force_generate": True}, True),
            ({"regenerate_thumbnails": True}, True),
            ({"force_generate": False}, False),
            ({}, False),
        ],
        ids=["regenerate", "regenerate-thumbnails-key", "not-forced", "nothing-asked"],
    )
    def test_each_retry_regenerates_only_when_the_job_did(self, app, owned_movies, no_retry_wait, asked, regenerate):
        assert self._dispatches(app, asked) == [(regenerate, None)] * 3  # the job, its retry, the retry's retry

    def test_each_retry_of_an_upgrade_still_removes_the_replaced_releases_previews(
        self, app, owned_movies, no_retry_wait
    ):
        replaced = [f"{LIBRARY}/Film (2024)/Film (2024) 720p.mkv"]

        assert self._dispatches(app, {"webhook_deleted_paths": replaced}) == [(False, replaced)] * 3

    def test_each_retry_of_a_redo_older_job_redoes_the_same_features(self, app, owned_movies, no_retry_wait):
        scopes: list[frozenset[str]] = []

        dispatch = _failing_dispatch(
            lambda paths, config: scopes.append(config.redo_older),
            "not visible on NAS",
            "NAS CPU 1",
            node_failure=True,
        )

        overrides = {"webhook_paths": [self.PATH], "redo_older": ["chapter_thumbnails"]}
        with (
            app.app_context(),
            patch("media_preview_generator.jobs.orchestrator._dispatch_processable_items", side_effect=dispatch),
        ):
            jm = get_job_manager()
            job = jm.create_job(library_name="Manual: Film (2024).mkv", config=dict(overrides))
            start_job_async(job.id, config_overrides={**overrides, "webhook_retry_count": 2})

        assert scopes == [frozenset({"chapter_thumbnails"})] * 3

    def test_a_previews_redo_reaches_the_dispatch_and_its_retries_keep_the_marker(
        self, app, owned_movies, no_retry_wait
    ):
        from datetime import datetime

        from media_preview_generator.web.settings_manager import get_settings_manager

        since = "2026-12-07T10:00:00+00:00"
        get_settings_manager().set(
            "results_versions", {"previews": {"seen": [1], "since": since, "offer": "redo", "redone": None}}
        )
        seen: list[tuple[frozenset[str], float | None]] = []

        dispatch = _failing_dispatch(
            lambda paths, config: seen.append((config.redo_older, config.redo_previews_since)),
            "not visible on NAS",
            "NAS CPU 1",
            node_failure=True,
        )

        # The saved library selection is no part of a retry: a retry runs its own files.
        get_settings_manager().set("selected_libraries", ["1"])
        overrides = {"webhook_paths": [self.PATH], "redo_older": ["previews"]}
        with (
            app.app_context(),
            patch("media_preview_generator.jobs.orchestrator._dispatch_processable_items", side_effect=dispatch),
        ):
            jm = get_job_manager()
            job = jm.create_job(
                library_name="Redo older previews", config={**overrides, "results_versions_redo": "previews"}
            )
            start_job_async(job.id, config_overrides={**overrides, "webhook_retry_count": 2})
            retries = _retries_of(jm, job.id)

        assert seen == [(frozenset({"previews"}), datetime.fromisoformat(since).timestamp())] * 3
        assert len(retries) == 2
        assert [retry.config.get("results_versions_redo") for retry in retries] == ["previews"] * 2
        assert [retry.config.get("selected_libraries") for retry in retries] == [None] * 2


class TestARegenerateRetryRegeneratesOnlyFilesWithoutOutput:
    """Review of the fix above: a Regenerate job's retry also carries the files that were regenerated and only wait on
    a server indexing them or on Plex chapters. Forcing those again re-ran FFmpeg, rewrote their previews and forced
    their chapters on every retry (1m, 2m, 5m, 15m, 60m). The orchestrator, dispatcher, checking stage and worker run
    for real; only ``process_canonical_path`` is stood in for."""

    WAITING = f"{LIBRARY}/Waiting (2024)/Waiting (2024).mkv"
    CHAPTERS = f"{LIBRARY}/Chapters (2024)/Chapters (2024).mkv"
    FAILING = f"{LIBRARY}/Failing (2024)/Failing (2024).mkv"
    NODE = f"{LIBRARY}/Node (2024)/Node (2024).mkv"
    MISSING = f"{LIBRARY}/Missing (2024)/Missing (2024).mkv"
    # How each file's dispatch ends: the job's, its retry's, the retry's retry's.
    ENDS = {
        WAITING: ["waiting", "waiting", "waiting"],
        CHAPTERS: ["chapters", "chapters", "chapters"],
        FAILING: ["failed", "waiting", "waiting"],
        NODE: ["node", "failed", "waiting"],
        MISSING: ["not_found", "waiting", "waiting"],
    }

    def _regenerate_flags(self, app, asked: dict) -> dict[str, list[tuple[bool, bool]]]:
        """Run a job over :attr:`ENDS` (two retries allowed). Returns each file's ``regenerate`` given to
        ``process_canonical_path`` per dispatch, as ``(checking stage, worker)``."""
        from media_preview_generator.jobs.worker import WorkerPool
        from media_preview_generator.nodes.executor import FileNotVisibleError
        from media_preview_generator.processing.multi_server import (
            MultiServerResult,
            MultiServerStatus,
            PublisherResult,
            PublisherStatus,
        )

        flags: dict[str, list[tuple[bool, ...]]] = {}

        def fake_process(**kwargs):
            path = kwargs["canonical_path"]
            if kwargs.get("check_only"):
                flags.setdefault(path, []).append((kwargs["regenerate"],))
                return MultiServerResult(path, MultiServerStatus.NEEDS_GENERATION)
            flags[path][-1] += (kwargs["regenerate"],)
            end = self.ENDS[path][len(flags[path]) - 1]
            if end == "node":
                raise FileNotVisibleError("nas", "NAS", "missing", "NAS can't see the file")
            if end == "failed":
                return MultiServerResult(path, MultiServerStatus.FAILED, message="FFmpeg failed")
            if end == "not_found":
                return MultiServerResult(path, MultiServerStatus.SKIPPED_FILE_NOT_FOUND, message="not on disk yet")
            if end == "chapters":
                waits = PublisherResult(
                    "plex-1",
                    "Plex Main",
                    "plex_bundle",
                    PublisherStatus.PUBLISHED_PENDING_CHAPTERS,
                    artifacts={"chapters": {"status": "waiting", "retryable": True}},
                )
            else:
                waits = PublisherResult(
                    "emby-1", "Emby Spare", "emby_sidecar", PublisherStatus.PUBLISHED_PENDING_REGISTRATION
                )
            return MultiServerResult(path, MultiServerStatus.PUBLISHED, publishers=[waits], frame_count=4)

        overrides = {"webhook_paths": list(self.ENDS), **asked}
        with (
            app.app_context(),
            patch("media_preview_generator.processing.multi_server.process_canonical_path", side_effect=fake_process),
            # No other worker can run a file its node can't see, so it fails as a node failure.
            patch.object(WorkerPool, "can_run_outside", return_value=False),
        ):
            jm = get_job_manager()
            job = jm.create_job(library_name="Manual: 5 files", config=dict(overrides))
            start_job_async(job.id, config_overrides={**overrides, "webhook_retry_count": 2})
            assert len(_retries_of(jm, job.id)) == 2
        return flags

    @pytest.mark.parametrize("asked", [{"force_generate": True}, {"regenerate_thumbnails": True}])
    def test_each_retry_regenerates_only_the_files_that_got_no_output(self, app, owned_movies, no_retry_wait, asked):
        forced, checked = (True, True), (False, False)

        assert self._regenerate_flags(app, asked) == {
            self.WAITING: [forced, checked, checked],
            self.CHAPTERS: [forced, checked, checked],
            self.FAILING: [forced, forced, checked],
            self.NODE: [forced, forced, forced],
            self.MISSING: [forced, forced, checked],
        }

    @pytest.mark.parametrize("asked", [{"force_generate": False}, {}])
    def test_a_job_that_did_not_regenerate_never_regenerates_on_retry(self, app, owned_movies, no_retry_wait, asked):
        assert self._regenerate_flags(app, asked) == {path: [(False, False)] * 3 for path in self.ENDS}


@pytest.mark.parametrize("asked", [{"force_generate": True}, {}], ids=["regenerate", "normal"])
def test_a_partly_failed_files_retry_names_it_once_and_regenerates_only_the_failed_server(app, asked):
    sent, local = "/sender/tv/a.mkv", "/data/tv/a.mkv"
    rows = [
        {"server_id": sid, "server_name": sid, "server_type": kind, "status": status, "message": ""}
        for sid, kind, status in (
            ("plex-1", "plex", "published"),
            ("emby-1", "emby", "failed"),
            ("jelly-1", "jellyfin", "published_pending_registration"),
        )
    ]
    runs: list = []

    def fake_run_processing(config, selected_gpus, **kwargs):
        runs.append(config)
        jm = get_job_manager()
        head = _chain_head_id(jm, kwargs["job_id"])
        if len(runs) == 1:
            jm.record_file_result(head, local, "partly_failed", "", "[GPU 0]", servers=rows)
            resolution = {**_all_resolved(1, {local: sent}), "failed_paths": [sent]}
            return {"outcome": {"partly_failed": 1}, "webhook_resolution": resolution}
        fixed = [{**row, "status": "published"} for row in rows]
        jm.record_file_result(head, local, "generated", "", "[GPU 0]", servers=fixed)
        return {"outcome": {"generated": 1}, "webhook_resolution": _all_resolved(1, {local: sent})}

    with _chain_env(app, fake_run_processing):
        jm = get_job_manager()
        job = jm.create_job(library_name="A", config={"source": "sonarr"})
        start_job_async(
            job.id,
            config_overrides={"webhook_paths": [sent], "webhook_retry_count": 3, "webhook_retry_delay": 30, **asked},
        )

    assert len(runs) == 2
    assert runs[1].webhook_paths == [sent]
    assert runs[1].retry_owed == {local: {"emby-1": "failed", "jelly-1": "published_pending_registration"}}
    assert _regenerates_on_retry(runs[1], local) == (frozenset({"emby-1"}) if asked else False)
    assert jm.get_job(job.id).status is JobStatus.COMPLETED
    assert [row["outcome"] for row in jm.get_file_results(job.id)] == ["generated"]


def _regenerates_on_retry(config, path: str):
    from media_preview_generator.jobs.worker import resolve_per_item_regenerate
    from media_preview_generator.processing.types import ProcessableItem

    return resolve_per_item_regenerate(config, ProcessableItem(canonical_path=path, server_id=""))


@pytest.mark.parametrize("missed", ["skipped_not_in_library", "skipped_not_indexed"])
@pytest.mark.parametrize("outcome", ["generated", "partly_failed"])
def test_a_regenerate_retry_makes_the_preview_of_a_server_that_got_none(app, missed, outcome):
    path = "/data/tv/a.mkv"
    statuses = {"plex-1": "published", "jelly-1": missed}
    if outcome == "partly_failed":
        statuses["emby-1"] = "failed"
    rows = [
        {"server_id": sid, "server_name": sid, "server_type": "emby", "status": status, "message": ""}
        for sid, status in statuses.items()
    ]
    runs: list = []

    def fake_run_processing(config, selected_gpus, **kwargs):
        runs.append(config)
        jm = get_job_manager()
        head = _chain_head_id(jm, kwargs["job_id"])
        first = len(runs) == 1
        done = rows if first else [{**row, "status": "published"} for row in rows]
        jm.record_file_result(head, path, outcome if first else "generated", "", "[GPU 0]", servers=done)
        resolution = _all_resolved(1)
        if first and outcome == "partly_failed":
            resolution["failed_paths"] = [path]
        return {"outcome": {"generated": 1}, "webhook_resolution": resolution}

    with _chain_env(app, fake_run_processing):
        jm = get_job_manager()
        job = jm.create_job(library_name="A", config={"source": "sonarr"})
        start_job_async(
            job.id,
            config_overrides={
                "webhook_paths": [path],
                "webhook_retry_count": 3,
                "webhook_retry_delay": 30,
                "force_generate": True,
            },
        )

    assert len(runs) == 2
    assert _regenerates_on_retry(runs[1], path) == frozenset(statuses) - {"plex-1"}


def test_a_retry_queued_by_an_earlier_version_leaves_the_files_it_had_regenerated(app):
    runs: list = []

    def fake_run_processing(config, selected_gpus, **kwargs):
        runs.append(config)
        return {"outcome": {}, "webhook_resolution": _all_resolved(2)}

    with _chain_env(app, fake_run_processing):
        job = get_job_manager().create_job(library_name="A", config={})
        start_job_async(
            job.id,
            config_overrides={
                "webhook_paths": ["/data/a.mkv", "/data/b.mkv"],
                "force_generate": True,
                "regenerated_paths": ["/data/a.mkv"],
            },
        )

    assert [_regenerates_on_retry(runs[0], path) for path in ("/data/a.mkv", "/data/b.mkv")] == [False, True]
