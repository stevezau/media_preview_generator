"""Intro & Credits jobs after a restart: what is checked again and what is left over."""

import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import pytest

from media_preview_generator.job_kinds import JOB_KIND_INTRO_CREDITS, JOB_KIND_PREVIEWS
from media_preview_generator.jobs import admission, lifecycle, preview_job
from media_preview_generator.jobs import start as preview_runner
from media_preview_generator.jobs.checkpoints import item_descriptor, write_checkpoint
from media_preview_generator.marker_types import FileIdentity, Marker, MarkerType, Source
from media_preview_generator.markers import job_runner
from media_preview_generator.markers.credits.detector_due import CREDITS_TEXT_VERSION
from media_preview_generator.markers.decide_model import DecisionStatus, TypeDecision
from media_preview_generator.markers.finished_files import FinishedFiles
from media_preview_generator.markers.outcomes import FileOutcome
from media_preview_generator.markers.settings import load_global
from media_preview_generator.markers.source_counts import DecidedByTally
from media_preview_generator.markers.store import MarkerStore
from tests.markers.fakes import (
    NOT_IN_LIBRARY_ROW,
    job_item,
    server_row,
)
from tests.markers.job_runner_helpers import PLEX_DB_BUSY_ROW, PLEX_DB_NODE_AWAY_ROW, PLEX_PASS_UNKNOWN_ROW
from tests.markers.store_seeds import OLDER_CREDITS_VERSION

ALL_OUTCOMES = [
    ("markers_published", True),
    ("markers_up_to_date", True),
    ("markers_none", True),
    ("markers_no_owners", True),
    ("markers_waiting", False),  # the server may have indexed the item while the app was down
    ("markers_skipped", False),  # a plugin or setting may have been fixed meanwhile
    ("markers_left_to_job", False),  # the paused job may have let go of it
    ("skipped_file_not_found", False),  # a stale mount often comes back with a restart
    ("skipped_source_gone", False),  # only previews settle a replaced file
    ("failed", False),
    ("partly_failed", False),  # the server that failed is tried again
]


def test_every_file_outcome_is_classified_for_a_restart():
    # A new outcome fails here until someone decides whether a restart runs its files again.
    assert {outcome for outcome, _skipped in ALL_OUTCOMES} == {outcome.value for outcome in FileOutcome}


class TestRestart:
    @pytest.fixture
    def finished(self, env, tmp_path):
        """Files the markers store knows, with the job's rows from before the restart."""
        records = {}

        def make(name, outcome, *, in_store=True, servers=None):
            path = tmp_path / name
            if in_store:
                records[str(path)] = SimpleNamespace(id=len(records) + 1)
            row = {"file": str(path), "outcome": outcome}
            if servers is not None:
                row["servers"] = servers
            env.jm.get_file_results.return_value.append(row)
            return job_item(str(path))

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

    def test_resumed_job_skips_finished_files_and_carries_their_counts(self, env, finished, tmp_path):
        done = finished("a.mkv", "markers_published")
        failed = finished("b.mkv", "failed")
        store_reset = finished("d.mkv", "markers_up_to_date", in_store=False)
        env.jm.get_file_results.return_value.append({"file": "", "outcome": "truncated:markers_up_to_date"})
        new = job_item(str(tmp_path / "e.mkv"))
        items = [done, failed, store_reset, new]
        with patch.object(job_runner, "build_items", return_value=(items, [], {})):
            job_runner.run_intro_credits_job("j1")
        env.jm.get_file_results.assert_called_once_with("j1")
        kwargs = env.dispatcher.submit_items.call_args.kwargs
        assert kwargs["items"] == [failed, store_reset, new]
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
            return job_item(str(path))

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
            patch.object(job_runner, "build_items", return_value=([job_item(str(tmp_path / "new.mkv"))], [], {})),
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

    def test_an_unreadable_files_panel_leaves_the_jobs_own_record(self, env):
        env.jm.get_file_results.side_effect = OSError("disk gone")
        self._finished_by("j1", env, "/m/a.mkv")
        items = [job_item("/m/a.mkv"), job_item("/m/b.mkv")]
        with patch.object(job_runner, "build_items", return_value=(items, [], {})):
            job_runner.run_intro_credits_job("j1")
        assert env.dispatcher.submit_items.call_args.kwargs["items"] == [items[1]]

    @staticmethod
    def _finished_by(job_id, env, *paths, servers=None):
        """The job's own record of files it published before the restart."""
        record = FinishedFiles(env.jm.config_dir, job_id)
        for path in paths:
            record.add(path, "markers_published", servers)
        record.close(ended=False)

    @pytest.mark.parametrize(("redo_older", "again"), [(True, ["older.mkv"]), (False, [])], ids=["redo", "other-job"])
    def test_a_redo_of_older_results_reads_again_what_an_update_made_older(self, env, tmp_path, redo_older, again):
        """The app restarted into a version with a better credit text reader while the redo was part way through."""
        store = env.ctx.store = MarkerStore(str(tmp_path / "markers.db"))
        env.ctx.settings = load_global({})
        env.ctx.decided_by = DecidedByTally()
        paths = {name: str(tmp_path / name) for name in ("older.mkv", "current.mkv")}
        try:
            for name, version in (("older.mkv", OLDER_CREDITS_VERSION), ("current.mkv", CREDITS_TEXT_VERSION)):
                rec = store.upsert_file(
                    FileIdentity(paths[name], 10, 1), duration_ms=1_400_000, season_key=None, is_movie=False
                )
                store.replace_evidence(rec.id, Source.CREDITS_TEXT, [], version=version)
            self._finished_by("j1", env, *paths.values())
            env.job.config = {"libraries": [], **({"redo_older": True} if redo_older else {})}
            new = job_item(str(tmp_path / "new.mkv"))
            items = [*(job_item(path) for path in paths.values()), new]
            with patch.object(job_runner, "build_items", return_value=(items, [], {})):
                job_runner.run_intro_credits_job("j1")
        finally:
            store.close()

        submitted = [item.canonical_path for item in env.dispatcher.submit_items.call_args.kwargs["items"]]
        assert submitted == [*(paths[name] for name in again), new.canonical_path]

    @pytest.mark.parametrize("left", [["/m/c.mkv"], []], ids=["files-left", "nothing-left"])
    def test_a_job_that_parked_and_resumed_keeps_what_it_finished_since(self, env, left):
        """Its checkpoint dates from the park: the files finished between then and the restart are only in the job's
        own record, and what the checkpoint owes other files still counts."""
        done = ["/m/a.mkv", "/m/b.mkv"]
        env.job.config = {
            "source": "sonarr",
            "file_paths": ["/m/early.mkv", *done, *left],
            "parked_checkpoint": write_checkpoint(
                env.jm.config_dir,
                "j1",
                {
                    "items": [item_descriptor(job_item(path)) for path in [*done, *left]],
                    "state": {"successful": 5, "failed": 1, "outcome_counts": {"markers_published": 5, "failed": 1}},
                },
                bookkeeping={"replaced": ["/m/early.mkv"], "sender_paths": {}, "warnings": []},
            ),
        }
        self._finished_by("j1", env, *done, servers=[{"status": "markers_written", "verify_later": True}])

        with patch.object(job_runner, "_queue_verify") as verify:
            job_runner.run_intro_credits_job("j1")

        kwargs = env.dispatcher.submit_items.call_args.kwargs
        assert [item.canonical_path for item in kwargs["items"]] == left
        assert (kwargs["carried_state"]["successful"], kwargs["carried_state"]["failed"]) == (7, 1)
        assert kwargs["carried_state"]["outcome_counts"] == {"markers_published": 7, "failed": 1}
        assert verify.call_args.args[2] == {"/m/early.mkv", *done}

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
        monkeypatch.setattr(lifecycle, "time", SimpleNamespace(sleep=fake_sleep))
        with patch.object(job_runner, "build_items", return_value=([job_item()], [], {})):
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
        monkeypatch.setattr(lifecycle, "time", SimpleNamespace(sleep=fake_sleep))
        job_runner.run_intro_credits_job("j1")
        env.gate.acquire.assert_not_called()
        env.jm.cancel_job.assert_called_once_with("j1")
        env.dispatcher.submit_items.assert_not_called()

    @pytest.mark.parametrize("kind", [JOB_KIND_INTRO_CREDITS, JOB_KIND_PREVIEWS])
    @pytest.mark.parametrize("by_schedule", [False, True], ids=["by-hand", "by-stop-time"])
    def test_requeue_after_restart_keeps_each_kinds_owned_pause(self, tmp_path, kind, by_schedule):
        from media_preview_generator.web.job_models import JobStatus
        from media_preview_generator.web.jobs import JobManager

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
        from media_preview_generator.web.job_models import JobStatus
        from media_preview_generator.web.jobs import JobManager

        before = JobManager(config_dir=str(tmp_path))
        job = before.create_job(library_name="Backfill", kind=JOB_KIND_INTRO_CREDITS, config={"libraries": []})
        before.start_job(job.id)
        assert before.request_pause(job.id, by_schedule=True)
        after = JobManager(config_dir=str(tmp_path))
        (revived,) = after.requeue_interrupted_jobs()
        assert revived.paused
        monkeypatch.setattr(job_runner, "get_job_manager", lambda: after)
        monkeypatch.setattr(lifecycle, "get_job_manager", lambda: after)
        held = []

        def fake_sleep(_seconds):
            live = after.get_job(job.id)
            held.append((live.status, after.is_pause_requested(job.id), live.config.get("paused_by_schedule")))
            after.request_resume(job.id, only_paused_by_schedule=True)  # the schedule's next start

        monkeypatch.setattr(job_runner, "time", SimpleNamespace(sleep=fake_sleep))
        monkeypatch.setattr(lifecycle, "time", SimpleNamespace(sleep=fake_sleep))
        assert lifecycle.hold_pause_from_before_restart(job.id, lambda: False) is True
        assert held == [(JobStatus.PENDING, True, True)]
        assert not after.get_job(job.id).paused

    def test_startup_revival_runs_each_intro_credits_job_once_and_creates_no_jobs(self, tmp_path, monkeypatch):
        from media_preview_generator.web import app as app_mod
        from media_preview_generator.web import webhook_batching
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
        monkeypatch.setattr(preview_job, "get_job_manager", lambda: after)
        monkeypatch.setattr(job_runner, "get_job_manager", lambda: after)
        monkeypatch.setattr(lifecycle, "get_job_manager", lambda: after)
        # The preview runner asks triggers for the job's Intro & Credits follow-up on every start: left to the real
        # singletons it would create the app-wide job and settings managers for another test to find.
        from media_preview_generator.markers import triggers

        monkeypatch.setattr(triggers, "get_job_manager", lambda: after)
        sm = MagicMock(processing_paused=False)
        sm.get.side_effect = lambda key, default=None: default
        # webhooks is first imported lazily inside this run; importing it now stops its module-level
        # ``get_settings_manager`` binding the stub for the rest of the session (later webhook tests got 401s).

        monkeypatch.setattr("media_preview_generator.web.settings_manager.get_settings_manager", lambda *a: sm)
        monkeypatch.setattr(webhook_batching, "get_settings_manager", lambda *a: sm)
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
                preview_runner.start_job_async(ic.id, ic.config)
            finally:
                with admission._inflight_lock:
                    admission._inflight_jobs.discard(ic.id)
                admission._inflight_jobs.discard(preview.id)

        assert runs == [ic.id]
        assert sorted(started) == sorted([f"run_job_intro_credits_{ic.id}", f"run_job_previews_{preview.id}"])
        assert len(after.get_all_jobs()) == 2
        assert after.get_job(ic.id).config == expected_config
        assert after.get_job(ic.id).kind == JOB_KIND_INTRO_CREDITS


@pytest.mark.parametrize(
    ("row", "reason"),
    [
        (NOT_IN_LIBRARY_ROW, "not_in_library"),
        (PLEX_PASS_UNKNOWN_ROW, "plex_pass_unknown"),
        (
            server_row("markers_waiting", "Couldn't ask Plex for this file", reason_code="lookup_failed"),
            "lookup_failed",
        ),
        (server_row("markers_waiting", "Plugin not installed", reason_code="plugin_missing"), None),
        (PLEX_DB_BUSY_ROW, "plex_db_busy"),
        (PLEX_DB_NODE_AWAY_ROW, "plex_db_node_away"),
        (server_row("failed", "boom", sid="plex-1"), None),  # any other failure waits for the next run, as before
        (server_row("failed", "x", sid="plex-1", reason_code="not_in_library"), None),
        (server_row("markers_waiting", "x", sid="plex-1", reason_code="plex_db_busy"), None),
        (server_row("markers_written", "x", sid="plex-1", reason_code="plex_db_busy"), None),
        ("not a row", None),
    ],
    ids=[
        "waiting-not-in-library",
        "waiting-plex-pass",
        "waiting-lookup-failed",
        "waiting-other-code",
        "failed-busy",
        "waiting-node-away",
        "failed-other",
        "failed-waiting-code",
        "waiting-busy-code",
        "written-busy-code",
        "not-a-dict",
    ],
)
def test_retry_reason_matrix(row, reason):
    assert job_runner.retry_reason(row) == reason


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
        with patch("media_preview_generator.jobs.start.start_job_async") as start:
            app_mod._requeue_interrupted_on_startup(config_dir)
        return after, sm, start, (scheduled.id, follow_up.id, preview.id)

    @pytest.mark.parametrize(("auto_requeue", "age_hours"), [(False, 0), (True, 13)], ids=["requeue-off", "too-old"])
    def test_unrevived_jobs_are_failed_so_schedules_and_webhooks_start_new_ones(
        self, tmp_path, monkeypatch, auto_requeue, age_hours
    ):
        from media_preview_generator.markers import triggers
        from media_preview_generator.web.job_models import JobStatus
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
        from media_preview_generator.web.job_models import JobStatus

        after, _sm, start, (scheduled_id, follow_up_id, preview_id) = self._boot(
            tmp_path, monkeypatch, auto_requeue=True, age_hours=0
        )
        assert {c.args[0] for c in start.call_args_list} == {scheduled_id, follow_up_id, preview_id}
        assert all(after.get_job(j).status is JobStatus.PENDING for j in (scheduled_id, follow_up_id, preview_id))
