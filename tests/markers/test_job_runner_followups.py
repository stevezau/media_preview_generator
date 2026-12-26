"""Jobs that follow another: retry chains, their names, server rechecks, replaced files and how a job ends."""

import json
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.markers import job_runner
from media_preview_generator.markers.decide_model import DecisionStatus, TypeDecision
from media_preview_generator.markers.models import FileIdentity, Marker, MarkerType, Source
from media_preview_generator.markers.store import MarkerStore
from media_preview_generator.processing.types import ProcessableItem
from media_preview_generator.servers.base import ServerType
from tests.markers.fakes import (
    NOT_IN_LIBRARY_ROW,
    FakeRegistry,
    job_item,
    report_rows,
    server_config,
    server_row,
    while_files_run,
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
        with patch.object(job_runner, "build_items", return_value=([job_item("/m/a.mkv")], [], {})):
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
        chain_env.rows.append(("/m/a.mkv", "markers_published", [server_row("markers_written", "2 marker(s)")]))
        chain_env.rows.append(("/m/b.mkv", "markers_waiting", [NOT_IN_LIBRARY_ROW]))
        chain_env.rows.append(("/m/c.mkv", "markers_waiting", [NOT_IN_LIBRARY_ROW]))
        env.job.config = {**env.job.config, "file_paths": ["/m/a.mkv", "/m/b.mkv", "/m/c.mkv"]}
        items = [job_item("/m/a.mkv"), job_item("/m/b.mkv"), job_item("/m/c.mkv")]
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
        chain_env.rows.append(("/m/a.mkv", "markers_published", [server_row("markers_written", "2 marker(s)")]))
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
        chain_env.rows.append(("/m/a.mkv", "markers_published", [server_row("markers_written", "2 marker(s)")]))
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
            servers=[server_row("markers_written", "2 marker(s)")],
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
        chain_env.rows.append(("/m/a.mkv", "markers_published", [server_row("markers_written", "2 marker(s)")]))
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
        monkeypatch.setattr(job_runner, "build_multi_server_registry", lambda: registry)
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

        while_files_run(env, monkeypatch, report)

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
        with patch.object(job_runner, "build_items", return_value=([job_item(p) for p in paths], [], verify_env.sent)):
            job_runner.run_intro_credits_job("j1")

    WRITTEN_LATER = server_row("markers_written", "2 marker(s)", verify_later=True)
    UP_TO_DATE_LATER = server_row("markers_up_to_date", "Up to date", sid="plex-1", verify_later=True)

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
        verify_env.results.append(("/m/a.mkv", "markers_published", [server_row("markers_written", "2 marker(s)")]))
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
        report_rows(env, monkeypatch, [(path, "markers_up_to_date", rows) for path, rows in results])
        items = [job_item(p) for p, _rows in results]
        with patch.object(job_runner, "build_items", return_value=(items, ["Couldn't list X"], {})):
            job_runner.run_intro_credits_job("j1")
        env.jm.complete_job.assert_called_once_with(
            "j1",
            warning="Couldn't list X | Couldn't check what 1 file(s) show on Home Jellyfin | "
            "Couldn't check what 2 file(s) show on Home Plex",
        )


class TestBudgetExhaustedCompletionWarning:
    """The job's completion warning includes ``pipeline_log.budget_exhausted_warnings(ctx)``."""

    _TIDB_WARNING = (
        "TheIntroDB's daily lookup limit was reached: 39 files were checked without it. "
        "Run an Intro & Credits job again after it resets at 2026-12-11 14:32 UTC, or let its schedule do it (or add "
        "a TheIntroDB API key for a higher limit)."
    )

    def test_the_jobs_warning_includes_it(self, env, monkeypatch):
        monkeypatch.setattr(job_runner, "budget_exhausted_warnings", lambda ctx: [self._TIDB_WARNING])
        with patch.object(job_runner, "build_items", return_value=([job_item()], [], {})):
            job_runner.run_intro_credits_job("j1")
        env.jm.complete_job.assert_called_once_with("j1", warning=self._TIDB_WARNING)

    def test_it_is_joined_after_build_items_warnings(self, env, monkeypatch):
        monkeypatch.setattr(job_runner, "budget_exhausted_warnings", lambda ctx: [self._TIDB_WARNING])
        with patch.object(job_runner, "build_items", return_value=([job_item()], ["Couldn't list X"], {})):
            job_runner.run_intro_credits_job("j1")
        env.jm.complete_job.assert_called_once_with("j1", warning=f"Couldn't list X | {self._TIDB_WARNING}")

    def test_no_warning_when_nothing_ran_out(self, env, monkeypatch):
        monkeypatch.setattr(job_runner, "budget_exhausted_warnings", lambda ctx: [])
        with patch.object(job_runner, "build_items", return_value=([job_item()], [], {})):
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
        with patch.object(job_runner, "build_items", return_value=([job_item()], [], {})):
            job_runner.run_intro_credits_job("j1")
        env.ctx.summary_lines.assert_called_once_with({"markers_published": 1})
        assert order[-2:] == [("j1", f"INFO - {line}") for line in self.LINES] + [("j1", "completed")]

    def test_lines_that_cant_be_made_leave_the_job_completed(self, env):
        env.ctx.summary_lines.side_effect = RuntimeError("boom")
        with patch.object(job_runner, "build_items", return_value=([job_item()], [], {})):
            job_runner.run_intro_credits_job("j1")
        env.jm.complete_job.assert_called_once_with("j1", warning=None)


class TestShareStep:
    """The job ends by sending what is due to TheIntroDB; its warnings reach the job's completion."""

    WARNING = "Couldn't share with TheIntroDB: it refused your key."

    def _run(self, env, send):
        with (
            patch.object(job_runner.share, "send_ready", send),
            patch.object(job_runner, "build_items", return_value=([job_item()], [], {})),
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
        item = job_item(str(tmp_path / "a.mkv"))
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
