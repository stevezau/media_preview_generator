"""A preview retry chain to its end: what each retry runs and how the job finishes."""

# ruff: noqa: F811 - imported fixtures

from __future__ import annotations

from unittest.mock import patch

import pytest

from media_preview_generator.jobs.run_result import RunResult
from media_preview_generator.jobs.start import start_job_async
from media_preview_generator.web.job_models import JobStatus
from media_preview_generator.web.jobs import JobManager, get_job_manager
from tests.journeys.start_job_helpers import (  # noqa: F401 - fixtures
    LIBRARY,
    _all_resolved,
    _chain_ends,
    _chain_env,
    _chain_head_id,
    _failing_dispatch,
    _instant_retry_countdown,
    _plex_row,
    _retries_of,
    app,
    no_retry_wait,
    owned_movies,
)

pytestmark = pytest.mark.journey


class TestFilesNotFoundBesideSuccesses:
    """One nightly scan: 0 generated, 115,831 already existed, 6 not found, 2 failed. It ended red "Failed …
    check path mapping configuration", though working path mappings had found 115,831 files."""

    def test_scan_with_a_few_files_not_found_ends_amber_with_a_plain_message(self, app, tmp_path):
        def fake_run_processing(config, selected_gpus, **kwargs):
            get_job_manager().record_file_result(
                kwargs["job_id"], "/data/tv/Gone/S01E01.mkv", "skipped_file_not_found", "file gone", "Library scan"
            )
            return RunResult(outcome={"skipped_bif_exists": 115831, "skipped_file_not_found": 6, "failed": 2})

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
            return RunResult(outcome={"skipped_file_not_found": 6})

        with _chain_env(app, fake_run_processing, backoff=False):
            jm = get_job_manager()
            job = jm.create_job(library_name="TV Shows", config={})
            start_job_async(job.id, config_overrides=None)
            finished = jm.get_job(job.id)

        assert finished.status is JobStatus.FAILED
        assert finished.error == "6 of 6 item(s) weren't found on disk. See each file's reason in the Files panel"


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
                return RunResult(
                    outcome={"skipped_bif_exists": 1, "skipped_file_not_found": 1},
                    webhook_resolution=resolution(["done", "missing"]),
                )
            jm.record_file_result(head_id, canonical["missing"], "generated", "", "[GPU 0]")
            return RunResult(outcome={"generated": 1}, webhook_resolution=resolution(["missing"]))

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
                return RunResult(
                    outcome={"skipped_bif_exists": 1, "skipped_file_not_found": 1, "skipped_not_indexed": 1}
                )
            jm.record_file_result(
                head_id, late, "skipped_bif_exists", "", "Checking", servers=_plex_row("skipped_output_exists")
            )
            return RunResult(outcome={"skipped_bif_exists": 1}, webhook_resolution=_all_resolved(1, {late: late}))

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
            return RunResult(outcome=outcome, webhook_resolution=_all_resolved(len(rows)))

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
        from media_preview_generator.processing.failures import ProcessingResult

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
                return RunResult(outcome={"skipped_bif_exists": 4, "skipped_not_indexed": 1})
            notify_file_result(
                late, ProcessingResult.SKIPPED_BIF_EXISTS, "", "Checking", servers=_plex_row("skipped_output_exists")
            )
            return RunResult(outcome={"skipped_bif_exists": 1}, webhook_resolution=_all_resolved(1, {late: late}))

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
        from media_preview_generator.processing.failures import ProcessingResult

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
                return RunResult(
                    outcome={
                        "skipped_bif_exists": 1,
                        "failed": failed,
                        "skipped_file_not_found": not_found,
                        "skipped_not_indexed": 1,
                    }
                )
            notify_file_result(
                late, ProcessingResult.SKIPPED_BIF_EXISTS, "", "Checking", servers=_plex_row("skipped_output_exists")
            )
            return RunResult(outcome={"skipped_bif_exists": 1}, webhook_resolution=_all_resolved(1, {late: late}))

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
