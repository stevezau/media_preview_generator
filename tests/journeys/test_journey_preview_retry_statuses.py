"""Which server rows of a file make a preview job retry it."""

# ruff: noqa: F811 - imported fixtures

from __future__ import annotations

from types import SimpleNamespace

import pytest

from media_preview_generator.jobs.run_result import RunResult
from media_preview_generator.jobs.start import start_job_async
from media_preview_generator.jobs.worker import resolve_per_item_regenerate
from media_preview_generator.web.job_models import JobStatus
from media_preview_generator.web.jobs import get_job_manager
from tests.journeys.start_job_helpers import (  # noqa: F401 - fixtures
    _all_resolved,
    _chain_env,
    _instant_retry_countdown,
    _plex_row,
    _retry_children_of,
    app,
)

pytestmark = pytest.mark.journey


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
            return RunResult(outcome={"generated": 1}, webhook_resolution=_all_resolved(1))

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
            return RunResult(outcome={"generated": 1}, webhook_resolution=_all_resolved(1))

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
            return RunResult(outcome={"generated": 1}, webhook_resolution=_all_resolved(1))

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
            return RunResult(outcome={"generated": 1}, webhook_resolution=resolution)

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
            return RunResult(outcome={"generated": 1}, webhook_resolution=_all_resolved(1))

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
            return RunResult(
                outcome={"skipped_source_gone": 1, "generated": 0, "failed": 0}, webhook_resolution=_all_resolved(1)
            )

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
