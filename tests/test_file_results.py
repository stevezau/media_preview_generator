"""
Tests for per-file job result tracking.

Covers: JobManager.record_file_result / get_file_results round-trip,
JSONL persistence, retention cleanup, deletion cleanup, the per-job callback,
and the GET /api/jobs/{id}/files API endpoint (filters and paging).
"""

import json
import os
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from media_preview_generator.web.jobs import JobManager
from tests.job_history import keep_history_days


@pytest.fixture
def config_dir(tmp_path):
    """Temporary config directory."""
    return str(tmp_path / "config")


@pytest.fixture
def jm(config_dir):
    return JobManager(config_dir=config_dir)


class TestFileResultRecording:
    """record_file_result writes JSONL and get_file_results reads it back."""

    @pytest.mark.parametrize("retryable", [True, False, None])
    def test_mixed_loudness_failure_keeps_retryability_after_reload(self, config_dir, retryable):
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(kind="loudness")
        server = {"server_id": "plex", "server_name": "Plex", "server_type": "plex", "status": "failed"}
        if retryable is not None:
            server["retryable"] = retryable
        jm.record_file_result(job.id, "/media/mixed.mkv", "failed", servers=[server])
        fresh = JobManager(config_dir=config_dir)
        (row,) = fresh.get_file_results(job.id)
        expected = {"id": "plex", "name": "Plex", "type": "plex", "status": "failed"}
        if retryable:
            expected["retryable"] = True
        assert row["outcome"] == "failed" and row["servers"] == [expected]

    def test_record_and_read_round_trip(self, jm):
        job = jm.create_job(library_name="Test")

        jm.record_file_result(job.id, "/media/video1.mkv", "generated", "", "GPU 1")
        jm.record_file_result(job.id, "/media/video2.mkv", "failed", "FFmpeg exit 183", "GPU 2")
        jm.record_file_result(job.id, "/media/video3.mkv", "skipped_bif_exists", "BIF exists", "")

        results = jm.get_file_results(job.id)
        assert len(results) == 3
        assert results[0]["file"] == "/media/video1.mkv"
        assert results[0]["outcome"] == "generated"
        assert results[0]["worker"] == "GPU 1"
        assert results[1]["outcome"] == "failed"
        assert results[1]["reason"] == "FFmpeg exit 183"
        assert results[2]["outcome"] == "skipped_bif_exists"

    def test_jsonl_file_created(self, jm, config_dir):
        job = jm.create_job(library_name="Test")
        jm.record_file_result(job.id, "/media/a.mkv", "generated")

        path = os.path.join(config_dir, "logs", "job_file_results", f"{job.id}.jsonl")
        assert os.path.isfile(path)
        with open(path) as f:
            lines = [line.strip() for line in f if line.strip()]
        assert len(lines) == 1
        record = json.loads(lines[0])
        assert record["file"] == "/media/a.mkv"
        assert record["outcome"] == "generated"
        assert "ts" in record

    def test_get_file_results_empty_when_no_records(self, jm):
        assert jm.get_file_results("nonexistent") == []

    def test_timestamp_is_a_local_date_and_time(self, config_dir, monkeypatch):
        """``ts`` is the full local date and time, the same stamp a job log line carries: a scan that runs past
        midnight (or for days) must not leave rows whose time alone can't be placed.
        """
        import time

        import media_preview_generator.web.jobs as jobs_mod

        class FixedClock(datetime):
            @classmethod
            def now(cls, tz=None):
                moment = datetime(2026, 9, 24, 23, 59, 59, tzinfo=UTC)
                return moment if tz is not None else moment.astimezone().replace(tzinfo=None)

        try:
            with monkeypatch.context() as patched:
                patched.setenv("TZ", "AEST-10")
                time.tzset()
                jm = JobManager(config_dir=config_dir)
                job = jm.create_job(library_name="Test")
                patched.setattr(JobManager, "_FILE_RESULTS_PER_OUTCOME_CAP", 1)
                with patch.object(jobs_mod, "datetime", FixedClock):
                    jm.record_file_result(job.id, "/media/a.mkv", "generated")
                    jm.record_file_result(job.id, "/media/b.mkv", "generated")
                    jm.add_log(job.id, "INFO - x")
                row, marker = jm.get_file_results(job.id)
                log_line = jm.get_logs(job.id)[0]
        finally:
            time.tzset()

        assert row["ts"] == "2026-09-25 09:59:59"
        assert marker["outcome"] == "truncated:generated"
        assert marker["ts"] == "2026-09-25 09:59:59"
        assert log_line == "[2026-09-25 09:59:59] INFO - x"

    def test_malformed_jsonl_lines_skipped(self, jm):
        """Corrupt lines in the JSONL file are silently skipped."""
        job = jm.create_job(library_name="Test")
        jm.record_file_result(job.id, "/media/good.mkv", "generated")

        path = jm._file_results_path(job.id)
        with open(path, "a") as f:
            f.write("NOT VALID JSON\n")
            f.write("\n")
            f.write('{"file":"/media/also_good.mkv","outcome":"failed","reason":"","worker":"","ts":"00:00:00"}\n')

        results = jm.get_file_results(job.id)
        assert len(results) == 2
        assert results[0]["file"] == "/media/good.mkv"
        assert results[1]["file"] == "/media/also_good.mkv"


class TestFileResultRetention:
    """Retention and cleanup of file result JSONL files."""

    def test_retention_removes_file_results_for_expired_jobs(self, jm):
        job = jm.create_job(library_name="Old Job")
        jm.start_job(job.id)
        jm.record_file_result(job.id, "/media/a.mkv", "generated")
        jm.complete_job(job.id)

        results_path = jm._file_results_path(job.id)
        assert os.path.isfile(results_path)

        old_time = (datetime.now(UTC) - timedelta(days=60)).isoformat()
        jm._jobs[job.id].completed_at = old_time
        jm._persist_job(jm._jobs[job.id])

        with keep_history_days(30):
            jm._enforce_log_retention()

        assert jm.get_job(job.id) is None
        assert not os.path.isfile(results_path)

    def test_delete_job_removes_file_results(self, jm):
        job = jm.create_job(library_name="Test")
        jm.record_file_result(job.id, "/media/a.mkv", "generated")
        jm.complete_job(job.id)

        results_path = jm._file_results_path(job.id)
        assert os.path.isfile(results_path)

        jm.delete_job(job.id)
        assert not os.path.isfile(results_path)

    def test_clear_completed_removes_file_results(self, jm):
        job = jm.create_job(library_name="Test")
        jm.record_file_result(job.id, "/media/a.mkv", "generated")
        jm.complete_job(job.id)

        results_path = jm._file_results_path(job.id)
        assert os.path.isfile(results_path)

        jm.clear_completed_jobs()
        assert not os.path.isfile(results_path)

    def test_orphaned_file_results_cleaned_up(self, jm, config_dir):
        orphan_path = os.path.join(config_dir, "logs", "job_file_results", "orphan-id.jsonl")
        os.makedirs(os.path.dirname(orphan_path), exist_ok=True)
        with open(orphan_path, "w") as f:
            f.write('{"file":"x","outcome":"generated"}\n')

        with keep_history_days(30):
            jm._enforce_log_retention()

        assert not os.path.isfile(orphan_path)


class TestFileResultCallback:
    """set_file_result_callback and _notify_file_result wiring."""

    def test_callback_gets_the_path_outcome_reason_worker_and_servers(self):
        from media_preview_generator.processing.generator import (
            ProcessingResult,
            _notify_file_result,
            failure_scope,
            set_file_result_callback,
        )

        captured = []
        servers = [{"server_id": "plex-default", "server_name": "Plex", "status": "failed"}]

        set_file_result_callback(lambda *args: captured.append(args), job_id="job-1")
        try:
            with failure_scope("job-1"):
                _notify_file_result("/a.mkv", ProcessingResult.GENERATED, "", "GPU 1")
                _notify_file_result("/b.mkv", ProcessingResult.FAILED, "exit 1", "CPU 1", servers=servers)
        finally:
            set_file_result_callback(None, job_id="job-1")

        assert captured == [
            ("/a.mkv", "generated", "", "GPU 1", []),
            ("/b.mkv", "failed", "exit 1", "CPU 1", servers),
        ]

    def test_callback_cleared(self):
        from media_preview_generator.processing.generator import (
            ProcessingResult,
            _notify_file_result,
            failure_scope,
            set_file_result_callback,
        )

        captured = []
        with failure_scope("job-1"):
            set_file_result_callback(lambda *a: captured.append(a), job_id="job-1")
            _notify_file_result("/a.mkv", ProcessingResult.GENERATED, "", "")
            assert len(captured) == 1, "the callback must fire while it is registered"
            set_file_result_callback(None, job_id="job-1")
            _notify_file_result("/b.mkv", ProcessingResult.GENERATED, "", "")
        assert len(captured) == 1

    def test_callback_exception_does_not_propagate(self):
        """A failing callback must not crash the caller — and must have run.

        The callback is wrapped in a MagicMock so ``call_count == 1`` proves it
        ran and its exception was caught, not that the notifier skipped it.
        """
        from unittest.mock import MagicMock

        from media_preview_generator.processing.generator import (
            ProcessingResult,
            _notify_file_result,
            failure_scope,
            set_file_result_callback,
        )

        mock_cb = MagicMock(side_effect=RuntimeError("boom"))
        set_file_result_callback(mock_cb, job_id="job-1")
        try:
            with failure_scope("job-1"):
                _notify_file_result("/a.mkv", ProcessingResult.GENERATED, "", "GPU 1")
        finally:
            set_file_result_callback(None, job_id="job-1")

        assert mock_cb.call_count == 1, (
            f"Callback must be invoked exactly once even though it raises; got call_count={mock_cb.call_count}. "
            f"A regression that silently swallowed the call (skipping callback dispatch) would otherwise pass."
        )


class TestFileResultCallbackConcurrency:
    """Callback registration must be per-job, not a single process-wide global.

    Production incident: one job scanned 128007 items; its file-
    results JSONL only grew for the first 6 seconds (1192 rows), then froze
    — because a concurrent 5-second job started, installed its
    own callback, and then cleared the shared global on its way out. The
    long-running job's remaining ~127k items silently no-op'd on the
    callback for the next 11 minutes. The Files panel was empty for the
    rest of the run, and the retry scan couldn't find the files that were
    missing on disk.
    """

    def test_callback_routed_to_active_failure_scope(self):
        """When two jobs register callbacks under different ``failure_scope``
        blocks, ``_notify_file_result`` must dispatch to the callback
        associated with the *current* thread's scope — not a single
        shared global.
        """
        from media_preview_generator.processing.generator import (
            ProcessingResult,
            _notify_file_result,
            failure_scope,
            set_file_result_callback,
        )

        a_received: list[str] = []
        b_received: list[str] = []

        with failure_scope("job-a"):
            set_file_result_callback(lambda f, *_: a_received.append(f), job_id="job-a")
        with failure_scope("job-b"):
            set_file_result_callback(lambda f, *_: b_received.append(f), job_id="job-b")

        with failure_scope("job-a"):
            _notify_file_result("/a1.mkv", ProcessingResult.GENERATED, "", "")
        with failure_scope("job-b"):
            _notify_file_result("/b1.mkv", ProcessingResult.GENERATED, "", "")
        with failure_scope("job-a"):
            _notify_file_result("/a2.mkv", ProcessingResult.GENERATED, "", "")

        with failure_scope("job-a"):
            set_file_result_callback(None, job_id="job-a")
        with failure_scope("job-b"):
            set_file_result_callback(None, job_id="job-b")

        assert a_received == ["/a1.mkv", "/a2.mkv"]
        assert b_received == ["/b1.mkv"]

    def test_job_b_completion_does_not_silence_job_a_callback(self):
        """If job B enters its scope,
        installs its callback, then clears it on exit, job A's callback
        must still fire for the remainder of job A's run.
        """
        from media_preview_generator.processing.generator import (
            ProcessingResult,
            _notify_file_result,
            failure_scope,
            set_file_result_callback,
        )

        a_received: list[str] = []
        b_received: list[str] = []

        with failure_scope("job-a"):
            set_file_result_callback(lambda f, *_: a_received.append(f), job_id="job-a")
            _notify_file_result("/a_before.mkv", ProcessingResult.GENERATED, "", "")

            with failure_scope("job-b"):
                set_file_result_callback(lambda f, *_: b_received.append(f), job_id="job-b")
                _notify_file_result("/b_only.mkv", ProcessingResult.GENERATED, "", "")
                set_file_result_callback(None, job_id="job-b")

            _notify_file_result("/a_after.mkv", ProcessingResult.GENERATED, "", "")
            set_file_result_callback(None, job_id="job-a")

        assert a_received == ["/a_before.mkv", "/a_after.mkv"], (
            "Job A's callback was silenced after job B cleared the shared global — this is the "
            "clobber bug seen in production. Per-job callback routing must be independent."
        )
        assert b_received == ["/b_only.mkv"]

    def test_concurrent_threads_do_not_clobber_callbacks(self):
        """Two threads whose ``failure_scope`` blocks are open at the same time each reach their own callback."""
        import threading

        from media_preview_generator.processing.generator import (
            ProcessingResult,
            _notify_file_result,
            failure_scope,
            set_file_result_callback,
        )

        received: dict[str, list[str]] = {"job-a": [], "job-b": []}
        for job_id, rows in received.items():
            set_file_result_callback(lambda f, *_, rows=rows: rows.append(f), job_id=job_id)

        # Waits on both sides of the notify, so both scopes stay open until both threads have notified: a scope
        # kept in one shared global would be restored before the other thread ran and hide the mix-up.
        both_open = threading.Barrier(2, timeout=5)

        def _worker(job_id: str):
            with failure_scope(job_id):
                both_open.wait()
                _notify_file_result(f"/{job_id}.mkv", ProcessingResult.GENERATED, "", "")
                both_open.wait()

        threads = [threading.Thread(target=_worker, args=(job_id,)) for job_id in received]
        try:
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
        finally:
            for job_id in received:
                set_file_result_callback(None, job_id=job_id)

        assert received == {"job-a": ["/job-a.mkv"], "job-b": ["/job-b.mkv"]}


class TestFileResultServerAttribution:
    """D8 + D9 — per-file rows carry a `servers` list and a derived reason
    so the user can see which server got the file and why each row landed
    where it did.
    """

    def test_servers_list_is_persisted_slim(self, jm):
        job = jm.create_job(library_name="Test")

        jm.record_file_result(
            job.id,
            "/media/foo.mkv",
            "generated",
            "",
            "GPU 1",
            servers=[
                {
                    "server_id": "plex-default",
                    "server_name": "My Plex",
                    "server_type": "plex",
                    "status": "published",
                    "message": "",
                    "frame_source": "extracted",
                },
                {
                    "server_id": "emby-1",
                    "server_name": "Emby",
                    "server_type": "emby",
                    "status": "published",
                    "frame_source": "cache_hit",
                },
            ],
        )
        results = jm.get_file_results(job.id)
        assert len(results) == 1
        assert results[0]["servers"] == [
            {"id": "plex-default", "name": "My Plex", "type": "plex", "status": "published"},
            # frame_source kept only when it differs from "extracted"
            {"id": "emby-1", "name": "Emby", "type": "emby", "status": "published", "frame_source": "cache_hit"},
        ]

    def test_reason_code_kept_on_server_entry_when_the_row_has_one(self, jm):
        """Intro & Credits waiting rows say *why* (the server hasn't indexed the file); the Files panel reads it."""
        job = jm.create_job(library_name="Intro & Credits: Movies")

        jm.record_file_result(
            job.id,
            "/media/foo.mkv",
            "markers_waiting",
            "intro 0:11–0:37 (chapters)",
            "Intro & Credits",
            servers=[
                {
                    "server_id": "plex-1",
                    "server_name": "Plex",
                    "server_type": "plex",
                    "status": "markers_waiting",
                    "message": "Not in this server's library yet",
                    "reason_code": "not_in_library",
                },
                {
                    "server_id": "jf-1",
                    "server_name": "Jellyfin",
                    "server_type": "jellyfin",
                    "status": "markers_waiting",
                    "message": "versions don't agree yet",
                },
            ],
            server_messages=True,
        )

        assert jm.get_file_results(job.id)[0]["servers"] == [
            {
                "id": "plex-1",
                "name": "Plex",
                "type": "plex",
                "status": "markers_waiting",
                "reason_code": "not_in_library",
                "message": "Not in this server's library yet",
            },
            {
                "id": "jf-1",
                "name": "Jellyfin",
                "type": "jellyfin",
                "status": "markers_waiting",
                "message": "versions don't agree yet",
            },
        ]

    @pytest.mark.parametrize(("flag", "kept"), [(True, True), (False, False), (None, False)])
    def test_verify_later_kept_on_server_entry_so_a_revived_job_still_queues_its_verify(self, jm, flag, kept):
        job = jm.create_job(library_name="Intro & Credits · S01E01.mkv")
        server = {
            "server_id": "jf-1",
            "server_name": "Jellyfin",
            "server_type": "jellyfin",
            "status": "markers_written",
        }
        if flag is not None:
            server["verify_later"] = flag

        jm.record_file_result(job.id, "/media/S01E01.mkv", "markers_published", "", "Intro & Credits", servers=[server])

        expected = {"id": "jf-1", "name": "Jellyfin", "type": "jellyfin", "status": "markers_written"}
        assert jm.get_file_results(job.id)[0]["servers"] == [{**expected, "verify_later": True} if kept else expected]

    def test_server_message_kept_when_the_row_reason_does_not_say_it(self, jm):
        """Each server's own words ("Keeping Plex's credits") reach the Files panel; one matching the reason is
        dropped."""
        job = jm.create_job(library_name="Intro & Credits: TV")

        jm.record_file_result(
            job.id,
            "/media/show/S01E02.mkv",
            "markers_up_to_date",
            "",
            "Intro & Credits",
            servers=[
                {
                    "server_id": "plex-1",
                    "server_name": "Plex",
                    "server_type": "plex",
                    "status": "markers_up_to_date",
                    "message": "Keeping Plex's credits",
                },
                {
                    "server_id": "jf-1",
                    "server_name": "Jellyfin",
                    "server_type": "jellyfin",
                    "status": "markers_written",
                    "message": "2 marker(s)",
                },
            ],
            server_messages=True,
        )

        row = jm.get_file_results(job.id)[0]
        assert row["reason"] == "Keeping Plex's credits"
        assert row["servers"] == [
            {"id": "plex-1", "name": "Plex", "type": "plex", "status": "markers_up_to_date"},
            {
                "id": "jf-1",
                "name": "Jellyfin",
                "type": "jellyfin",
                "status": "markers_written",
                "message": "2 marker(s)",
            },
        ]

    def test_preview_rows_leave_out_each_servers_message(self, jm):
        """A preview's per-server "Published" never matches its "Published to 2 servers" reason; rows stay slim."""
        job = jm.create_job(library_name="Movies")

        jm.record_file_result(
            job.id,
            "/media/foo.mkv",
            "generated",
            "Published to 2 servers",
            "GPU 1",
            servers=[
                {
                    "server_id": "plex-1",
                    "server_name": "Plex",
                    "server_type": "plex",
                    "status": "published",
                    "message": "Published",
                },
                {
                    "server_id": "emby-1",
                    "server_name": "Emby",
                    "server_type": "emby",
                    "status": "skipped",
                    "message": "Already has a preview",
                },
            ],
        )

        assert jm.get_file_results(job.id)[0]["servers"] == [
            {"id": "plex-1", "name": "Plex", "type": "plex", "status": "published"},
            {"id": "emby-1", "name": "Emby", "type": "emby", "status": "skipped"},
        ]

    def test_reason_derived_from_publisher_message_when_blank(self, jm):
        """D8 — when the worker calls _persist with reason='', synthesise from publisher message."""
        job = jm.create_job(library_name="Test")

        jm.record_file_result(
            job.id,
            "/media/foo.mkv",
            "skipped_bif_exists",
            "",  # ← worker passes empty reason for skip
            "GPU 1",
            servers=[
                {
                    "server_id": "plex-default",
                    "server_name": "Plex",
                    "server_type": "plex",
                    "status": "skipped",
                    "message": "BIF already exists at /plex/Media/.../index-sd.bif",
                }
            ],
        )
        r = jm.get_file_results(job.id)[0]
        assert r["reason"] == "BIF already exists at /plex/Media/.../index-sd.bif", (
            "When the caller doesn't pass an explicit reason, the publisher's message field "
            "must surface as the row's reason — otherwise the Files panel shows '(no reason)' "
            "for every skipped row, which was the original D8 user complaint."
        )

    def test_explicit_reason_wins_over_publisher_message(self, jm):
        """An explicit reason from the caller is never overridden."""
        job = jm.create_job(library_name="Test")

        jm.record_file_result(
            job.id,
            "/media/foo.mkv",
            "failed",
            "FFmpeg exit 183 — codec not supported",
            "GPU 1",
            servers=[
                {
                    "server_id": "plex-default",
                    "server_name": "Plex",
                    "status": "failed",
                    "message": "publisher said different thing",
                }
            ],
        )
        r = jm.get_file_results(job.id)[0]
        assert r["reason"] == "FFmpeg exit 183 — codec not supported"

    def test_servers_field_omitted_when_empty(self, jm):
        """No servers list → no servers field in the JSONL (keep records compact)."""
        job = jm.create_job(library_name="Test")

        jm.record_file_result(job.id, "/media/foo.mkv", "generated", "", "GPU 1")
        r = jm.get_file_results(job.id)[0]
        assert "servers" not in r


class TestFileResultBifPath:
    """Surface the absolute BIF path on the file row so the
    Files-panel inspector button can deep-link straight to the BIF
    instead of running Plex's title-search heuristic (which mis-resolves
    episodes whose release-group suffix collides with the SxxExx tag).
    """

    def test_bif_path_extracted_from_first_publisher(self, jm):
        job = jm.create_job(library_name="Test")

        jm.record_file_result(
            job.id,
            "/media/foo.mkv",
            "generated",
            "",
            "GPU 1",
            servers=[
                {
                    "server_id": "plex-default",
                    "server_name": "Plex",
                    "server_type": "plex",
                    "status": "published",
                    "output_paths": [
                        "/plex/Media/localhost/a/bcd.bundle/Contents/Indexes/index-sd.bif",
                    ],
                },
            ],
        )
        r = jm.get_file_results(job.id)[0]
        assert r["bif_path"] == "/plex/Media/localhost/a/bcd.bundle/Contents/Indexes/index-sd.bif"

    def test_bif_path_skips_non_bif_outputs(self, jm):
        """Jellyfin trickplay sheets aren't openable in the BIF viewer —
        the picker must skip past them and pick a .bif."""
        job = jm.create_job(library_name="Test")

        jm.record_file_result(
            job.id,
            "/media/foo.mkv",
            "generated",
            "",
            "GPU 1",
            servers=[
                {
                    "server_id": "jelly-1",
                    "server_name": "Jellyfin",
                    "server_type": "jellyfin",
                    "status": "published",
                    "output_paths": [
                        "/jelly/data/trickplay/abc/320 - 10x10/0.jpg",
                        "/jelly/data/trickplay/abc/320 - 10x10/1.jpg",
                    ],
                },
                {
                    "server_id": "plex-default",
                    "server_name": "Plex",
                    "server_type": "plex",
                    "status": "published",
                    "output_paths": [
                        "/plex/Media/localhost/a/bcd.bundle/Contents/Indexes/index-sd.bif",
                    ],
                },
            ],
        )
        r = jm.get_file_results(job.id)[0]
        assert r["bif_path"] == "/plex/Media/localhost/a/bcd.bundle/Contents/Indexes/index-sd.bif"

    def test_bif_path_omitted_when_no_bif_output(self, jm):
        """A Jellyfin-only publish (no Plex bundle) doesn't get a deep-link
        — the field is omitted so the JS falls back to ?file= search."""
        job = jm.create_job(library_name="Test")

        jm.record_file_result(
            job.id,
            "/media/foo.mkv",
            "generated",
            "",
            "GPU 1",
            servers=[
                {
                    "server_id": "jelly-1",
                    "server_name": "Jellyfin",
                    "server_type": "jellyfin",
                    "status": "published",
                    "output_paths": ["/jelly/data/trickplay/abc/320 - 10x10/0.jpg"],
                },
            ],
        )
        r = jm.get_file_results(job.id)[0]
        assert "bif_path" not in r

    def test_bif_path_omitted_when_publishers_have_no_output_paths(self, jm):
        job = jm.create_job(library_name="Test")

        jm.record_file_result(
            job.id,
            "/media/foo.mkv",
            "failed",
            "FFmpeg crashed",
            "GPU 1",
            servers=[
                {"server_id": "plex-default", "server_name": "Plex", "status": "failed"},
            ],
        )
        r = jm.get_file_results(job.id)[0]
        assert "bif_path" not in r


class TestARowThatCannotBeWritten:
    def test_a_job_is_warned_about_it_once(self, jm, loguru_caplog):
        job = jm.create_job(library_name="Movies")
        with patch("builtins.open", side_effect=OSError(28, "No space left on device")):
            for name in ("a", "b", "c"):
                jm.record_file_result(job.id, f"/media/{name}.mkv", "generated")

        warnings = [r.getMessage() for r in loguru_caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1
        assert "/media/a.mkv" in warnings[0] and "No space left on device" in warnings[0]


class TestFileResultsCap:
    """The 5000-entry per-outcome soft cap protects /config from 100k-item scans
    while keeping rare outcomes (failed, unresolved_vendor, ...) intact even
    when a flood of ``generated`` rows would otherwise crowd them out."""

    def test_writes_truncation_marker_at_cap(self, jm, monkeypatch):
        job = jm.create_job(library_name="Big scan")

        # Tighten the cap so the test runs fast.
        monkeypatch.setattr(JobManager, "_FILE_RESULTS_PER_OUTCOME_CAP", 10)
        for i in range(15):
            jm.record_file_result(job.id, f"/media/v{i}.mkv", "skipped_bif_exists", "", "GPU 1")

        results = jm.get_file_results(job.id)
        # 10 normal records + 1 truncation marker = 11 total. Anything past
        # the per-outcome cap is silently dropped.
        assert len(results) == 11, f"expected 10 records + 1 marker = 11, got {len(results)}"
        assert results[-1]["outcome"] == "truncated:skipped_bif_exists", (
            "the boundary record must be the one-shot per-outcome truncation marker so the UI can "
            "surface 'X of Y shown' for that bucket specifically."
        )
        assert "skipped_bif_exists" in results[-1]["reason"], (
            "the marker's reason must name the truncated outcome so users know which bucket filled."
        )
        assert "10" in results[-1]["reason"], (
            "the marker's reason must include the cap value so users know how many were kept."
        )

    def test_failed_rows_survive_flood_of_generated(self, jm, monkeypatch):
        """The regression that prompted the per-outcome refactor: on a 100k-item
        scan the user filtered the Files panel to "failed" and saw zero rows
        even though the aggregate counter showed failures had occurred. With
        a single shared cap, the first 5000 ``generated`` rows filled the
        JSONL and every later ``failed`` row was dropped. Per-outcome caps
        guarantee that a flood of one outcome can't crowd out another.
        """
        job = jm.create_job(library_name="Huge scan")

        monkeypatch.setattr(JobManager, "_FILE_RESULTS_PER_OUTCOME_CAP", 50)
        # 100 generated rows would have filled the old single-cap of 50
        # and dropped every later row, including the 30 failures below.
        for i in range(100):
            jm.record_file_result(job.id, f"/media/ok-{i}.mkv", "generated", "", "GPU 1")
        for i in range(30):
            jm.record_file_result(job.id, f"/media/bad-{i}.mkv", "failed", "exit 1", "GPU 1")

        # Every failure must be present despite the prior generated flood.
        failed_rows = [r for r in jm.get_file_results(job.id) if r["outcome"] == "failed"]
        assert len(failed_rows) == 30, (
            f"per-outcome cap MUST keep all 30 failures despite a 100-row "
            f"``generated`` flood; got {len(failed_rows)}. This is the exact "
            f"behaviour the Files-panel filter relies on."
        )

        # And the generated bucket capped at 50, with its own marker.
        generated_rows = [r for r in jm.get_file_results(job.id) if r["outcome"] == "generated"]
        assert len(generated_rows) == 50, f"``generated`` should cap at 50 independently; got {len(generated_rows)}"
        all_rows = jm.get_file_results(job.id)
        markers = [r for r in all_rows if r["outcome"].startswith("truncated")]
        assert any(m["outcome"] == "truncated:generated" for m in markers), (
            "must write a per-outcome marker naming which bucket filled"
        )
        assert not any(m["outcome"] == "truncated:failed" for m in markers), (
            "``failed`` did not hit cap, so no marker for it"
        )

    def test_two_outcomes_both_hit_cap_independently(self, jm, monkeypatch):
        """Two noisy outcomes capping in parallel each get their own marker."""
        job = jm.create_job(library_name="Mixed huge scan")

        monkeypatch.setattr(JobManager, "_FILE_RESULTS_PER_OUTCOME_CAP", 10)
        for i in range(15):
            jm.record_file_result(job.id, f"/media/g-{i}.mkv", "generated", "", "")
        for i in range(15):
            jm.record_file_result(job.id, f"/media/s-{i}.mkv", "skipped_bif_exists", "", "")

        all_rows = jm.get_file_results(job.id)
        marker_outcomes = sorted(r["outcome"] for r in all_rows if r["outcome"].startswith("truncated"))
        assert marker_outcomes == ["truncated:generated", "truncated:skipped_bif_exists"], (
            f"expected one marker per capped outcome; got {marker_outcomes}"
        )

    def test_a_capped_row_leaves_the_files_older_row_as_its_latest(self, jm, monkeypatch):
        """Why retries need ``uncapped``: past the cap a file's new row is dropped, so its older row still reads as
        its latest result."""
        job = jm.create_job(library_name="Big scan")
        monkeypatch.setattr(JobManager, "_FILE_RESULTS_PER_OUTCOME_CAP", 3)
        jm.record_file_result(job.id, "/media/late.mkv", "skipped_not_indexed", "not indexed yet", "GPU 1")
        for i in range(5):
            jm.record_file_result(job.id, f"/media/v{i}.mkv", "skipped_bif_exists", "", "GPU 1")

        jm.record_file_result(job.id, "/media/late.mkv", "skipped_bif_exists", "", "GPU 1")

        latest = {r["file"]: r["outcome"] for r in jm.get_file_results(job.id) if r["file"]}
        assert latest["/media/late.mkv"] == "skipped_not_indexed"

    def test_an_uncapped_row_is_written_past_the_cap(self, jm, monkeypatch):
        """One scan: 115,608 previews already existed, so the ``skipped_bif_exists`` rows were capped at 5,000.
        One file wasn't indexed; retries 2 and 3 found its preview done, but their ``skipped_bif_exists`` row was
        dropped by the cap, the stale "not indexed" row stayed the file's latest, and the scan ended Failed. A
        retry's row (``uncapped=True``) must be written whatever the cap, and must not add a second marker.
        """
        job = jm.create_job(library_name="Big scan")
        monkeypatch.setattr(JobManager, "_FILE_RESULTS_PER_OUTCOME_CAP", 3)
        jm.record_file_result(job.id, "/media/late.mkv", "skipped_not_indexed", "not indexed yet", "GPU 1")
        for i in range(5):
            jm.record_file_result(job.id, f"/media/v{i}.mkv", "skipped_bif_exists", "", "GPU 1")

        jm.record_file_result(job.id, "/media/late.mkv", "skipped_bif_exists", "", "GPU 1", uncapped=True)
        jm.record_file_result(job.id, "/media/late.mkv", "skipped_bif_exists", "again", "GPU 1", uncapped=True)

        rows = jm.get_file_results(job.id)
        latest = {r["file"]: (r["outcome"], r["reason"]) for r in rows if r["file"]}
        assert latest["/media/late.mkv"] == ("skipped_bif_exists", "again")
        assert [r["outcome"] for r in rows if not r["file"]] == ["truncated:skipped_bif_exists"]
        assert len(jm.get_file_results(job.id, dedup_by_path=False)) == 1 + 3 + 1 + 2

    @pytest.mark.parametrize("restarted", [False, True], ids=["same-process", "counts-read-back-from-disk"])
    def test_a_cap_reached_by_an_uncapped_row_still_gets_its_one_marker(self, jm, config_dir, monkeypatch, restarted):
        """The bucket is exactly full (no row dropped yet, so no marker) when a retry's uncapped row takes the count
        past the cap. The first row dropped after that still writes the marker, and only that one does."""
        job = jm.create_job(library_name="Big scan")
        monkeypatch.setattr(JobManager, "_FILE_RESULTS_PER_OUTCOME_CAP", 3)
        for i in range(3):
            jm.record_file_result(job.id, f"/media/v{i}.mkv", "skipped_bif_exists", "", "GPU 1")
        jm.record_file_result(job.id, "/media/late.mkv", "skipped_bif_exists", "", "GPU 1", uncapped=True)
        assert not any(r["outcome"].startswith("truncated") for r in jm.get_file_results(job.id))

        jm.record_file_result(job.id, "/media/dropped1.mkv", "skipped_bif_exists", "", "GPU 1")
        if restarted:
            jm = JobManager(config_dir=config_dir)
        jm.record_file_result(job.id, "/media/dropped2.mkv", "skipped_bif_exists", "", "GPU 1")

        rows = jm.get_file_results(job.id, dedup_by_path=False)
        assert [r["outcome"] for r in rows if not r["file"]] == ["truncated:skipped_bif_exists"]
        assert [r["file"] for r in rows if r["file"]] == [*(f"/media/v{i}.mkv" for i in range(3)), "/media/late.mkv"]

    def test_small_job_writes_no_truncation_marker(self, jm):
        """Jobs that stay under cap on every outcome must not write any marker."""
        job = jm.create_job(library_name="Small scan")

        for i in range(10):
            jm.record_file_result(job.id, f"/media/v{i}.mkv", "generated", "", "")
        for i in range(3):
            jm.record_file_result(job.id, f"/media/x{i}.mkv", "failed", "x", "")

        rows = jm.get_file_results(job.id)
        assert len(rows) == 13
        assert not any(r["outcome"].startswith("truncated") for r in rows)

    def test_rows_written_before_a_restart_count_towards_their_own_outcomes_cap(self, config_dir, monkeypatch):
        monkeypatch.setattr(JobManager, "_FILE_RESULTS_PER_OUTCOME_CAP", 3)
        before = JobManager(config_dir=config_dir)
        job = before.create_job(library_name="Pre-existing")
        for i in range(2):
            before.record_file_result(job.id, f"/old-g{i}.mkv", "generated")
            before.record_file_result(job.id, f"/old-f{i}.mkv", "failed")

        after = JobManager(config_dir=config_dir)
        after.record_file_result(job.id, "/g2.mkv", "generated")
        after.record_file_result(job.id, "/g3.mkv", "generated")
        after.record_file_result(job.id, "/f2.mkv", "failed")

        rows = after.get_file_results(job.id)
        assert [r["file"] for r in rows if r["file"]][4:] == ["/g2.mkv", "/f2.mkv"]
        assert [r["outcome"] for r in rows if not r["file"]] == ["truncated:generated"]

    def test_rows_that_cannot_be_written_are_one_warning_per_job(self, jm, loguru_caplog):
        jobs = [jm.create_job(library_name=name) for name in ("A", "B")]
        for job in jobs:
            os.makedirs(jm._file_results_path(job.id))  # a folder where the file goes: every append fails

        for job in jobs:
            for name in ("one", "two"):
                jm.record_file_result(job.id, f"/media/{name}.mkv", "generated")

        warnings = [r.getMessage() for r in loguru_caplog.records if r.levelname == "WARNING"]
        assert [job.id for line in warnings for job in jobs if job.id in line] == [job.id for job in jobs], warnings


class TestFileResultsAPI:
    """GET /api/jobs/{id}/files API endpoint."""

    def test_file_results_endpoint(self, client, auth_headers):
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        job = jm.create_job(library_name="API Test")
        jm.record_file_result(job.id, "/media/a.mkv", "generated", "", "GPU 1")
        jm.record_file_result(job.id, "/media/b.mkv", "failed", "exit 1", "CPU 1")
        jm.set_job_outcome(job.id, {"generated": 1, "failed": 1})

        resp = client.get(f"/api/jobs/{job.id}/files", headers=auth_headers)
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["count"] == 2
        assert data["total"] == 2
        assert len(data["files"]) == 2
        assert data["processed_total"] == 2
        assert data["list_truncated"] is False

    def test_file_results_outcome_filter(self, client, auth_headers):
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        job = jm.create_job(library_name="API Test")
        jm.record_file_result(job.id, "/media/a.mkv", "generated")
        jm.record_file_result(job.id, "/media/b.mkv", "failed", "exit 1")
        jm.record_file_result(job.id, "/media/c.mkv", "failed", "exit 2")
        jm.set_job_outcome(job.id, {"generated": 1, "failed": 2})

        resp = client.get(f"/api/jobs/{job.id}/files?outcome=failed", headers=auth_headers)
        data = resp.get_json()
        assert data["count"] == 2
        assert data["total"] == 3
        assert all(f["outcome"] == "failed" for f in data["files"])
        # processed_total survives the outcome filter — it reflects the
        # whole job, not the currently-visible page.
        assert data["processed_total"] == 3
        assert data["list_truncated"] is False

    def test_file_results_reports_truncation_when_marker_present(self, client, auth_headers, monkeypatch):
        """When the JSONL hits the per-job cap the endpoint flags it and
        reports the real processed total from job.progress.outcome, so the
        UI can render "Showing 1–N of N files in list (M items processed —
        list truncated for performance)" instead of misleading "of N".
        """
        from media_preview_generator.web.jobs import JobManager, get_job_manager

        jm = get_job_manager()
        # Shrink the cap to exercise the truncation path fast. The sentinel
        # marker is written exactly once on the 4th call; the 5th is dropped.
        monkeypatch.setattr(JobManager, "_FILE_RESULTS_PER_OUTCOME_CAP", 3)
        job = jm.create_job(library_name="Truncated Test")
        for i in range(5):
            jm.record_file_result(job.id, f"/media/{i}.mkv", "generated")
        # Real aggregate counter stays correct past the file-list cap —
        # this is what processed_total should surface.
        jm.set_job_outcome(job.id, {"generated": 117_981})

        resp = client.get(f"/api/jobs/{job.id}/files", headers=auth_headers)
        assert resp.status_code == 200
        data = resp.get_json()
        # The truncation marker in the JSONL is not a file, so only the 3 capped rows are counted.
        assert data["total"] == 3
        assert data["list_truncated"] is True
        assert data["truncated_outcomes"] == ["generated"]
        assert data["processed_total"] == 117_981
        # Sanity: processed scope must exceed the (capped) list length, or
        # the wording "list truncated for performance" would be a lie.
        assert data["processed_total"] > data["total"]

    def test_file_results_search_filter(self, client, auth_headers):
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        job = jm.create_job(library_name="API Test")
        jm.record_file_result(job.id, "/media/NBA/game1.mkv", "generated")
        jm.record_file_result(job.id, "/media/UFC/fight1.mkv", "generated")

        resp = client.get(f"/api/jobs/{job.id}/files?search=NBA", headers=auth_headers)
        data = resp.get_json()
        assert data["count"] == 1
        assert "NBA" in data["files"][0]["file"]

    @pytest.mark.parametrize(
        ("query", "expected"),
        [
            ("search=movieb", ["/media/MovieB.mkv"]),
            ("outcome=failed&search=show", ["/media/ShowD.mkv"]),
            # MovieC failed and then succeeded: only its latest row counts.
            ("outcome=failed", ["/media/MovieB.mkv", "/media/ShowD.mkv"]),
        ],
        ids=["search-ignores-case", "outcome-and-search", "a-replaced-failure-is-not-listed"],
    )
    def test_file_results_filters(self, client, auth_headers, query, expected):
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        job = jm.create_job(library_name="API Test")
        jm.record_file_result(job.id, "/media/MovieB.mkv", "failed", "exit 1")
        jm.record_file_result(job.id, "/media/MovieC.mkv", "failed", "exit 1")
        jm.record_file_result(job.id, "/media/ShowC.mkv", "generated")
        jm.record_file_result(job.id, "/media/ShowD.mkv", "failed", "exit 183")
        jm.record_file_result(job.id, "/media/MovieC.mkv", "generated")

        resp = client.get(f"/api/jobs/{job.id}/files?{query}", headers=auth_headers)

        assert [row["file"] for row in resp.get_json()["files"]] == expected

    @pytest.mark.parametrize(
        ("query", "page", "total_pages", "filtered_count", "files"),
        [
            ("per_page=2", 1, 3, 5, ["/0.mkv", "/1.mkv"]),
            ("per_page=2&page=3", 3, 3, 5, ["/4.mkv"]),
            ("per_page=2&page=99", 3, 3, 5, ["/4.mkv"]),
            ("per_page=2&page=2&outcome=failed", 2, 2, 3, ["/4.mkv"]),
        ],
        ids=["first-page", "last-page", "past-the-end", "filtered-then-paged"],
    )
    def test_file_results_paging(self, client, auth_headers, query, page, total_pages, filtered_count, files):
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        job = jm.create_job(library_name="Paged")
        for i, outcome in enumerate(["failed", "generated", "failed", "generated", "failed"]):
            jm.record_file_result(job.id, f"/{i}.mkv", outcome)

        data = client.get(f"/api/jobs/{job.id}/files?{query}", headers=auth_headers).get_json()

        assert [row["file"] for row in data["files"]] == files
        assert (data["page"], data["total_pages"], data["filtered_count"]) == (page, total_pages, filtered_count)
        assert data["count"] == len(files)

    def test_file_results_404_for_missing_job(self, client, auth_headers):
        resp = client.get("/api/jobs/nonexistent/files", headers=auth_headers)
        assert resp.status_code == 404
