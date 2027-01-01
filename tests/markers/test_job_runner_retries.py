"""The delayed retry for files a server hasn't indexed yet: what it takes and how it waits."""

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import pytest

from media_preview_generator.jobs import lifecycle
from media_preview_generator.jobs.checkpoints import item_descriptor, write_checkpoint
from media_preview_generator.markers import job_runner
from media_preview_generator.markers.job_results import NOT_DECIDED_OUTCOMES, CountedFile, job_verdict
from media_preview_generator.servers.base import Library, ServerConfig, ServerType
from tests.markers.fakes import (
    NOT_IN_LIBRARY_ROW,
    FakeRegistry,
    job_item,
    list_marker_files,
    server_row,
    while_files_run,
)
from tests.markers.job_runner_helpers import PLEX_DB_BUSY_ROW, PLEX_DB_NODE_AWAY_ROW, PLEX_PASS_UNKNOWN_ROW


class TestLibraryRetry:
    """Files a server hasn't indexed yet get a delayed retry job."""

    @pytest.fixture
    def retry_env(self, env, follow_ups):
        env.job.library_name = "Rick and Morty S01 · 2 files"
        env.job.config = {"libraries": [], "file_paths": ["/data/tv/a.mkv"], "source": "sonarr"}
        return follow_ups

    def _run(self, paths=("/m/a.mkv", "/m/b.mkv"), listing=None):
        from media_preview_generator.markers import reconcile

        items = [job_item(p) for p in paths]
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
            ("/m/a.mkv", "markers_waiting", [NOT_IN_LIBRARY_ROW, server_row("markers_waiting", "x", sid="plex-1")]),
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

    def test_retry_carries_the_jobs_priority_at_the_end(self, env, retry_env, monkeypatch):
        def report(record):
            record("/m/a.mkv", "markers_waiting", "", "Lookup", servers=[NOT_IN_LIBRARY_ROW])
            env.job.priority = 1

        while_files_run(env, monkeypatch, report)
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
            ("markers_waiting", server_row("markers_written", "2 marker(s)", sid="plex-1")),
            ("markers_none", server_row("markers_none", "No markers found", sid="plex-1")),
            ("failed", server_row("failed", "boom", sid="plex-1")),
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
            [server_row("markers_waiting", "Waiting for this item's other versions to agree on: intro")],
            [server_row("markers_written", "Not in this server's library yet", reason_code="not_in_library")],
            [server_row("markers_waiting", "Not in this server's library yet")],  # the code decides, not the wording
            [server_row("markers_waiting", "Plugin not installed", reason_code="plugin_missing")],
            [
                server_row(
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
            ("/m/c.mkv", "markers_published", [server_row("markers_written", "2 marker(s)")]),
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
            ([PLEX_DB_NODE_AWAY_ROW], "not written through the Plex database node yet"),
        ],
        ids=["not-indexed", "plex-pass-unknown", "both", "node-away"],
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

    @pytest.mark.parametrize(
        ("outcome", "counted"),
        [("markers_left_to_job", False), ("markers_skipped", True)],
        ids=["left-to-a-paused-job", "skipped"],
    )
    def test_check_servers_counts_only_a_file_that_ran_as_checked(self, env, retry_env, outcome, counted):
        from media_preview_generator.markers import reconcile

        env.job.config = {"reconcile": True, "source": "reconcile"}
        env.job.library_name = reconcile.RECONCILE_JOB_NAME
        retry_env.results.append(("/m/a.mkv", outcome, []))
        listing = MagicMock(spec=reconcile.CheckServersListing, items=[job_item("/m/a.mkv")], warnings=[])
        listing.confirmed_gone_items.return_value = set()
        self._run(listing=listing)
        assert listing.count_checked.call_args_list == ([call(env.ctx.store, "/m/a.mkv")] if counted else [])
        retry_env.create.assert_not_called()

    @pytest.mark.parametrize(
        ("saved_reason", "words"),
        [("file_busy", "not released by another job"), ("a_reason_nobody_knows", "not ready")],
        ids=["saved-by-an-earlier-version", "unknown"],
    )
    @pytest.mark.parametrize("forced", [False, True], ids=["unforced", "forced"])
    def test_a_parked_job_that_saved_the_reason_resumes_and_retries_its_file(
        self, env, retry_env, saved_reason, words, forced
    ):
        env.job.config = {
            "source": "sonarr",
            "file_paths": ["/m/a.mkv", "/m/b.mkv"],
            **({"force": True} if forced else {}),
            "parked_checkpoint": write_checkpoint(
                env.jm.config_dir,
                "j1",
                {
                    "items": [item_descriptor(job_item("/m/b.mkv"))],
                    "state": {"successful": 0, "failed": 0, "outcome_counts": {"markers_waiting": 1}},
                },
                bookkeeping={
                    "waiting": {saved_reason: ["/m/a.mkv"]},
                    "ended_as": {"/m/a.mkv": "markers_waiting"},
                    "sender_paths": {},
                    "warnings": [],
                },
            ),
        }
        self._run(["/m/b.mkv"])
        kwargs = retry_env.create.call_args.kwargs
        assert kwargs["file_paths"] == ["/m/a.mkv"]
        # A forced run never reached a file another job was running, so its retry is forced.
        assert kwargs.get("force", False) is (forced and saved_reason == "file_busy")
        logs = [c.args[1] for c in env.jm.add_log.call_args_list]
        assert f"INFO - 1 file(s) {words} yet; retry 1 of 3 in 60s (job retry-1)" in logs, logs
        assert not [c for c in env.jm.complete_job.call_args_list if c.kwargs.get("error")]

    def test_a_saved_busy_file_was_never_counted_under_a_source(self):
        store = MagicMock()
        counted = job_runner._counted_files({"file_busy": {"/m/a.mkv"}}, {"/m/a.mkv": "markers_waiting"}, store)
        assert counted == {"/m/a.mkv": CountedFile("markers_waiting", {})}
        store.get_file.assert_not_called()

    @pytest.mark.parametrize(
        ("outcome", "failed", "text"),
        [
            ({"markers_left_to_job": 1}, False, None),
            ({"markers_left_to_job": 5, "failed": 1}, True, "1 file(s) failed. See the Files panel."),
            (
                {"markers_left_to_job": 5, "skipped_file_not_found": 1},
                True,
                "1 file(s) weren't found on disk. See each file's reason in the Files panel.",
            ),
            (
                {"markers_left_to_job": 5, "failed": 1, "skipped_file_not_found": 2},
                True,
                "3 file(s) failed or weren't found on disk. See the Files panel.",
            ),
        ],
        ids=["alone", "beside-a-failed-file", "beside-a-missing-file", "beside-both"],
    )
    def test_a_file_left_to_a_paused_job_is_not_counted_as_done(self, outcome, failed, text):
        verdict = job_verdict(outcome, [])
        assert verdict == (0, failed, text)
        assert "markers_left_to_job" in NOT_DECIDED_OUTCOMES

    def test_stable_reason_code_is_recognised_whatever_the_message(self, env, retry_env):
        retry_env.results.append(
            (
                "/m/a.mkv",
                "markers_waiting",
                [server_row("markers_waiting", "Jellyfin hasn't scanned it", reason_code="not_in_library")],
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
        listing = MagicMock(spec=reconcile.CheckServersListing, items=[job_item("/m/a.mkv")], warnings=[])
        listing.confirmed_gone_items.return_value = set()
        self._run(listing=listing)
        kwargs = retry_env.create.call_args.kwargs
        assert (kwargs["file_paths"], kwargs["source"], kwargs["retry_delay_s"]) == (["/m/a.mkv"], "reconcile", 60)
        logs = [c.args[1] for c in env.jm.add_log.call_args_list]
        # Only the busy write: a server that hasn't indexed the file is left to the next Check servers run.
        assert "INFO - 1 file(s) not written to Plex's busy database yet; retry 1 of 3 in 60s (job retry-1)" in logs

    def test_check_servers_retries_a_file_that_wasn_t_written_this_time(self, env, retry_env):
        # Like a busy write: nothing is wrong with the file, and Check servers' next run is a day away.
        from media_preview_generator.markers import reconcile

        env.job.config = {"reconcile": True, "source": "reconcile"}
        env.job.library_name = reconcile.RECONCILE_JOB_NAME
        retry_env.results.append(("/m/a.mkv", "markers_waiting", [PLEX_DB_NODE_AWAY_ROW]))
        listing = MagicMock(spec=reconcile.CheckServersListing, items=[job_item("/m/a.mkv")], warnings=[])
        listing.confirmed_gone_items.return_value = set()
        self._run(listing=listing)
        assert retry_env.create.call_args.kwargs["file_paths"] == ["/m/a.mkv"]
        logs = [c.args[1] for c in env.jm.add_log.call_args_list]
        reason = "not written through the Plex database node"
        assert f"INFO - 1 file(s) {reason} yet; retry 1 of 3 in 60s (job retry-1)" in logs

    @pytest.mark.parametrize("row", [NOT_IN_LIBRARY_ROW, PLEX_PASS_UNKNOWN_ROW], ids=["not-in-library", "plex-pass"])
    def test_check_servers_queues_no_retry_and_hands_the_rows_to_the_listing(self, env, retry_env, row):
        # A retry chain on every run would pile up; a later Check servers run lists the file again instead.
        from media_preview_generator.markers import reconcile

        env.job.config = {"reconcile": True, "source": "reconcile"}
        retry_env.results.append(("/m/a.mkv", "markers_waiting", [row]))
        listing = MagicMock(spec=reconcile.CheckServersListing, items=[job_item("/m/a.mkv")], warnings=[])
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
        listing = reconcile.CheckServersListing([job_item("/m/a.mkv")], [], {"/m/a.mkv": frozenset({("jf-1", "x")})})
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
        replaced_row = server_row("markers_written", "2 marker(s)", verify_later=True)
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
        monkeypatch.setattr(job_runner, "build_multi_server_registry", lambda: reg)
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
        items, _warnings, _sent = list_marker_files(retry_config, registry=disks.registry)
        assert [(i.canonical_path, i.item_id_by_server) for i in items] == [(str(landed), hints)]

    def test_files_from_a_library_listing_are_retried_by_their_local_path(self, env, disks):
        local = self._local(disks, "disk2")
        env.job.config = {"libraries": [], "file_paths": [], "source": "schedule"}

        disks.results.append((local, "markers_waiting", [NOT_IN_LIBRARY_ROW]))
        with patch.object(job_runner, "build_items", return_value=([job_item(local)], [], {})):
            job_runner.run_intro_credits_job("j1")

        assert disks.create.call_args.kwargs["file_paths"] == [local]
        assert disks.create.call_args.kwargs["item_id_hints"] is None

    def test_build_items_maps_each_local_path_to_the_path_it_was_sent_as(self, disks):
        (disks.tmp / "other.mkv").write_bytes(b"x")
        local_pick = str(disks.tmp / "other.mkv")

        items, _warnings, sent = list_marker_files({"file_paths": [self.RAW, local_pick]}, registry=disks.registry)

        assert sent == {self._local(disks, "disk1"): self.RAW, local_pick: local_pick}
        assert sorted(i.canonical_path for i in items) == sorted(sent)
        _items, _warnings, listed = list_marker_files({}, registry=disks.registry)
        assert listed == {}


class TestRetryWait:
    """A retry job waits out its delay before the gate: no slot, cancellable."""

    def _clock(self, monkeypatch, start):
        now = {"t": start}
        monkeypatch.setattr(lifecycle, "_utcnow", lambda: now["t"])
        return now

    @pytest.mark.parametrize(
        ("kind", "waiting_for"),
        [
            ({"retry_attempt": 2}, "Waiting to try these files again."),
            (
                {"verify": True},
                "Servers often rescan a replaced file after its markers are sent.",
            ),
            ({}, "Giving the servers time to add these files."),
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
        monkeypatch.setattr(lifecycle, "time", SimpleNamespace(sleep=fake_sleep))
        with patch.object(job_runner, "build_items", return_value=([job_item()], [], {})):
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
        with patch.object(job_runner, "build_items", return_value=([job_item()], [], {})):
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
        monkeypatch.setattr(lifecycle, "time", SimpleNamespace(sleep=fake_sleep))
        with patch.object(job_runner, "build_items", return_value=([job_item()], [], {})):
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
        monkeypatch.setattr(lifecycle, "time", SimpleNamespace(sleep=fake_sleep))
        with patch.object(job_runner, "build_items", return_value=([job_item()], [], {})):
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
        monkeypatch.setattr(lifecycle, "time", SimpleNamespace(sleep=fake_sleep))
        with patch.object(job_runner, "build_items", return_value=([job_item()], [], {})):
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
        monkeypatch.setattr(lifecycle, "time", SimpleNamespace(sleep=fake_sleep))
        with patch.object(job_runner, "build_items", return_value=([job_item()], [], {})):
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
        monkeypatch.setattr(lifecycle, "time", SimpleNamespace(sleep=fake_sleep))
        job_runner.run_intro_credits_job("j1")
        env.jm.cancel_job.assert_called_once_with("j1")
        env.gate.acquire.assert_not_called()
        env.dispatcher.submit_items.assert_not_called()
