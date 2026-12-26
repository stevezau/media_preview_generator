"""A job and its hidden retries, on a real job manager: how the one visible job ends, and what it counts.

The dispatcher is scripted: each run gives every file it lists the outcome the test says, as the pipeline would.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from media_preview_generator import shutdown
from media_preview_generator.jobs import admission, lifecycle
from media_preview_generator.jobs.parking import JobParked
from media_preview_generator.marker_types import MarkerType
from media_preview_generator.markers import job_runner, triggers
from media_preview_generator.markers.outcomes import FILE_BUSY, NOT_IN_LIBRARY, PLEX_DB_BUSY, PLEX_PASS_UNKNOWN
from media_preview_generator.markers.source_counts import DecidedByTally
from media_preview_generator.processing.types import ProcessableItem
from media_preview_generator.web.job_models import JobStatus
from media_preview_generator.web.jobs import JobManager

# The fixture replaces the module's starter, which its retries are started with.
START_JOB = job_runner.start_intro_credits_job_async

PUBLISHED, WAITING, FAILED, MISSING = "markers_published", "markers_waiting", "failed", "skipped_file_not_found"


def server_row(status: str, code: str = "") -> dict:
    return {
        "server_id": "jf-1",
        "server_name": "Jellyfin",
        "server_type": "jellyfin",
        "status": status,
        "message": "",
        **({"reason_code": code} if code else {}),
    }


# What a run says about one file: its outcome and its servers' rows.
WRITTEN = (PUBLISHED, [server_row("markers_written")])
NOT_INDEXED = (WAITING, [server_row(WAITING, NOT_IN_LIBRARY)])
BUSY_FILE = (WAITING, [server_row(WAITING, FILE_BUSY)])
PLEX_PASS_UNCHECKED = (WAITING, [server_row(WAITING, PLEX_PASS_UNKNOWN)])
BUSY_DATABASE = (FAILED, [server_row(FAILED, PLEX_DB_BUSY)])
BROKEN = (FAILED, [])
NOT_FOUND = (MISSING, [])

CHAPTERS = {MarkerType.INTRO: "chapters"}
ONLINE = {MarkerType.INTRO: "theintrodb"}


class ScriptedDispatcher:
    """Finishes every submitted file at once with the outcome the test gave it."""

    def __init__(self, world):
        self.world = world
        self.worker_pool = MagicMock()
        self.worker_pool._policies = {}
        self.cancelled = []

    def submit_items(self, *, job_id, items, carried_outcome=None, **_kwargs):
        world = self.world
        counts = Counter(carried_outcome or {})
        for item in items:
            path = item.canonical_path
            outcome, rows = world.files[path]
            if outcome not in (FAILED, MISSING) and rows != BUSY_FILE[1]:
                world.ctx.decided_by.add(world.groups.get(path, {}))
            counts[outcome] += 1
            world.callbacks[job_id](path, outcome, "", "Lookup", servers=rows)
        if world.during_run is not None:
            world.during_run(job_id)
        tracker = MagicMock(priority=2)
        tracker.wait.return_value = True
        tracker.get_result.return_value = {"cancelled": False, "outcome": dict(counts)}
        return tracker

    def update_job_priority(self, job_id, priority):
        pass

    def cancel_job(self, job_id):
        self.cancelled.append(job_id)


class World:
    """One app: its job manager, the files on its disks, and what the next run says about them."""

    def __init__(self, jm, settings):
        self.jm = jm
        self.settings = settings
        self.files: dict[str, tuple[str, list]] = {}
        self.groups: dict[str, dict[MarkerType, str]] = {}
        self.local: dict[str, str] = {}
        self.listing: list[str] = []
        self.listing_warnings: list[str] = []
        self.budget_warnings: list[str] = []
        self.callbacks: dict[str, object] = {}
        self.contexts: list = []
        self.during_run = None
        self.dispatcher = ScriptedDispatcher(self)

    @property
    def ctx(self):
        return self.contexts[-1]

    def build_context(self, **kwargs):
        ctx = MagicMock()
        ctx.force = kwargs["force"]
        ctx.decided_by = DecidedByTally()
        ctx.take_missing.return_value = 0
        ctx.busy_promised.return_value = set()
        ctx.summary_lines.return_value = []
        self.contexts.append(ctx)
        return ctx

    def build_items(self, cfg, **_kwargs):
        sent = {self.local.get(path, path): path for path in cfg.get("file_paths") or []}
        items = [ProcessableItem(canonical_path=path, server_id="") for path in sent or self.listing]
        return items, [] if sent else list(self.listing_warnings), sent

    def job(self, paths=(), **config):
        """A job of these files, or of a library listing them (no ``source`` sends its files then)."""
        config = {"source": "sonarr", "file_paths": list(paths), "libraries": [], **config}
        return self.jm.create_job(library_name="Show", config=config, kind="intro_credits")

    def run(self, job):
        job_runner.run_intro_credits_job(job.id)
        return self.jm.get_job(job.id)

    def retries(self, head) -> list:
        return [job for job in self.jm.get_all_jobs() if (job.config or {}).get("parent_job_id") == head.id]

    def run_retries(self, head):
        """Run each retry as it is queued until the chain queues no other."""
        done: set[str] = set()
        while left := [job for job in self.retries(head) if job.id not in done]:
            done.add(left[0].id)
            self.run(left[0])
        return self.jm.get_job(head.id)

    def outcome(self, job) -> dict[str, int]:
        return {key: count for key, count in (self.jm.get_job(job.id).progress.outcome or {}).items() if count}


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path / "settings"))
    jm = JobManager(config_dir=str(tmp_path / "config"))
    values = {"log_level": "INFO", "webhook_retry_count": 3, "webhook_retry_delay": 30}
    settings = MagicMock(processing_paused=False)
    settings.get.side_effect = lambda key, default=None: values.get(key, default)
    world = World(jm, values)
    world.sm = settings
    gate = MagicMock()
    gate.acquire.return_value = True
    world.gate = gate
    registry = MagicMock()
    registry.configs.return_value = []
    for module in (job_runner, triggers):
        monkeypatch.setattr(module, "get_job_manager", lambda: jm)
    monkeypatch.setattr(job_runner, "get_settings_manager", lambda: settings)
    monkeypatch.setattr(lifecycle, "get_settings_manager", lambda: settings)
    monkeypatch.setattr(job_runner, "get_job_gate", lambda: gate)
    monkeypatch.setattr(lifecycle, "get_job_gate", lambda: gate)
    monkeypatch.setattr(lifecycle, "wait_for_capacity", lambda *a, **k: True)
    monkeypatch.setattr(lifecycle, "runtime_capacity", lambda kind: {"open": 1})
    monkeypatch.setattr(lifecycle, "admission_options", lambda *a, **k: {})
    monkeypatch.setattr(job_runner, "run_detector_checks", lambda ffmpeg: None)
    monkeypatch.setattr(job_runner, "load_config", lambda: SimpleNamespace(ffmpeg_path="ffmpeg"))
    monkeypatch.setattr(job_runner, "build_multi_server_registry", lambda: registry)
    monkeypatch.setattr(job_runner, "build_context", world.build_context)
    monkeypatch.setattr(job_runner, "build_items", world.build_items)
    monkeypatch.setattr(job_runner, "SeasonReadAhead", MagicMock())
    monkeypatch.setattr(job_runner, "kind_handlers", MagicMock())
    monkeypatch.setattr(job_runner, "_start_dispatcher", lambda *a, **k: world.dispatcher)
    monkeypatch.setattr(job_runner, "budget_exhausted_warnings", lambda ctx: list(world.budget_warnings))
    monkeypatch.setattr(job_runner, "stored_groups", lambda store, path: world.groups.get(path, {}))
    monkeypatch.setattr(job_runner.share, "send_ready", lambda **kwargs: [])
    monkeypatch.setattr(
        job_runner, "set_file_result_callback", lambda fn, job_id: world.callbacks.__setitem__(job_id, fn)
    )
    monkeypatch.setattr(lifecycle, "set_file_result_callback", job_runner.set_file_result_callback)
    world.started = MagicMock()
    monkeypatch.setattr(job_runner, "start_intro_credits_job_async", world.started)
    # A retry is always due: the tests of the wait move the clock themselves.
    monkeypatch.setattr(lifecycle, "_utcnow", lambda: datetime.now(UTC) + timedelta(days=1))
    yield world
    jm.close()


class TestHowAChainEnds:
    """The visible job says what a job without a retry would: red when nothing worked, amber when something didn't."""

    STILL_WAITING = (
        "1 file(s) still not in a server's library after 3 retries. Check the Files panel for the affected paths."
    )

    def test_every_file_published_ends_clean(self, world):
        world.files = {"/m/a.mkv": WRITTEN, "/m/b.mkv": NOT_INDEXED}
        head = world.run(world.job(world.files))
        assert head.status is JobStatus.PENDING
        world.files["/m/b.mkv"] = WRITTEN
        head = world.run_retries(head)
        assert (head.status, head.error) == (JobStatus.COMPLETED, None)
        assert world.outcome(head) == {PUBLISHED: 2}

    def test_a_retry_result_is_listed_although_its_outcome_reached_the_row_limit(self, world, monkeypatch):
        monkeypatch.setattr(JobManager, "FILE_RESULTS_PER_OUTCOME_CAP", 1)
        world.files = {"/m/a.mkv": WRITTEN, "/m/b.mkv": NOT_INDEXED}
        head = world.run(world.job(world.files))
        world.files["/m/b.mkv"] = WRITTEN
        head = world.run_retries(head)
        rows = {row["file"]: row["outcome"] for row in world.jm.get_file_results(head.id)}
        assert rows == {"/m/a.mkv": PUBLISHED, "/m/b.mkv": PUBLISHED}
        assert world.outcome(head) == {PUBLISHED: 2}

    @pytest.mark.parametrize("first_disk", ["/disk1/a.mkv", "/data/a.mkv"], ids=["mapped", "sent-as-local"])
    def test_a_file_its_retry_finds_on_another_disk_is_listed_once(self, world, first_disk):
        sent = "/data/a.mkv"
        world.local = {sent: first_disk}
        world.files = {first_disk: NOT_FOUND}
        head = world.run(world.job([sent]))
        world.local = {sent: "/disk2/a.mkv"}
        world.files = {"/disk2/a.mkv": WRITTEN}
        head = world.run_retries(head)
        assert [(row["file"], row["outcome"]) for row in world.jm.get_file_results(head.id)] == [
            ("/disk2/a.mkv", PUBLISHED)
        ]
        assert world.outcome(head) == {PUBLISHED: 1}

    def test_failures_of_the_first_run_stay_on_the_job_when_its_retry_works(self, world):
        world.files = {"/m/1.mkv": BROKEN, "/m/2.mkv": BROKEN, "/m/3.mkv": BROKEN, "/m/b.mkv": NOT_INDEXED}
        head = world.run(world.job(world.files))
        world.files["/m/b.mkv"] = WRITTEN
        head = world.run_retries(head)
        assert (head.status, head.error) == (JobStatus.COMPLETED, "3 file(s) failed")
        assert world.outcome(head) == {FAILED: 3, PUBLISHED: 1}

    def test_one_file_never_indexed_among_many_published_is_a_warning(self, world):
        world.files = {**{f"/m/{n}.mkv": WRITTEN for n in range(4)}, "/m/b.mkv": NOT_INDEXED}
        head = world.run_retries(world.run(world.job(world.files)))
        assert len(world.retries(head)) == 3
        assert (head.status, head.error) == (JobStatus.COMPLETED, self.STILL_WAITING)
        assert world.outcome(head) == {PUBLISHED: 4, WAITING: 1}

    def test_a_job_whose_only_file_is_never_indexed_fails(self, world):
        world.files = {"/m/b.mkv": NOT_INDEXED}
        head = world.run_retries(world.run(world.job(world.files)))
        assert (head.status, head.error) == (JobStatus.FAILED, self.STILL_WAITING)

    def test_nothing_published_and_a_failure_is_red_and_names_both(self, world):
        world.files = {"/m/1.mkv": BROKEN, "/m/b.mkv": NOT_INDEXED}
        head = world.run_retries(world.run(world.job(world.files)))
        assert (head.status, head.error) == (JobStatus.FAILED, f"{self.STILL_WAITING} | 1 file(s) failed")

    def test_a_retry_that_fails_its_file_makes_a_job_with_no_success_red(self, world):
        world.files = {"/m/b.mkv": NOT_INDEXED}
        head = world.run(world.job(world.files))
        world.files["/m/b.mkv"] = BROKEN
        head = world.run_retries(head)
        assert (head.status, head.error) == (JobStatus.FAILED, "All 1 file(s) failed. See the Files panel.")
        assert world.outcome(head) == {FAILED: 1}

    def test_a_write_the_busy_database_refused_to_the_end_is_told_once(self, world):
        world.files = {"/m/a.mkv": WRITTEN, "/m/b.mkv": BUSY_DATABASE}
        head = world.run_retries(world.run(world.job(world.files)))
        assert head.status is JobStatus.COMPLETED
        assert head.error == (
            "1 file(s) still not written to Plex's busy database after 3 retries. "
            "Check the Files panel for the affected paths."
        )

    def test_warnings_of_every_run_are_kept_once(self, world):
        world.listing, world.listing_warnings = ["/m/a.mkv", "/m/b.mkv"], ["Couldn't list Emby: timed out"]
        world.budget_warnings = ["TheIntroDB's limit was reached"]
        world.files = {"/m/a.mkv": WRITTEN, "/m/b.mkv": NOT_INDEXED}
        head = world.run(world.job(source="schedule"))
        head = world.run_retries(head)
        assert head.status is JobStatus.COMPLETED
        assert head.error == f"{self.STILL_WAITING} | Couldn't list Emby: timed out | TheIntroDB's limit was reached"

    def test_a_first_runs_warning_outlives_a_chain_that_ends_well(self, world):
        world.listing, world.listing_warnings = ["/m/b.mkv"], ["Couldn't list Emby: timed out"]
        world.files = {"/m/b.mkv": NOT_INDEXED}
        head = world.run(world.job(source="schedule"))
        world.files["/m/b.mkv"] = WRITTEN
        head = world.run_retries(head)
        assert (head.status, head.error) == (JobStatus.COMPLETED, "Couldn't list Emby: timed out")

    def test_a_chain_whose_next_retry_cannot_start_ends(self, world):
        world.files = {"/m/a.mkv": WRITTEN, "/m/b.mkv": NOT_INDEXED}
        head = world.run(world.job(world.files))
        world.started.side_effect = RuntimeError("can't start new thread")
        world.run(world.retries(head)[0])
        head = world.jm.get_job(head.id)
        assert [job.status for job in world.retries(head)] == [JobStatus.COMPLETED, JobStatus.FAILED]
        assert head.status is JobStatus.COMPLETED
        assert head.error.startswith("1 file(s) still not in a server's library after 1 retry.")

    def test_a_chain_whose_retry_has_no_files_left_to_check_ends(self, world, monkeypatch):
        world.files = {"/m/a.mkv": WRITTEN, "/m/b.mkv": NOT_INDEXED}
        head = world.run(world.job(world.files))
        monkeypatch.setattr(job_runner, "build_items", lambda cfg, **kwargs: ([], [], {}))
        retry = world.run(world.retries(head)[0])
        head = world.jm.get_job(head.id)
        assert retry.status is JobStatus.COMPLETED
        assert (head.status, head.error) == (JobStatus.COMPLETED, None)
        assert world.outcome(head) == {PUBLISHED: 1}

    @pytest.mark.parametrize("meanwhile", ["the app is stopping", "another retry is queued"])
    def test_an_empty_retry_leaves_a_chain_that_still_has_work(self, world, monkeypatch, meanwhile):
        world.files = {"/m/a.mkv": WRITTEN, "/m/b.mkv": NOT_INDEXED}
        head = world.run(world.job(world.files))
        (retry,) = world.retries(head)
        if meanwhile == "another retry is queued":
            world.jm.create_job(library_name="Retry", config={**retry.config, "retry_attempt": 2}, kind="intro_credits")
        else:
            monkeypatch.setattr(shutdown, "_shutting_down", True)
        monkeypatch.setattr(job_runner, "build_items", lambda cfg, **kwargs: ([], [], {}))
        world.run(retry)
        head = world.jm.get_job(head.id)
        # As the retry's start left it: not ended.
        assert head.status is JobStatus.RUNNING

    def test_a_retry_that_fails_leaves_a_chain_whose_next_retry_waits(self, world, monkeypatch):
        world.files = {"/m/b.mkv": NOT_INDEXED}
        head = world.run(world.job(world.files))
        (retry,) = world.retries(head)
        world.jm.create_job(library_name="Retry", config={**retry.config, "retry_attempt": 2}, kind="intro_credits")
        monkeypatch.setattr(job_runner, "build_items", MagicMock(side_effect=RuntimeError("boom")))
        assert world.run(retry).status is JobStatus.FAILED
        assert world.jm.get_job(head.id).status is JobStatus.RUNNING

    @pytest.mark.parametrize("warned", [False, True])
    def test_a_stop_ends_only_the_chain_whose_retry_completed(self, world, monkeypatch, warned):
        """A retry that a stop leaves Running for the next start (it has a warning) leaves its chain open too."""
        world.files = {"/m/b.mkv": NOT_INDEXED}
        head = world.run(world.job(world.files))
        (retry,) = world.retries(head)
        monkeypatch.setattr(
            job_runner, "_skip_finished_before_restart", lambda *_, **__: ([], {PUBLISHED: 1}, set(), {})
        )
        monkeypatch.setattr(job_runner.share, "send_ready", lambda **_: ["Couldn't share"] if warned else [])
        monkeypatch.setattr(shutdown, "_shutting_down", True)
        status = JobStatus.RUNNING if warned else JobStatus.COMPLETED
        assert world.run(retry).status is status
        assert world.jm.get_job(head.id).status is status

    @pytest.mark.parametrize("gone", ["cancelled", "deleted"])
    def test_a_retry_runs_nothing_once_its_job_is(self, world, gone):
        # The cancel came before the job was a chain, so it didn't reach the retry.
        world.files = {"/m/b.mkv": NOT_INDEXED}
        head = world.run(world.job(world.files))
        (retry,) = world.retries(head)
        if gone == "cancelled":
            head.status = JobStatus.CANCELLED
        else:
            del world.jm._jobs[head.id]
        world.files["/m/b.mkv"] = WRITTEN
        retry = world.run(retry)
        assert retry.status is JobStatus.CANCELLED
        assert world.outcome(retry) == {}

    def test_running_the_job_again_inherits_nothing_of_its_chain(self, world):
        from media_preview_generator.markers.job_results import CHAIN_BASELINE
        from media_preview_generator.web.job_models import RETRY_STATE_CONFIG_KEYS

        world.files = {"/m/a.mkv": WRITTEN, "/m/b.mkv": NOT_INDEXED}
        head = world.run(world.job(world.files))
        assert CHAIN_BASELINE in world.retries(head)[0].config
        assert CHAIN_BASELINE in RETRY_STATE_CONFIG_KEYS

    def test_a_cancel_while_sharing_leaves_no_retry_behind(self, world, monkeypatch):
        # Sharing can take minutes; a retry queued for a job cancelled meanwhile would run with nothing to show it.
        world.files = {"/m/b.mkv": NOT_INDEXED}
        head = world.job(world.files)

        def cancelled_meanwhile(**_kwargs):
            world.jm.request_cancellation(head.id)
            return []

        monkeypatch.setattr(job_runner.share, "send_ready", cancelled_meanwhile)
        assert world.run(head).status is JobStatus.CANCELLED
        assert world.retries(head) == []


class TestWhatAChainCounts:
    """Each file once, by its latest run, whatever the Files panel's rows say."""

    def test_decided_by_follows_the_retried_file(self, world):
        world.files = {"/m/a.mkv": WRITTEN, "/m/b.mkv": NOT_INDEXED}
        world.groups = {"/m/a.mkv": CHAPTERS, "/m/b.mkv": CHAPTERS}
        head = world.run(world.job(world.files))
        assert head.progress.marker_sources == {"intro": {"chapters": 2}}
        world.files["/m/b.mkv"], world.groups["/m/b.mkv"] = WRITTEN, ONLINE
        head = world.run_retries(head)
        assert head.progress.marker_sources == {"intro": {"chapters": 1, "theintrodb": 1}}

    def test_a_file_another_job_held_was_never_counted_and_takes_nothing_off(self, world):
        # markers.db can hold what an earlier job decided for it; this job's first run counted nothing for it.
        world.files = {"/m/a.mkv": WRITTEN, "/m/b.mkv": BUSY_FILE}
        world.groups = {"/m/a.mkv": CHAPTERS, "/m/b.mkv": CHAPTERS}
        head = world.run(world.job(world.files))
        world.files["/m/b.mkv"] = WRITTEN
        head = world.run_retries(head)
        assert head.progress.marker_sources == {"intro": {"chapters": 2}}

    def test_a_job_past_the_files_panels_row_limit_counts_its_retried_file(self, world, monkeypatch):
        monkeypatch.setattr(JobManager, "FILE_RESULTS_PER_OUTCOME_CAP", 2)
        world.files = {**{f"/m/{n}.mkv": WRITTEN for n in range(4)}, "/m/b.mkv": NOT_INDEXED}
        head = world.run(world.job(world.files))
        world.files["/m/b.mkv"] = WRITTEN
        head = world.run_retries(head)
        assert (head.status, head.error) == (JobStatus.COMPLETED, None)
        assert world.outcome(head) == {PUBLISHED: 5}

    def test_a_file_its_retry_finds_on_another_disk_counts_once(self, world):
        world.local = {"/tv/b.mkv": "/disk1/b.mkv"}
        world.files = {"/disk1/b.mkv": NOT_FOUND}
        head = world.run(world.job(["/tv/b.mkv"]))
        assert world.outcome(head) == {MISSING: 1}
        world.local, world.files = {"/tv/b.mkv": "/disk2/b.mkv"}, {"/disk2/b.mkv": WRITTEN}
        head = world.run_retries(head)
        assert (head.status, head.error) == (JobStatus.COMPLETED, None)
        assert world.outcome(head) == {PUBLISHED: 1}

    def test_files_past_a_retrys_limit_stay_counted_as_they_are(self, world, monkeypatch):
        monkeypatch.setattr(job_runner, "MAX_RETRY_FILES", 1)
        world.files = {"/m/a.mkv": NOT_INDEXED, "/m/b.mkv": NOT_INDEXED}
        head = world.run(world.job(world.files))
        assert world.retries(head)[0].config["file_paths"] == ["/m/a.mkv"]
        world.files["/m/a.mkv"] = WRITTEN
        assert world.outcome(world.run_retries(head)) == {PUBLISHED: 1, WAITING: 1}

    def test_a_retry_queued_by_an_older_version_counts_from_the_files_panel(self, world):
        from media_preview_generator.markers.job_results import CHAIN_BASELINE

        world.files = {"/m/1.mkv": BROKEN, "/m/a.mkv": WRITTEN, "/m/b.mkv": NOT_INDEXED}
        world.groups = {"/m/a.mkv": CHAPTERS, "/m/b.mkv": CHAPTERS}
        head = world.run(world.job(world.files))
        world.jm.merge_job_config(world.retries(head)[0].id, {}, remove=(CHAIN_BASELINE,))
        world.files["/m/b.mkv"] = WRITTEN
        head = world.run_retries(head)
        assert (head.status, head.error) == (JobStatus.COMPLETED, "1 file(s) failed")
        assert world.outcome(head) == {FAILED: 1, PUBLISHED: 2}
        assert head.progress.marker_sources == {"intro": {"chapters": 2}}


class TestForcedRetry:
    """A forced job's retry is forced only for a file its run never reached: another job was running it."""

    @pytest.mark.parametrize(
        ("result", "forced"),
        [(BUSY_FILE, True), (NOT_INDEXED, False), (PLEX_PASS_UNCHECKED, False), (BUSY_DATABASE, False)],
        ids=["busy-file", "not-indexed", "plex-pass", "busy-database"],
    )
    def test_by_what_the_file_waits_for(self, world, result, forced):
        world.files = {"/m/a.mkv": result}
        head = world.run(world.job(world.files, source="inspector", force=True))
        (retry,) = world.retries(head)
        assert bool(retry.config.get("force")) is forced
        world.run(retry)
        assert world.contexts[-1].force is forced

    def test_a_job_that_isnt_forced_never_forces_its_retry(self, world):
        world.files = {"/m/a.mkv": BUSY_FILE}
        head = world.run(world.job(world.files))
        assert not world.retries(head)[0].config.get("force")

    def test_a_busy_file_past_the_retrys_limit_forces_nothing(self, world, monkeypatch):
        monkeypatch.setattr(job_runner, "MAX_RETRY_FILES", 1)
        world.files = {"/m/a.mkv": NOT_INDEXED, "/m/b.mkv": BUSY_FILE}
        head = world.run(world.job(world.files, source="manual", force=True))
        (retry,) = world.retries(head)
        assert retry.config["file_paths"] == ["/m/a.mkv"] and not retry.config.get("force")


class TestRetryThatCannotStart:
    def test_the_created_retry_fails_and_the_job_counts_no_retry(self, world):
        world.started.side_effect = RuntimeError("can't start new thread")
        world.files = {"/m/a.mkv": NOT_FOUND}
        head = world.run(world.job(world.files))
        (retry,) = world.retries(head)
        assert (retry.status, retry.error) == (
            JobStatus.FAILED,
            "Couldn't start this job: RuntimeError: can't start new thread",
        )
        assert head.status is JobStatus.FAILED and "weren't found on disk" in head.error
        assert any("couldn't be started" in line for line in world.jm.get_logs(head.id))


class TestTheVisibleJobFollowsItsRetrysWait:
    @pytest.fixture
    def waiting(self, world):
        world.files = {**{f"/m/{n}.mkv": WRITTEN for n in range(4)}, "/m/b.mkv": NOT_INDEXED}
        head = world.run(world.job(world.files))
        world.jm.update_progress(head.id, percent=100, processed_items=5, total_items=5)
        return head, world.retries(head)[0]

    def test_a_pause_moves_its_countdown_and_its_own_counts_stay(self, world, waiting, monkeypatch):
        head, retry = waiting
        due = datetime.fromisoformat(retry.config["retry_not_before"])
        now = {"t": due - timedelta(seconds=60)}
        monkeypatch.setattr(lifecycle, "_utcnow", lambda: now["t"])
        shown = []

        def fake_sleep(_seconds):
            progress = world.jm.get_job(head.id).progress
            shown.append((progress.retry_eta, progress.processed_items, progress.total_items))
            now["t"] += timedelta(seconds=30)
            world.sm.processing_paused = len(shown) == 1  # paused for the second 30 s

        monkeypatch.setattr(job_runner, "time", SimpleNamespace(sleep=fake_sleep))
        monkeypatch.setattr(lifecycle, "time", SimpleNamespace(sleep=fake_sleep))
        world.run(retry)
        moved = (due + timedelta(seconds=30)).isoformat()
        assert shown == [(due.isoformat(), 5, 5), (due.isoformat(), 5, 5), (moved, 5, 5)]

    def test_it_says_its_retry_waits_for_a_start_up_slot(self, world, waiting, monkeypatch):
        head, retry = waiting
        seen = []

        def acquire(*, on_wait, **_kwargs):
            for busy in (3, 3, 2):  # the gate calls this every second
                on_wait(busy)
                shown = world.jm.get_job(head.id)
                seen.append((shown.status, shown.config["last_outcome"], shown.progress.current_item))
            return True

        world.gate.acquire.side_effect = acquire
        saves = MagicMock(side_effect=world.jm.upsert_retry_chain_job)
        monkeypatch.setattr(world.jm, "upsert_retry_chain_job", saves)
        world.run(retry)
        assert seen == [
            (JobStatus.PENDING, "queued_for_slot", job_runner.format_wait_message(busy)) for busy in (3, 3, 2)
        ]
        # Saving the job and telling every open Jobs page once per change, not once a second.
        assert [call.kwargs["wait_active"] for call in saves.call_args_list if "wait_active" in call.kwargs] == [3, 2]


class TestARetryThatEndsEarly:
    """A retry that ends without finishing its files settles the visible job, or leaves it for a restart."""

    @pytest.fixture
    def chain(self, world):
        world.files = {"/m/a.mkv": WRITTEN, "/m/b.mkv": NOT_INDEXED}
        head = world.run(world.job(world.files))
        return head, world.retries(head)[0]

    def test_without_the_servers_configuration_the_job_ends_with_the_reason(self, world, chain, monkeypatch):
        head, retry = chain
        monkeypatch.setattr(job_runner, "build_multi_server_registry", lambda: None)
        world.run(retry)
        head = world.jm.get_job(head.id)
        assert (head.status, head.error) == (JobStatus.COMPLETED, "Couldn't load the media servers configuration")

    @pytest.mark.parametrize("step", ["wait_for_capacity", "load_config"], ids=["before-its-slot", "after-its-slot"])
    def test_an_error_ends_the_job(self, world, chain, monkeypatch, step):
        head, retry = chain
        target = {"wait_for_capacity": lifecycle, "load_config": job_runner}[step]
        monkeypatch.setattr(target, step, MagicMock(side_effect=OSError("disk gone")))
        world.run(retry)
        head = world.jm.get_job(head.id)
        assert (head.status, head.error) == (JobStatus.COMPLETED, "OSError: disk gone")

    def test_a_job_with_nothing_published_fails_with_its_retry(self, world, monkeypatch):
        world.files = {"/m/b.mkv": NOT_INDEXED}
        head = world.run(world.job(world.files))
        monkeypatch.setattr(job_runner, "load_config", MagicMock(side_effect=OSError("disk gone")))
        world.run(world.retries(head)[0])
        assert world.jm.get_job(head.id).status is JobStatus.FAILED

    def test_cancelling_the_retry_cancels_the_job(self, world, chain):
        head, retry = chain
        world.during_run = world.jm.request_cancellation
        world.run(retry)
        assert world.jm.get_job(head.id).status is JobStatus.CANCELLED

    def test_a_shutdown_leaves_the_job_for_the_restart(self, world, chain, monkeypatch):
        head, retry = chain
        monkeypatch.setattr(job_runner, "is_shutting_down", lambda: True)
        world.run(retry)
        head = world.jm.get_job(head.id)
        assert (head.status, head.config["last_outcome"]) == (JobStatus.RUNNING, "running")


class TestAnEndedJobIsNotRun:
    def test_a_job_cancelled_while_it_parked_ends_its_thread(self, world):
        world.files = {"/m/a.mkv": WRITTEN}
        job = world.job(world.files)
        waits = []

        def parked_then_cancelled(**_kwargs):
            waits.append(job.id)
            assert len(waits) == 1, "the cancelled job waited for a slot again"
            world.jm.cancel_job(job.id)
            raise JobParked

        world.gate.acquire.side_effect = parked_then_cancelled
        assert world.run(job).status is JobStatus.CANCELLED
        assert waits == [job.id]

    @pytest.mark.parametrize("end", ["cancel_job", "complete_job"])
    def test_it_gets_no_thread(self, world, monkeypatch, end):
        job = world.job(["/m/a.mkv"])
        getattr(world.jm, end)(job.id)
        thread = MagicMock()
        monkeypatch.setattr(admission, "threading", SimpleNamespace(Thread=thread))
        START_JOB(job.id)
        thread.assert_not_called()


@pytest.mark.parametrize(("config", "expected"), [({"redo_older": True}, True), ({}, False)], ids=["redo", "normal"])
def test_a_redo_jobs_flag_reaches_the_pipeline(world, config, expected):
    world.files = {"/m/a.mkv": WRITTEN}
    world.run(world.job(world.files, **config))
    assert world.ctx.redo_older is expected
