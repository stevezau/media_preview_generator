"""Intro & Credits jobs end to end on the real JobManager, JobGate and dispatcher (fake servers and publishers)."""

import os
import signal
import sqlite3
import sys
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator import shutdown
from media_preview_generator.job_kinds import JOB_KIND_INTRO_CREDITS, ItemOutcome, KindHandlers
from media_preview_generator.jobs import admission, group_runtime, lifecycle
from media_preview_generator.jobs.dispatcher import reset_dispatcher
from media_preview_generator.jobs.ledger import ledger_path
from media_preview_generator.jobs.worker import is_job_thread_for
from media_preview_generator.marker_types import MarkerType, Source
from media_preview_generator.markers import (
    job_runner,
    pipeline,
    pipeline_context,
    pipeline_item,
    pipeline_publish,
    pipeline_server_markers,
    triggers,
)
from media_preview_generator.markers.credits.textdet_helper import TextDetState
from media_preview_generator.markers.outcomes import PLEX_DB_BUSY, VERIFY_LATER, FileOutcome
from media_preview_generator.markers.pipeline_context import (
    DetectorUnavailableError,
    LocalDetectorSpec,
    PipelineContext,
)
from media_preview_generator.markers.pipeline_setup import default_local_detectors
from media_preview_generator.markers.settings import load_global, validate_global
from media_preview_generator.markers.source_counts import DecidedByTally
from media_preview_generator.markers.sources.online import LookupResult, Refusal
from media_preview_generator.markers.store import MarkerStore
from media_preview_generator.media.ffprobe import Chapter, MediaProbe
from media_preview_generator.plex_db import errors
from media_preview_generator.plex_db.errors import ItemNotFoundError, PublishError
from media_preview_generator.processing.file_waits import FileMustWait
from media_preview_generator.processing.types import ProcessableItem
from media_preview_generator.servers.base import ServerType
from media_preview_generator.web.job_models import JobStatus, is_user_visible_job
from media_preview_generator.web.jobs import JobManager
from media_preview_generator.web.settings_manager import get_settings_manager
from media_preview_generator.worker_groups import groups_from_legacy
from tests.helpers.processes import is_running
from tests.helpers.waiting import wait_for
from tests.markers.fakes import FakeClient, FakeRegistry, ready_publisher, ready_publisher_for, server_config
from tests.markers.pipeline_helpers import (
    EXTRA_SUFFIXES,
    EXTRAS_FOLDERS,
    detector_answer,
    patched_publisher_for,
    store_file,
)

DURATION = 1_321_472
CHAPTERS = (
    Chapter(0, 126_771, "Chapter 1"),
    Chapter(126_771, 157_068, "Intro"),
    Chapter(157_068, 1_295_324, "Chapter 2"),
    Chapter(1_295_324, None, "Credits"),
)


def _outcome(jm, job_id):
    return {k: v for k, v in (jm.get_job(job_id).progress.outcome or {}).items() if v}


def _context_factory(store, settings, *, credit_text: bool = False):
    """A stand-in for ``job_runner.build_context`` over the test's own store and settings. ``settings`` is the settings,
    or a function that builds them at each job. ``credit_text`` gives the run the app's own local detectors, with text
    detection available."""

    def build_context(*, registry, config, priority, force=False, recheck_empty_server_markers=False):
        current = settings() if callable(settings) else settings
        detectors = {}
        if credit_text:
            state = TextDetState.AVAILABLE
            local = default_local_detectors(current, config, credits_text=state)
            detectors = {"local_detectors": local, "credits_text": state}
        return PipelineContext(
            registry=registry,
            config=config,
            settings=current,
            store=store,
            priority=priority,
            ffprobe="ffprobe",
            force=force,
            clients={},
            live_config=registry.get_config,  # the fake registry stands in for the saved servers
            recheck_empty_server_markers=recheck_empty_server_markers,
            **detectors,
        )

    return build_context


class _JobsThroughThePipeline:
    """One episode on a fake server, and helpers to run its job and retries on the real runner and pipeline."""

    @pytest.fixture
    def setup(self, engine, tmp_path, monkeypatch):
        folder = tmp_path / "tv" / "Rick and Morty (2013) {tvdb-275274}" / "Season 01"
        folder.mkdir(parents=True)
        media = folder / "Rick and Morty (2013) - S01E01 - Pilot.mkv"
        media.write_bytes(b"x" * 100)
        root = str(tmp_path / "tv")
        store = MarkerStore(str(tmp_path / "markers.db"))
        settings = load_global(
            validate_global(
                {
                    "sources": [
                        {"id": "chapters", "enabled": True},
                        {"id": "theintrodb", "enabled": False},
                        {"id": "introdb", "enabled": False},
                        {"id": "skipdb", "enabled": False},
                    ]
                },
                None,
            )[0]
        )

        def make(servers):
            registry = FakeRegistry({sid: server_config(sid, stype, root=root) for sid, stype in servers})
            publishers = {sid: ready_publisher_for(stype) for sid, stype in servers}

            monkeypatch.setattr(job_runner, "build_multi_server_registry", lambda: registry)
            monkeypatch.setattr(job_runner, "build_context", _context_factory(store, settings))
            monkeypatch.setattr(triggers, "start_intro_credits_job_async", lambda job_id: None)
            monkeypatch.setattr(job_runner, "start_intro_credits_job_async", lambda job_id: None)
            return registry, publishers

        yield SimpleNamespace(path=str(media), make=make, store=store)
        store.close()

    def _run_pipeline(self, publishers):
        return (
            patch.object(pipeline, "probe_media", return_value=MediaProbe(DURATION, CHAPTERS)),
            patched_publisher_for(side_effect=lambda srv, cfg, **kw: publishers[cfg.id]),
        )

    def _retries(self, jm):
        return [j for j in jm.get_all_jobs() if j.config.get("parent_job_id")]

    def _run_retry(self, monkeypatch, retry):
        due = datetime.fromisoformat(retry.config["retry_not_before"])
        monkeypatch.setattr(lifecycle, "_utcnow", lambda: due + timedelta(seconds=1))
        job_runner.run_intro_credits_job(retry.id)


class TestRetryThroughThePipeline(_JobsThroughThePipeline):
    """Files a server hasn't indexed yet: the real pipeline marks them, the job queues a retry, the retry publishes."""

    @staticmethod
    def _assert_chain_head_waits_for(jm, head_id, retry, attempt, count=3):
        """The job's own row is the preview retries' chain head: pending, "Retry attempt/count", counting down."""
        head = jm.get_job(head_id)
        assert head.status is JobStatus.PENDING and head.completed_at is None
        assert (head.config["is_retry_chain"], head.config["retry_attempt"], head.config["max_retries"]) == (
            True,
            attempt,
            count,
        )
        assert head.config["last_outcome"] == "scheduled"
        assert head.progress.retry_eta == retry.config["retry_not_before"]
        assert head.progress.retry_wait_total == retry.config["retry_delay"]
        # The retry is a hidden job of that chain, like a preview retry: the queue shows one row.
        assert (retry.config["is_retry"], retry.config["parent_job_id"], retry.config["max_retries"]) == (
            True,
            head_id,
            count,
        )
        assert retry.config.get("follows_job_id") is None
        assert not is_user_visible_job(retry)
        assert [j.id for j in jm.get_all_jobs() if is_user_visible_job(j)] == [head_id]

    @pytest.mark.parametrize("cause", ["no_item_id", "item_not_found"])
    @pytest.mark.parametrize(
        ("source", "follows"), [("sonarr", "preview-1"), ("jellyfin", None), ("manual", None), ("inspector", None)]
    )
    def test_file_the_server_adds_later_is_published_by_the_retry_in_the_jobs_own_row(
        self, engine, setup, monkeypatch, cause, source, follows
    ):
        # A webhook follow-up, and a job with no preview job before it (markers on with previews off, manual,
        # Inspector), all retry in their own row on the preview retries' schedule.
        registry, publishers = setup.make([("jf-1", ServerType.JELLYFIN)])
        server, publisher = registry.get("jf-1"), publishers["jf-1"]
        if cause == "no_item_id":
            server.resolve_remote_path_to_item_id.return_value = None  # Sonarr imported before Jellyfin scanned
        else:
            publisher.write.side_effect = ItemNotFoundError("Jellyfin has no item item-jf-1 yet")
        first_patch, second_patch = self._run_pipeline(publishers)
        with first_patch, second_patch:
            first = triggers.create_intro_credits_job(
                library_name="Intro & Credits · Pilot",
                priority=2,
                source=source,
                file_paths=[setup.path],
                follows_job_id=follows,  # a follow-up never waits for the job it names
            ).id
            job_runner.run_intro_credits_job(first)

            assert _outcome(engine.jm, first) == {"markers_waiting": 1}
            retries = self._retries(engine.jm)
            assert len(retries) == 1
            retry = retries[0]
            assert retry.kind == JOB_KIND_INTRO_CREDITS and retry.status is JobStatus.PENDING
            assert retry.config["file_paths"] == [setup.path]
            assert (retry.config["retry_attempt"], retry.config["retry_delay"]) == (1, 60)
            assert retry.priority == engine.jm.get_job(first).priority
            self._assert_chain_head_waits_for(engine.jm, first, retry, attempt=1)

            # Jellyfin has scanned the file now.
            server.resolve_remote_path_to_item_id.return_value = "item-jf-1"
            publisher.write.side_effect = publisher.succeed
            self._run_retry(monkeypatch, retry)

        assert engine.jm.get_job(retry.id).status is JobStatus.COMPLETED
        assert _outcome(engine.jm, retry.id) == {"markers_published": 1}
        assert publisher.write.call_args.args[0] == "item-jf-1"
        assert [j.id for j in self._retries(engine.jm)] == [retry.id]
        # The chain ends as a preview chain does: its row completed, with the file's latest result in its Files panel.
        head = engine.jm.get_job(first)
        assert (head.status, head.error, head.progress.retry_eta) == (JobStatus.COMPLETED, None, None)
        assert head.config["last_outcome"] == "completed"
        assert [(r["file"], r["outcome"]) for r in engine.jm.get_file_results(first)] == [
            (setup.path, "markers_published")
        ]
        assert engine.jm.get_file_results(retry.id) == []
        # Its counts are the file's latest result, not its first run's "Waiting", and they're stored with the job.
        decided = {"intro": {"chapters": 1}, "credits": {"chapters": 1}}
        assert _outcome(engine.jm, first) == {"markers_published": 1}
        assert head.progress.marker_sources == decided
        stored = JobManager(config_dir=engine.jm.config_dir).get_job(first)
        assert (stored.progress.outcome, stored.progress.marker_sources) == ({"markers_published": 1}, decided)

    def test_the_job_reads_its_files_seasons_ahead_and_stops_when_it_ends(self, engine, setup, monkeypatch):
        registry, publishers = setup.make([("plex-1", ServerType.PLEX)])
        made = []

        class Recorded(job_runner.SeasonReadAhead):
            def __init__(self, ctx, paths, **kwargs):
                super().__init__(ctx, paths, **kwargs)
                self.paths, self.closed, self.ctx = list(paths), False, ctx
                self.scope = kwargs["scope"]
                made.append(self)

            def close(self):
                self.closed = True
                super().close()

        monkeypatch.setattr(job_runner, "SeasonReadAhead", Recorded)
        first_patch, second_patch = self._run_pipeline(publishers)
        with first_patch, second_patch:
            job = triggers.create_intro_credits_job(
                library_name="Intro & Credits · Pilot", priority=2, source="manual", file_paths=[setup.path]
            ).id
            job_runner.run_intro_credits_job(job)
        assert engine.jm.get_job(job).status is JobStatus.COMPLETED
        assert [(a.paths, a.closed, a.ctx.season_read_ahead is a) for a in made] == [([setup.path], True, True)]
        assert made[0]._threads == []  # one season: nothing after it to list
        # What a listing is done in ties its thread to this job's log, for that time only.
        with made[0].scope():
            assert is_job_thread_for(threading.get_ident(), job)
        assert not is_job_thread_for(threading.get_ident(), job)

    def test_a_file_the_first_run_couldnt_find_counts_in_decided_by_once_the_retry_decides_it(
        self, engine, setup, monkeypatch
    ):
        _, publishers = setup.make([("jf-1", ServerType.JELLYFIN)])
        copying = setup.path + ".partial"
        os.rename(setup.path, copying)  # Sonarr's import is still copying the file
        first_patch, second_patch = self._run_pipeline(publishers)
        with first_patch, second_patch:
            first = triggers.create_intro_credits_job(
                library_name="x", priority=2, source="sonarr", file_paths=[setup.path]
            ).id
            job_runner.run_intro_credits_job(first)
            (retry,) = self._retries(engine.jm)
            assert _outcome(engine.jm, first) == {"skipped_file_not_found": 1}
            assert (retry.config["file_paths"], retry.config["retry_attempt"]) == ([setup.path], 1)
            assert not engine.jm.get_job(first).progress.marker_sources
            os.rename(copying, setup.path)
            self._run_retry(monkeypatch, retry)

        head = engine.jm.get_job(first)
        assert (head.status, head.error, head.config["last_outcome"]) == (JobStatus.COMPLETED, None, "completed")
        assert _outcome(engine.jm, first) == {"markers_published": 1}
        assert publishers["jf-1"].write.call_count == 1
        assert head.progress.marker_sources == {"intro": {"chapters": 1}, "credits": {"chapters": 1}}

    def test_a_retry_revived_after_a_restart_with_its_file_done_ends_the_chain(self, engine, setup, monkeypatch):
        # The retry published the file on the head's Files panel, then the app restarted before the retry finished.
        registry, publishers = setup.make([("jf-1", ServerType.JELLYFIN)])
        registry.get("jf-1").resolve_remote_path_to_item_id.return_value = None
        first_patch, second_patch = self._run_pipeline(publishers)
        with first_patch, second_patch:
            first = triggers.create_intro_credits_job(
                library_name="x", priority=2, source="sonarr", file_paths=[setup.path]
            ).id
            job_runner.run_intro_credits_job(first)
            (retry,) = self._retries(engine.jm)
            engine.jm.record_file_result(
                first,
                setup.path,
                "markers_published",
                "",
                "",
                servers=[{"server_id": "jf-1", "status": "markers_written"}],
            )
            self._run_retry(monkeypatch, retry)

        publishers["jf-1"].write.assert_not_called()  # read from the head's rows: not written twice
        head = engine.jm.get_job(first)
        assert (head.status, head.config["last_outcome"]) == (JobStatus.COMPLETED, "completed")
        assert _outcome(engine.jm, first) == {"markers_published": 1}

    def test_files_that_settled_keep_their_results_while_the_waiting_one_retries(self, engine, setup, monkeypatch):
        registry, publishers = setup.make([("jf-1", ServerType.JELLYFIN)])
        second = os.path.join(os.path.dirname(setup.path), "Rick and Morty (2013) - S01E02 - Lawnmower Dog.mkv")
        with open(second, "wb") as f:
            f.write(b"x" * 100)
        server = registry.get("jf-1")
        server.resolve_remote_path_to_item_id.side_effect = lambda path, **kw: "item-jf-2" if path == second else None
        first_patch, second_patch = self._run_pipeline(publishers)
        with first_patch, second_patch:
            first = triggers.create_intro_credits_job(
                library_name="x", priority=2, source="sonarr", file_paths=[setup.path, second]
            ).id
            job_runner.run_intro_credits_job(first)
            (retry,) = self._retries(engine.jm)

            assert retry.config["file_paths"] == [setup.path]
            self._assert_chain_head_waits_for(engine.jm, first, retry, attempt=1)
            assert _outcome(engine.jm, first) == {"markers_published": 1, "markers_waiting": 1}
            server.resolve_remote_path_to_item_id.side_effect = lambda path, **kw: (
                "item-jf-2" if path == second else "item-jf-1"
            )
            self._run_retry(monkeypatch, retry)

        rows = {r["file"]: r["outcome"] for r in engine.jm.get_file_results(first)}
        assert rows == {second: "markers_published", setup.path: "markers_published"}
        assert [c.args[0] for c in publishers["jf-1"].write.call_args_list] == ["item-jf-2", "item-jf-1"]
        assert engine.jm.get_job(first).status is JobStatus.COMPLETED
        assert _outcome(engine.jm, first) == {"markers_published": 2}

    @pytest.mark.parametrize("count", [1, 2])
    def test_a_file_the_server_never_adds_fails_the_row_when_retries_run_out_as_a_preview_chain_does(
        self, engine, setup, monkeypatch, count
    ):
        engine.settings["webhook_retry_count"] = count
        registry, publishers = setup.make([("jf-1", ServerType.JELLYFIN)])
        registry.get("jf-1").resolve_remote_path_to_item_id.return_value = None
        first_patch, second_patch = self._run_pipeline(publishers)
        with first_patch, second_patch:
            first = triggers.create_intro_credits_job(
                library_name="x", priority=2, source="sonarr", file_paths=[setup.path]
            ).id
            job_runner.run_intro_credits_job(first)
            for attempt in range(1, count + 1):
                retry = next(r for r in self._retries(engine.jm) if r.config["retry_attempt"] == attempt)
                self._assert_chain_head_waits_for(engine.jm, first, retry, attempt=attempt, count=count)
                self._run_retry(monkeypatch, retry)
                assert engine.jm.get_job(retry.id).status is JobStatus.COMPLETED

        assert len(self._retries(engine.jm)) == count
        head = engine.jm.get_job(first)
        # upsert_retry_chain_job's "exhausted": the preview chain's final status (failed, with the reason).
        assert (head.status, head.config["last_outcome"], head.progress.retry_eta) == (
            JobStatus.FAILED,
            "exhausted",
            None,
        )
        assert head.error == (
            f"1 file(s) still not in a server's library after {count} retr{'y' if count == 1 else 'ies'}. "
            "Check the Files panel for the affected paths."
        )
        assert [j.id for j in engine.jm.get_all_jobs() if is_user_visible_job(j)] == [first]

    @pytest.mark.parametrize("frees_up", [True, False], ids=["free-by-the-retry", "busy-past-every-retry"])
    def test_a_write_plex_s_busy_database_refused_is_retried_minutes_later_then_fails_as_before(
        self, engine, setup, monkeypatch, frees_up
    ):
        # Production: another program held Plex's write lock past the job's wait; the file failed and waited a day
        # for Check servers. Now the job holds it and tries again, then retries it on the preview retries' backoff, and
        # only then fails.
        monkeypatch.setattr(pipeline_context, "BUSY_HOLD_S", 0.0)
        engine.settings["webhook_retry_count"] = 2
        _registry, publishers = setup.make([("plex-1", ServerType.PLEX)])
        publisher = publishers["plex-1"]
        busy = errors.plex_busy_error(121)
        publisher.write.side_effect = busy
        first_patch, second_patch = self._run_pipeline(publishers)
        with first_patch, second_patch:
            first = triggers.create_intro_credits_job(
                library_name="Intro & Credits · Pilot", priority=2, source="sonarr", file_paths=[setup.path]
            ).id
            job_runner.run_intro_credits_job(first)
            assert _outcome(engine.jm, first) == {"failed": 1}
            [row] = engine.jm.get_file_results(first)
            assert row["servers"][0]["message"] == (  # its retry is queued, so the row says when
                "Plex's database was busy (held by another program) for 121 s; this job tries again after its other files"
            )
            retry = next(r for r in self._retries(engine.jm) if r.config["retry_attempt"] == 1)
            assert retry.config["retry_delay"] == 60  # a minute, not Check servers' day
            self._assert_chain_head_waits_for(engine.jm, first, retry, attempt=1, count=2)
            if frees_up:
                publisher.write.side_effect = publisher.succeed
            self._run_retry(monkeypatch, retry)
            if not frees_up:
                second = next(r for r in self._retries(engine.jm) if r.config["retry_attempt"] == 2)
                assert second.config["retry_delay"] == 120
                self._run_retry(monkeypatch, second)

        head = engine.jm.get_job(first)
        [row] = engine.jm.get_file_results(first)
        [server] = row["servers"]
        if frees_up:
            assert head.status is JobStatus.COMPLETED and head.config["last_outcome"] == "completed"
            assert _outcome(engine.jm, first) == {"markers_published": 1}
            assert server["status"] == "markers_written"
            assert publisher.write.call_count == 5  # four runs in the first job, one in its retry
        else:
            assert (head.status, head.config["last_outcome"]) == (JobStatus.FAILED, "exhausted")
            assert head.error == (
                "1 file(s) still not written to Plex's busy database after 2 retries. "
                "Check the Files panel for the affected paths."
            )
            assert _outcome(engine.jm, first) == {"failed": 1}
            # The last retry queues none: the row keeps the accurate "next run" wording.
            assert server["status"] == "failed" and server["message"] == str(busy)
            assert str(busy).endswith("; trying again on the next job")
            assert publisher.write.call_count == 9  # four runs, four more in the first retry, one in the last
            assert len(self._retries(engine.jm)) == 2

    def test_retry_for_one_server_does_not_write_the_server_that_already_has_the_markers(
        self, engine, setup, monkeypatch
    ):
        registry, publishers = setup.make([("plex-1", ServerType.PLEX), ("jf-1", ServerType.JELLYFIN)])
        registry.get("jf-1").resolve_remote_path_to_item_id.return_value = None
        first_patch, second_patch = self._run_pipeline(publishers)
        with first_patch, second_patch:
            first = triggers.create_intro_credits_job(
                library_name="x", priority=2, source="sonarr", file_paths=[setup.path]
            ).id
            job_runner.run_intro_credits_job(first)
            assert _outcome(engine.jm, first) == {"markers_waiting": 1}  # Plex written, Jellyfin waiting
            retries = self._retries(engine.jm)
            assert len(retries) == 1
            registry.get("jf-1").resolve_remote_path_to_item_id.return_value = "item-jf-1"
            self._run_retry(monkeypatch, retries[0])
        assert publishers["plex-1"].write.call_count == 1
        assert publishers["jf-1"].write.call_count == 1
        assert [c.args[0] for c in publishers["jf-1"].write.call_args_list] == ["item-jf-1"]

    def test_the_finished_job_carries_which_sources_decided_its_markers(self, engine, setup, tmp_path):
        _, publishers = setup.make([("plex-1", ServerType.PLEX)])
        first_patch, second_patch = self._run_pipeline(publishers)
        with first_patch, second_patch:
            job_id = triggers.create_intro_credits_job(
                library_name="x", priority=2, source="manual", file_paths=[setup.path]
            ).id
            job_runner.run_intro_credits_job(job_id)

        expected = {"intro": {"chapters": 1}, "credits": {"chapters": 1}}
        assert engine.jm.get_job(job_id).to_dict()["progress"]["marker_sources"] == expected
        # Stored with the job, so the finished job's summary still shows them after a restart.
        reloaded = JobManager(config_dir=str(tmp_path / "config"))
        assert reloaded.get_job(job_id).progress.marker_sources == expected

    def test_a_failed_server_on_the_file_still_retries_the_server_that_hasnt_indexed_it(self, engine, setup):
        registry, publishers = setup.make([("plex-1", ServerType.PLEX), ("jf-1", ServerType.JELLYFIN)])
        registry.get("jf-1").resolve_remote_path_to_item_id.return_value = None
        publishers["plex-1"].write.side_effect = PublishError("database is locked")
        first_patch, second_patch = self._run_pipeline(publishers)
        with first_patch, second_patch:
            first = triggers.create_intro_credits_job(
                library_name="x", priority=2, source="sonarr", file_paths=[setup.path]
            ).id
            job_runner.run_intro_credits_job(first)
        assert _outcome(engine.jm, first) == {"failed": 1}
        [row] = engine.jm.get_file_results(first)
        assert {s["id"]: s["status"] for s in row["servers"]} == {"plex-1": "failed", "jf-1": "markers_waiting"}
        retries = self._retries(engine.jm)
        assert [r.config["file_paths"] for r in retries] == [[setup.path]]

    def _with_extras(self, episode):
        """Every extra shape next to the episode; the server lists only the episode as an item, like a real one."""
        season = os.path.dirname(episode)
        extras = [os.path.join(season, f"Rick and Morty (2013) - S01E01 - Pilot-{s}.mkv") for s in EXTRA_SUFFIXES]
        extras += [os.path.join(season, folder, "Making Of.mkv") for folder in EXTRAS_FOLDERS]
        for path in extras:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(b"x" * 100)
        return extras

    def _assert_only_the_episode_was_checked(self, engine, job_id, episode, extras, publisher, server):
        assert engine.jm.get_job(job_id).status is JobStatus.COMPLETED
        assert _outcome(engine.jm, job_id) == {"markers_published": 1, "markers_skipped": len(extras)}
        rows = {r["file"]: r for r in engine.jm.get_file_results(job_id)}
        assert set(rows) == {episode, *extras}
        for path in extras:
            assert (rows[path]["outcome"], rows[path]["reason"]) == (
                "markers_skipped",
                "Extras aren't checked for markers",
            )
            assert not rows[path].get("servers")
        assert rows[episode]["outcome"] == "markers_published"
        assert [c.kwargs["canonical_path"] for c in publisher.write.call_args_list] == [episode]
        assert [c.args[0] for c in server.resolve_remote_path_to_item_id.call_args_list] == [episode]
        assert [j.id for j in engine.jm.get_all_jobs()] == [job_id]  # no retry, no verify

    @pytest.mark.parametrize("source", ["manual", "radarr"])
    def test_a_folder_job_skips_its_extras_and_queues_no_retry_for_them(self, engine, setup, source):
        registry, publishers = setup.make([("jf-1", ServerType.JELLYFIN)])
        server = registry.get("jf-1")
        server.resolve_remote_path_to_item_id.side_effect = lambda path, **kw: (
            "item-jf-1" if path == setup.path else None
        )
        extras = self._with_extras(setup.path)
        first_patch, second_patch = self._run_pipeline(publishers)
        with first_patch, second_patch:
            job = triggers.create_intro_credits_job(
                library_name="Season 01", priority=2, source=source, file_paths=[os.path.dirname(setup.path)]
            ).id
            job_runner.run_intro_credits_job(job)
        self._assert_only_the_episode_was_checked(engine, job, setup.path, extras, publishers["jf-1"], server)

    def test_a_library_job_skips_the_extras_the_listing_returns(self, engine, setup, monkeypatch):
        from media_preview_generator.jobs import orchestrator

        registry, publishers = setup.make([("jf-1", ServerType.JELLYFIN)])
        server = registry.get("jf-1")
        server.resolve_remote_path_to_item_id.side_effect = lambda path, **kw: (
            "item-jf-1" if path == setup.path else None
        )
        extras = self._with_extras(setup.path)
        listed = [setup.path, *extras]
        enumerate_items = MagicMock(
            side_effect=lambda candidates, **kw: ([(candidates[0], ProcessableItem(p, "jf-1")) for p in listed], [])
        )
        monkeypatch.setattr(orchestrator, "enumerate_items_for_servers", enumerate_items)
        first_patch, second_patch = self._run_pipeline(publishers)
        with first_patch, second_patch:
            job = triggers.create_intro_credits_job(
                library_name="TV Shows",
                priority=3,
                source="schedule",
                libraries=[{"server_id": "jf-1", "library_id": "1"}],
            ).id
            job_runner.run_intro_credits_job(job)
        assert [cfg.id for cfg in enumerate_items.call_args.args[0]] == ["jf-1"]
        self._assert_only_the_episode_was_checked(engine, job, setup.path, extras, publishers["jf-1"], server)


class TestBusyFileHeldInTheRunningJob(_JobsThroughThePipeline):
    """A file Plex's busy database refused is tried again inside the running job, and counted once: by its last
    run."""

    @pytest.fixture(autouse=True)
    def no_wait(self, monkeypatch):
        monkeypatch.setattr(pipeline_context, "BUSY_HOLD_S", 0.0)

    @pytest.fixture
    def contexts(self, setup, monkeypatch):
        """The job contexts built, newest last. Call after ``setup.make``, which installs the factory it wraps."""
        built: list = []

        def watch() -> list:
            factory = job_runner.build_context

            def build(**kwargs):
                built.append(factory(**kwargs))
                return built[-1]

            monkeypatch.setattr(job_runner, "build_context", build)
            return built

        return watch

    def _job(self, setup, publishers, *, source="sonarr", probe=None, **kwargs) -> str:
        first_patch, second_patch = self._run_pipeline(publishers)
        with first_patch as probed, second_patch:
            job_id = triggers.create_intro_credits_job(
                library_name="x", priority=2, source=source, file_paths=[setup.path], **kwargs
            ).id
            job_runner.run_intro_credits_job(job_id)
            if probe is not None:
                probe.append(probed.call_count)
        return job_id

    @staticmethod
    def _hold_lines(jm, job_id) -> list[str]:
        return [line for line in jm.get_logs(job_id) if "trying again in" in line]

    def test_busy_file_is_retried_in_job_then_left_to_end_retry(self, engine, setup, monkeypatch):
        _, publishers = setup.make([("plex-1", ServerType.PLEX)])
        publisher = publishers["plex-1"]
        runs: list = []
        real = pipeline.process_item
        monkeypatch.setattr(pipeline, "process_item", lambda *a, **k: runs.append(1) or real(*a, **k))
        publisher.write.side_effect = errors.plex_busy_error(121)
        job_id = self._job(setup, publishers)

        assert publisher.write.call_count == 4
        assert runs == []  # a held file goes back to the checking stage, which needs no worker
        [row] = engine.jm.get_file_results(job_id)
        [server] = row["servers"]
        assert server["reason_code"] == PLEX_DB_BUSY
        assert server.get("message", row["reason"]).endswith("; this job tries again after its other files")
        assert _outcome(engine.jm, job_id) == {"failed": 1}
        lines = self._hold_lines(engine.jm, job_id)
        assert [line[-len("(try 1 of 3)") :] for line in lines] == ["(try 1 of 3)", "(try 2 of 3)", "(try 3 of 3)"]
        (retry,) = self._retries(engine.jm)
        assert (retry.config["retry_attempt"], retry.config["file_paths"]) == (1, [setup.path])

    @pytest.mark.parametrize("why", ["retries-off", "past-the-cap"])
    def test_no_hold_when_retries_off_or_past_cap(self, engine, setup, monkeypatch, why):
        if why == "retries-off":
            engine.settings["webhook_retry_count"] = 0
        else:
            monkeypatch.setattr(job_runner, "MAX_RETRY_FILES", 0)
        _, publishers = setup.make([("plex-1", ServerType.PLEX)])
        publisher = publishers["plex-1"]
        busy = errors.plex_busy_error(121)
        publisher.write.side_effect = busy
        job_id = self._job(setup, publishers)
        assert publisher.write.call_count == 1
        [row] = engine.jm.get_file_results(job_id)
        assert row["servers"][0]["message"] == str(busy)
        assert self._hold_lines(engine.jm, job_id) == []

    def test_success_after_hold_releases_promise(self, engine, setup, contexts):
        _, publishers = setup.make([("plex-1", ServerType.PLEX)])
        built = contexts()
        publisher = publishers["plex-1"]

        def busy_once(*args, **kwargs):
            publisher.write.side_effect = publisher.succeed
            raise errors.plex_busy_error(121)

        publisher.write.side_effect = busy_once
        job_id = self._job(setup, publishers)
        assert publisher.write.call_count == 2
        assert _outcome(engine.jm, job_id) == {"markers_published": 1}
        assert len(engine.jm.get_file_results(job_id)) == 1
        assert built[-1].busy_promised() == set()
        assert self._retries(engine.jm) == []

    def test_forced_job_does_not_detect_twice(self, engine, setup):
        _, publishers = setup.make([("plex-1", ServerType.PLEX)])
        publisher = publishers["plex-1"]
        self._job(setup, publishers)  # the markers store knows the file, so only force reads it again

        def busy_once(*args, **kwargs):
            publisher.write.side_effect = publisher.succeed
            raise errors.plex_busy_error(121)

        publisher.write.side_effect = busy_once
        probes: list = []
        publisher.write.reset_mock()
        job_id = self._job(setup, publishers, source="inspector", probe=probes, force=True)
        assert publisher.write.call_count == 2
        assert probes == [1]
        assert _outcome(engine.jm, job_id) == {"markers_up_to_date": 1}

    @pytest.mark.parametrize("replaced", ["before-the-job", "while-held"])
    def test_a_replaced_file_published_after_a_hold_still_gets_its_later_check(self, engine, setup, replaced):
        _, publishers = setup.make([("plex-1", ServerType.PLEX)])
        publisher = publishers["plex-1"]
        if replaced == "before-the-job":
            self._job(setup, publishers)  # the store knows the file as it was

        def replace() -> None:
            with open(setup.path, "ab") as handle:
                handle.write(b"new")

        def busy_once(*args, **kwargs):
            publisher.write.side_effect = publisher.succeed
            if replaced == "while-held":
                replace()
            raise errors.plex_busy_error(121)

        if replaced == "before-the-job":
            replace()
        publisher.write.side_effect = busy_once
        with (
            patch.object(job_runner, "_queue_verify") as verify,
            patch.object(pipeline, "publish_to", wraps=pipeline.publish_to) as published,
        ):
            job_id = self._job(setup, publishers)
        assert published.call_count == 2
        [row] = engine.jm.get_file_results(job_id)
        assert row["servers"][0][VERIFY_LATER] is True
        assert verify.call_args.args[2] == {setup.path}

    def test_held_file_counted_once_in_decided_by(self, engine, setup):
        _, publishers = setup.make([("plex-1", ServerType.PLEX), ("jf-1", ServerType.JELLYFIN)])
        plex = publishers["plex-1"]

        def busy_once(*args, **kwargs):
            plex.write.side_effect = plex.succeed
            raise errors.plex_busy_error(121)

        plex.write.side_effect = busy_once
        job_id = self._job(setup, publishers)
        job = engine.jm.get_job(job_id)
        assert job.progress.marker_sources == {"intro": {"chapters": 1}, "credits": {"chapters": 1}}
        assert _outcome(engine.jm, job_id) == {"markers_published": 1}
        # The server written before the hold still counts as written, not as found up to date by the last run.
        [row] = engine.jm.get_file_results(job_id)
        assert {s["id"]: s["status"] for s in row["servers"]} == {
            "plex-1": "markers_written",
            "jf-1": "markers_written",
        }
        assert {p["server_id"]: p["counts"] for p in job.publishers} == {
            "plex-1": {"markers_written": 1},
            "jf-1": {"markers_written": 1},
        }
        assert publishers["jf-1"].write.call_count == 1

    TWO_SERVERS = (("jf-1", ServerType.JELLYFIN), ("plex-1", ServerType.PLEX))

    @pytest.fixture
    def lock_taken(self, monkeypatch, request):
        """An event and a list. Once the event is set, another job's worker run takes the file as soon as this job's run
        lets go of it, and lets go once a run of this job on a worker was turned away. The list gets one entry per turn
        away."""
        taken, turned_away = threading.Event(), []
        real = pipeline.file_run_lock
        real_process = pipeline.process_item
        other: list = []

        def let_go() -> None:
            while other:
                other.pop().__exit__(None, None, None)

        def take(path) -> None:
            # A worker run holds both of the file's locks.
            for held_by_them in (pipeline_item.WORKER_RUNS.hold(path), pipeline_item.PATH_LOCKS.hold(path)):
                held_by_them.__enter__()
                other.insert(0, held_by_them)

        @contextmanager
        def lock(path, **kwargs):
            with real(path, **kwargs) as held:
                yield held
            if held and taken.is_set() and not other:
                take(path)

        def process(*args, **kwargs):
            try:
                return real_process(*args, **kwargs)
            except FileMustWait:
                turned_away.append(1)
                taken.clear()
                let_go()
                raise

        monkeypatch.setattr(pipeline, "file_run_lock", lock)
        monkeypatch.setattr(pipeline, "process_item", process)
        request.addfinalizer(let_go)
        return taken, turned_away

    @staticmethod
    def _unreadable(monkeypatch, *, once: bool = False) -> threading.Event:
        """Once set, the next run can't stat the file (every later one, unless ``once``)."""
        broken = threading.Event()
        real = os.stat

        def stat(path, *args, **kwargs):
            if broken.is_set() and sys._getframe(1).f_code.co_name == "_identify":
                if once:
                    broken.clear()
                raise PermissionError(13, "Permission denied")
            return real(path, *args, **kwargs)

        monkeypatch.setattr(os, "stat", stat)
        return broken

    def _busy_then(self, publisher, after) -> None:
        """Plex's write gives up on the database, then ``after`` happens; later writes succeed unless it says not."""

        def busy_once(*args, **kwargs):
            publisher.write.side_effect = publisher.succeed
            after()
            raise errors.plex_busy_error(121)

        publisher.write.side_effect = busy_once

    def _assert_counted_once(self, engine, job_id, built, outcome: FileOutcome) -> dict:
        """The job counted the one file once, and the write that happened once."""
        job = engine.jm.get_job(job_id)
        assert _outcome(engine.jm, job_id) == {outcome.value: 1}
        assert (job.progress.processed_items, job.progress.total_items) == (1, 1)
        assert job.progress.marker_sources == {"intro": {"chapters": 1}, "credits": {"chapters": 1}}
        assert built[-1]._sent["JF-1"] == 1
        [row] = engine.jm.get_file_results(job_id)
        assert {p["server_id"]: sum(p["counts"].values()) for p in job.publishers} == {"jf-1": 1, "plex-1": 1}
        return row

    @pytest.mark.parametrize("holds", ["left", "used-up"])
    def test_a_rerun_with_nothing_of_its_own_keeps_the_held_result(self, engine, setup, contexts, monkeypatch, holds):
        _, publishers = setup.make(list(self.TWO_SERVERS))
        built = contexts()
        plex = publishers["plex-1"]
        event = self._unreadable(monkeypatch, once=holds == "left")
        self._busy_then(plex, event.set)
        job_id = self._job(setup, publishers)

        lines = self._hold_lines(engine.jm, job_id)
        if holds == "left":
            assert [line[-len("(try 2 of 3)") :] for line in lines] == ["(try 1 of 3)", "(try 2 of 3)"]
            row = self._assert_counted_once(engine, job_id, built, FileOutcome.PUBLISHED)
            assert {s["id"]: s["status"] for s in row["servers"]} == {
                "jf-1": "markers_written",
                "plex-1": "markers_written",
            }
            assert built[-1].busy_promised() == set()
            assert self._retries(engine.jm) == []
            return
        assert [line[-len("(try 1 of 3)") :] for line in lines] == ["(try 1 of 3)", "(try 2 of 3)", "(try 3 of 3)"]
        row = self._assert_counted_once(engine, job_id, built, FileOutcome.PARTLY_FAILED)
        servers = {s["id"]: s for s in row["servers"]}
        assert servers["jf-1"]["status"] == "markers_written"
        assert (servers["plex-1"]["status"], servers["plex-1"]["reason_code"]) == ("failed", PLEX_DB_BUSY)
        assert servers["plex-1"]["message"].endswith("; this job tries again after its other files")
        assert row["reason"].startswith("Couldn't read the file: PermissionError; ")
        assert built[-1].busy_promised() == {setup.path}
        (retry,) = self._retries(engine.jm)
        assert retry.config["file_paths"] == [setup.path]

    def test_a_held_file_another_job_then_takes_is_waited_for(self, engine, setup, contexts, lock_taken):
        _, publishers = setup.make(list(self.TWO_SERVERS))
        built = contexts()
        taken, turned_away = lock_taken
        self._busy_then(publishers["plex-1"], taken.set)
        job_id = self._job(setup, publishers)

        assert turned_away == [1]
        row = self._assert_counted_once(engine, job_id, built, FileOutcome.PUBLISHED)
        assert {s["id"]: s["status"] for s in row["servers"]} == {
            "jf-1": "markers_written",
            "plex-1": "markers_written",
        }
        assert built[-1].busy_promised() == set()
        assert self._retries(engine.jm) == []

    def test_a_file_gone_while_it_was_held_ends_not_found_and_gives_back_the_promise(self, engine, setup, contexts):
        _, publishers = setup.make(list(self.TWO_SERVERS))
        built = contexts()
        self._busy_then(publishers["plex-1"], lambda: os.remove(setup.path))
        job_id = self._job(setup, publishers)
        assert _outcome(engine.jm, job_id) == {FileOutcome.FILE_NOT_FOUND.value: 1}
        assert built[-1].busy_promised() == set()

    @pytest.mark.parametrize("when", ["while-held", "during-the-rerun"])
    def test_a_file_replaced_under_a_hold_says_what_happened_to_the_new_one(self, engine, setup, monkeypatch, when):
        _, publishers = setup.make(list(self.TWO_SERVERS))
        jellyfin, plex = publishers["jf-1"], publishers["plex-1"]
        replaced = threading.Event()

        def replace() -> None:
            with open(setup.path, "ab") as handle:
                handle.write(b"new")
            jellyfin.write.side_effect = errors.PublishError("Jellyfin refused it")
            replaced.set()

        if when == "while-held":
            self._busy_then(plex, replace)
        else:
            self._busy_then(plex, lambda: None)
            real = pipeline.identity_changed

            def changed(rec):
                if plex.write.call_count == 1 and not replaced.is_set():  # the rerun, before it publishes
                    replace()
                    return True
                return real(rec)

            monkeypatch.setattr(pipeline, "identity_changed", changed)
        job_id = self._job(setup, publishers)
        assert replaced.is_set()
        [row] = engine.jm.get_file_results(job_id)
        assert {s["id"]: s["status"] for s in row["servers"]} == {"jf-1": "failed", "plex-1": "markers_written"}

    def test_a_forced_file_held_by_a_worker_is_published_by_the_checking_stage(self, engine, setup, monkeypatch):
        detected: list = []
        _, publishers = setup.make([("plex-1", ServerType.PLEX)])
        factory = job_runner.build_context

        def build(**kwargs):
            ctx = factory(**kwargs)
            ctx.local_detectors = (
                LocalDetectorSpec(
                    Source.CREDITS_TEXT,
                    frozenset({MarkerType.CREDITS}),
                    lambda file, **kw: detected.append(file.canonical_path) or detector_answer(),
                ),
            )
            return ctx

        monkeypatch.setattr(job_runner, "build_context", build)
        runs: list = []
        real = pipeline.process_item
        monkeypatch.setattr(pipeline, "process_item", lambda *a, **k: runs.append(1) or real(*a, **k))
        publisher = publishers["plex-1"]
        self._busy_then(publisher, lambda: None)
        job_id = self._job(setup, publishers, source="inspector", force=True)
        assert (len(runs), detected) == (1, [setup.path])
        assert publisher.write.call_count == 2
        assert _outcome(engine.jm, job_id) == {FileOutcome.PUBLISHED.value: 1}

    @staticmethod
    def _credit_text_reads_every_answer(monkeypatch, *, fails: bool = False) -> None:
        """Gives the job a credit text read that follows the publish of what chapters decided; ``fails``: it never has
        an answer, so every run of the file publishes before it again."""

        def detect(file, **kwargs):
            if fails:
                raise DetectorUnavailableError("no answer")
            return detector_answer()

        factory = job_runner.build_context

        def build(**kwargs):
            ctx = factory(**kwargs)
            ctx.local_detectors = (
                LocalDetectorSpec(
                    Source.CREDITS_TEXT, frozenset({MarkerType.CREDITS}), detect, reads_every_answer=True
                ),
            )
            return ctx

        monkeypatch.setattr(job_runner, "build_context", build)

    @pytest.mark.parametrize("plex_answers", ["written", "still-busy"])
    def test_what_a_rerun_published_before_the_read_is_the_files_result(
        self, engine, setup, contexts, monkeypatch, lock_taken, plex_answers
    ):
        _, publishers = setup.make(list(self.TWO_SERVERS))
        self._credit_text_reads_every_answer(monkeypatch, fails=True)
        built = contexts()
        plex = publishers["plex-1"]
        taken, turned_away = lock_taken

        def write(*args, **kwargs):
            # The first run's publish before the read and its worker's meet a busy Plex; the third is the rerun's.
            if plex.write.call_count == 3:
                taken.set()
                if plex_answers == "written":
                    return plex.succeed(*args, **kwargs)
            raise errors.plex_busy_error(121)

        plex.write.side_effect = write
        job_id = self._job(setup, publishers)

        assert turned_away == [1]
        # Busy twice before the rerun's write; while Plex stays busy, the worker and each later hold write again.
        assert plex.write.call_count == (3 if plex_answers == "written" else 9)
        [row] = engine.jm.get_file_results(job_id)
        servers = {s["id"]: s for s in row["servers"]}
        assert servers["jf-1"]["status"] == "markers_written"
        lines = self._hold_lines(engine.jm, job_id)
        if plex_answers == "written":
            assert len(lines) == 1
            assert servers["plex-1"]["status"] == "markers_written"
            assert _outcome(engine.jm, job_id) == {FileOutcome.PUBLISHED.value: 1}
            assert built[-1].busy_promised() == set()
            assert self._retries(engine.jm) == []
        else:
            assert [line[-len("(try 1 of 3)") :] for line in lines] == ["(try 1 of 3)", "(try 2 of 3)", "(try 3 of 3)"]
            assert servers["plex-1"]["reason_code"] == PLEX_DB_BUSY
            assert _outcome(engine.jm, job_id) == {FileOutcome.PARTLY_FAILED.value: 1}
            (retry,) = self._retries(engine.jm)
            assert retry.config["file_paths"] == [setup.path]
        assert built[-1]._sent["JF-1"] == 1

    def test_a_busy_publish_before_the_read_survives_the_wait_for_another_job(
        self, engine, setup, contexts, monkeypatch, lock_taken
    ):
        _, publishers = setup.make(list(self.TWO_SERVERS))
        self._credit_text_reads_every_answer(monkeypatch)
        built = contexts()
        taken, turned_away = lock_taken
        self._busy_then(publishers["plex-1"], taken.set)
        job_id = self._job(setup, publishers)

        assert turned_away == [1]
        assert self._hold_lines(engine.jm, job_id) == []  # Plex takes the write after the wait
        row = self._assert_counted_once(engine, job_id, built, FileOutcome.PUBLISHED)
        assert {s["id"]: s["status"] for s in row["servers"]} == {
            "jf-1": "markers_written",
            "plex-1": "markers_written",
        }
        assert self._retries(engine.jm) == []

    def test_a_held_files_rerun_waits_briefly_for_plex_until_its_last(self, engine, setup):
        _, publishers = setup.make([("plex-1", ServerType.PLEX)])
        publishers["plex-1"].write.side_effect = errors.plex_busy_error(121)
        with patch.object(pipeline, "publish_to", wraps=pipeline.publish_to) as published:
            self._job(setup, publishers)
        # All four on the checking stage, which gives the first and the last run the job's whole wait.
        assert [c.kwargs["brief_db_wait"] for c in published.call_args_list] == [False, True, True, False]

    def test_a_replacement_another_job_stored_first_says_what_happened_to_the_new_file(self, engine, setup):
        _, publishers = setup.make(list(self.TWO_SERVERS))
        jellyfin = publishers["jf-1"]

        def replaced_and_stored_elsewhere() -> None:
            with open(setup.path, "ab") as handle:
                handle.write(b"new")
            store_file(setup.store, setup.path)
            jellyfin.write.side_effect = errors.PublishError("Jellyfin refused it")

        self._busy_then(publishers["plex-1"], replaced_and_stored_elsewhere)
        job_id = self._job(setup, publishers)
        [row] = engine.jm.get_file_results(job_id)
        assert {s["id"]: s["status"] for s in row["servers"]} == {"jf-1": "failed", "plex-1": "markers_written"}

    def test_a_source_skipped_for_a_held_file_that_used_its_holds_up_is_counted_once(
        self, engine, setup, contexts, monkeypatch
    ):
        _, publishers = setup.make([("plex-1", ServerType.PLEX)])
        factory = job_runner.build_context
        refused = LookupResult("unavailable", detail="TheIntroDB rejected the API key", reason=Refusal.KEY_REFUSED)
        sources = [{"id": "chapters", "enabled": True}, {"id": "theintrodb", "enabled": True}]
        settings = load_global(validate_global({"sources": sources}, None)[0])

        def build(**kwargs):
            ctx = factory(**kwargs)
            ctx.settings, ctx.clients = settings, {"theintrodb": FakeClient(refused)}
            return ctx

        monkeypatch.setattr(job_runner, "build_context", build)
        built = contexts()
        publishers["plex-1"].write.side_effect = errors.plex_busy_error(121)
        job_id = self._job(setup, publishers, source="inspector", force=True)

        assert len(self._hold_lines(engine.jm, job_id)) == 3
        assert built[-1]._key_refused[Source.THEINTRODB][1] == 1

    @pytest.mark.parametrize("pin", ["plex-1", "emby-1", "jf-1"])
    def test_retry_publishes_only_to_pinned_server(self, engine, setup, pin):
        _, publishers = setup.make(
            [("plex-1", ServerType.PLEX), ("emby-1", ServerType.EMBY), ("jf-1", ServerType.JELLYFIN)]
        )
        pinned = publishers[pin]

        def busy_once(*args, **kwargs):
            pinned.write.side_effect = pinned.succeed
            raise errors.DatabaseBusyError("the database is busy; trying again on the next job")

        pinned.write.side_effect = busy_once
        job_id = self._job(setup, publishers, server_id=pin)
        assert pinned.write.call_count == 2
        for sid, publisher in publishers.items():
            if sid != pin:
                publisher.write.assert_not_called()
        [row] = engine.jm.get_file_results(job_id)
        assert [s["id"] for s in row["servers"]] == [pin]


class TestTwoJobsOnOneFile(_JobsThroughThePipeline):
    """A second job meets the file while the first job's worker is reading it."""

    @pytest.fixture
    def first(self, engine, setup, monkeypatch):
        """Job one, blocked in its read of the file; ``finish`` lets it end."""
        # Two workers: job one keeps one, so job two has one to be turned away by.
        get_settings_manager().set("worker_groups", groups_from_legacy({"cpu_threads": 2, "gpu_config": []}))
        _, publishers = setup.make([("plex-1", ServerType.PLEX)])
        started, release = threading.Event(), threading.Event()
        reads: list[str] = []

        def detect(file, **kwargs):
            reads.append(file.canonical_path)
            started.set()
            assert release.wait(30)
            return detector_answer()

        factory = job_runner.build_context

        def build(**kwargs):
            ctx = factory(**kwargs)
            ctx.local_detectors = (
                LocalDetectorSpec(
                    Source.CREDITS_TEXT, frozenset({MarkerType.CREDITS}), detect, reads_every_answer=True
                ),
            )
            return ctx

        monkeypatch.setattr(job_runner, "build_context", build)
        threads: dict[str, threading.Thread] = {}

        def start() -> str:
            job_id = triggers.create_intro_credits_job(
                library_name="x", priority=2, source="sonarr", file_paths=[setup.path]
            ).id
            threads[job_id] = threading.Thread(target=job_runner.run_intro_credits_job, args=(job_id,), daemon=True)
            threads[job_id].start()
            return job_id

        def end(job_id: str) -> None:
            threads[job_id].join(30)
            assert not threads[job_id].is_alive()

        probe, publisher = self._run_pipeline(publishers)
        with probe, publisher:
            job_id = start()
            assert started.wait(20)

            def finish() -> None:
                engine.jm.request_resume(job_id, only_paused_by_schedule=True)
                release.set()
                end(job_id)

            yield SimpleNamespace(id=job_id, start=start, end=end, finish=finish, reads=reads)
            finish()

    @staticmethod
    def _wait_until_held(job_id: str):
        from media_preview_generator.jobs.dispatcher import get_dispatcher

        def held() -> bool:
            tracker = get_dispatcher()._trackers.get(job_id)
            return tracker is not None and bool(tracker.held) and not tracker.active_processing

        wait_for(held, timeout=20, what="the second job to keep the file aside")
        return get_dispatcher()

    def _assert_up_to_date_after_one_read(self, engine, setup, first, second) -> None:
        job = engine.jm.get_job(second)
        assert (job.status, job.error) == (JobStatus.COMPLETED, None)
        assert _outcome(engine.jm, second) == {FileOutcome.UP_TO_DATE.value: 1}
        assert first.reads == [setup.path]
        assert self._retries(engine.jm) == []

    def test_the_second_job_waits_without_a_worker_and_finds_the_file_done(self, engine, setup, first):
        second = first.start()
        dispatcher = self._wait_until_held(second)

        tracker = dispatcher._trackers[second]
        assert tracker.progress_message() == "1 file waiting for another job · 0/1 completed"
        assert sum(1 for w in dispatcher.worker_pool.snapshot_workers() if w.is_busy) == 1  # job one's alone
        assert self._retries(engine.jm) == []

        first.finish()
        first.end(second)
        self._assert_up_to_date_after_one_read(engine, setup, first, second)

    def test_the_second_job_waits_behind_a_first_job_its_schedule_paused(self, engine, setup, first, monkeypatch):
        second = first.start()
        self._wait_until_held(second)
        looks: list = []
        real = pipeline_item.WORKER_RUNS.is_held
        monkeypatch.setattr(pipeline_item.WORKER_RUNS, "is_held", lambda key: looks.append(1) or real(key))

        assert engine.jm.request_pause(first.id, by_schedule=True)
        looks.clear()
        # The dispatch loop has looked again since the pause, and still keeps the file.
        wait_for(lambda: len(looks) >= 3, timeout=20, what="the second job to look at the file")
        assert engine.jm.get_job(second).status is JobStatus.RUNNING
        assert _outcome(engine.jm, second) == {}

        first.finish()
        first.end(second)
        self._assert_up_to_date_after_one_read(engine, setup, first, second)


class TestCheckServersThroughThePipeline(_JobsThroughThePipeline):
    """Check servers on the real runner and pipeline: only a server that dropped our markers is written again."""

    def _check_servers(self, engine, setup, monkeypatch, publishers):
        from media_preview_generator.markers import reconcile
        from media_preview_generator.markers.publishers.base import MarkerPublisher

        for pub in publishers.values():
            pub.shows_many.side_effect = lambda items, cancel_check=None, pub=pub: MarkerPublisher.shows_many(
                pub, items, cancel_check=cancel_check
            )
        monkeypatch.setattr(reconcile, "publisher_for", lambda server, cfg, **kw: publishers[cfg.id])
        monkeypatch.setattr(reconcile, "get_job_manager", lambda: engine.jm)
        monkeypatch.setattr("media_preview_generator.markers.store.get_marker_store", lambda: setup.store)
        monkeypatch.setattr(triggers, "markers_enabled_anywhere", lambda: True)
        queued = reconcile.run_markers_reconcile()
        assert queued.created
        job_runner.run_intro_credits_job(queued.job_id)
        return engine.jm.get_job(queued.job_id)

    def test_a_server_that_dropped_our_markers_gets_them_again_and_nothing_else_is_written(
        self, engine, setup, monkeypatch
    ):
        from media_preview_generator.plex_db.plan import Shown

        registry, publishers = setup.make([("plex-1", ServerType.PLEX), ("jf-1", ServerType.JELLYFIN)])
        first_patch, second_patch = self._run_pipeline(publishers)
        with first_patch, second_patch:
            first = triggers.create_intro_credits_job(library_name="TV", priority=2, source="manual",
                                                      file_paths=[setup.path]).id  # fmt: skip
            job_runner.run_intro_credits_job(first)
            assert _outcome(engine.jm, first) == {"markers_published": 1}

            jellyfin = publishers["jf-1"]
            jellyfin.shows.return_value = Shown.MISSING  # a Jellyfin rescan dropped the segments

            def rewrite(item_id, markers, **kwargs):
                return jellyfin.answer(jellyfin.project(markers))  # changed: the plugin serves them again

            jellyfin.write.side_effect = rewrite
            job = self._check_servers(engine, setup, monkeypatch, publishers)

        assert job.library_name == "Intro & Credits · Check servers" and job.priority == 3
        assert job.status is JobStatus.COMPLETED and job.error is None  # a warning would be kept in error
        assert _outcome(engine.jm, job.id) == {"markers_published": 1}
        [row] = engine.jm.get_file_results(job.id)
        assert row["file"] == setup.path
        assert {s["id"]: s["status"] for s in row["servers"]} == {
            "plex-1": "markers_up_to_date",
            "jf-1": "markers_written",
        }
        assert publishers["plex-1"].write.call_count == 1
        assert publishers["jf-1"].write.call_count == 2
        assert publishers["jf-1"].write.call_args.args[0] == "item-jf-1"
        assert {j.id for j in engine.jm.get_all_jobs()} == {job.id, first}  # no retry, no verify

    @pytest.mark.parametrize("case", ["server-confirms-it-is-gone", "lookup-failed", "cancelled-after-confirming"])
    def test_an_item_the_server_dropped_leaves_check_servers_only_once_the_server_confirms_it(
        self, engine, setup, monkeypatch, case
    ):
        from media_preview_generator.plex_db.plan import Shown

        registry, publishers = setup.make([("plex-1", ServerType.PLEX), ("jf-1", ServerType.JELLYFIN)])
        first_patch, second_patch = self._run_pipeline(publishers)
        with first_patch, second_patch:
            first = triggers.create_intro_credits_job(library_name="TV", priority=2, source="manual",
                                                      file_paths=[setup.path]).id  # fmt: skip
            job_runner.run_intro_credits_job(first)
            # Jellyfin no longer lists the file; its old item reads back empty.
            publishers["jf-1"].shows.return_value = Shown.MISSING
            registry.get("jf-1").resolve_remote_path_to_item_id.return_value = None
            if case == "lookup-failed":
                publishers["jf-1"].item_missing.side_effect = TimeoutError("read timed out")
            elif case == "cancelled-after-confirming":

                def confirmed_then_cancelled(item_id):
                    (running,) = [j for j in engine.jm.get_running_jobs() if j.config.get("reconcile")]
                    engine.jm.request_cancellation(running.id)
                    return True

                publishers["jf-1"].item_missing.side_effect = confirmed_then_cancelled
            else:
                publishers["jf-1"].item_missing.return_value = True
            job = self._check_servers(engine, setup, monkeypatch, publishers)
            [row] = engine.jm.get_file_results(job.id)
            assert {s["id"]: (s["status"], s.get("reason_code")) for s in row["servers"]} == {
                "plex-1": ("markers_up_to_date", None),
                "jf-1": ("markers_waiting", "not_in_library"),
            }
            publishers["jf-1"].item_missing.assert_called_once_with("item-jf-1")
            # The confirmed file's retry keeps the run's row pending in its retry chain.
            assert (
                job.status
                is {
                    "server-confirms-it-is-gone": JobStatus.PENDING,
                    "lookup-failed": JobStatus.COMPLETED,
                    "cancelled-after-confirming": JobStatus.CANCELLED,
                }[case]
            )
            status = setup.store.get_item_publish_state("jf-1", "item-jf-1").status
            # Marked gone only once its retry was queued: a cancelled run leaves it to be confirmed again.
            assert status == ("gone" if case == "server-confirms-it-is-gone" else "written")
            others = [j for j in engine.jm.get_all_jobs() if j.id not in {first, job.id}]
            if case == "server-confirms-it-is-gone":
                # The file gets the retry any job queues (Jellyfin may not have added its new item yet); the retry
                # lists the file, not Check servers' drift.
                (retry,) = others
                assert (retry.config["retry_attempt"], retry.config["file_paths"]) == (1, [setup.path])
                assert (retry.config["source"], retry.config.get("reconcile")) == ("reconcile", None)
                assert retry.config["parent_job_id"] == job.id
                # Only its retry is left, so it doesn't hold the next Check servers run back.
            else:
                assert others == []
            publishers["jf-1"].item_missing.side_effect = None
            publishers["jf-1"].item_missing.return_value = False
            again = self._check_servers(engine, setup, monkeypatch, publishers)
        assert again.status is JobStatus.COMPLETED and again.error is None
        listed_again = [] if case == "server-confirms-it-is-gone" else [setup.path]
        assert [r["file"] for r in engine.jm.get_file_results(again.id)] == listed_again
        assert publishers["jf-1"].write.call_count == 1

    def test_nothing_drifted_completes_at_once(self, engine, setup, monkeypatch):
        registry, publishers = setup.make([("jf-1", ServerType.JELLYFIN)])
        first_patch, second_patch = self._run_pipeline(publishers)
        with first_patch, second_patch:
            first = triggers.create_intro_credits_job(library_name="TV", priority=2, source="manual",
                                                      file_paths=[setup.path]).id  # fmt: skip
            job_runner.run_intro_credits_job(first)
            job = self._check_servers(engine, setup, monkeypatch, publishers)
        assert job.status is JobStatus.COMPLETED and job.error is None
        assert engine.jm.get_file_results(job.id) == []
        logs = engine.jm.get_logs(job.id)
        assert any("INFO - Every server checked still shows what this app published" in line for line in logs), logs
        assert publishers["jf-1"].write.call_count == 1


class TestGoneFromDiskThroughThePipeline(_JobsThroughThePipeline):
    """A file missing from disk, on the real runner and pipeline, as previews treat it (``source_replaced_reason``).

    Sonarr replaced a file with a new release. The preview job counted the
    old path "Gone from disk"; the Intro & Credits follow-up ran three retries over 16 minutes and ended in two red jobs
    and an ERROR. A file a newer one replaced in its folder now ends "Gone from disk" with no retry and the job green;
    one with no replacement keeps today's retry (a webhook's file may still be copying) or today's "not found" (a scan).
    """

    STALE_NAME = "Rick and Morty (2013) - S01E01 - Pilot-CAKES.mkv"

    def _job(self, engine, monkeypatch, path, source):
        """Queue and run a webhook job naming ``path``, or a library scan whose listing returns it."""
        if source == "sonarr":
            job_id = triggers.create_intro_credits_job(
                library_name="x", priority=2, source="sonarr", file_paths=[path]
            ).id
        else:
            from media_preview_generator.jobs import orchestrator

            listed = MagicMock(
                side_effect=lambda candidates, **kw: ([(candidates[0], ProcessableItem(path, "plex-1"))], [])
            )
            monkeypatch.setattr(orchestrator, "enumerate_items_for_servers", listed)
            job_id = triggers.create_intro_credits_job(
                library_name="TV Shows",
                priority=3,
                source="schedule",
                libraries=[{"server_id": "plex-1", "library_id": "1"}],
            ).id
        job_runner.run_intro_credits_job(job_id)
        return job_id

    @pytest.mark.parametrize("source", ["sonarr", "schedule"], ids=["webhook", "scan"])
    def test_a_file_a_newer_file_replaced_ends_gone_from_disk_with_no_retry_and_the_job_green(
        self, engine, setup, monkeypatch, source
    ):
        _, publishers = setup.make([("plex-1", ServerType.PLEX)])
        # The newer release (setup.path) sits in the folder; the path the job names is the old one Sonarr deleted.
        stale = os.path.join(os.path.dirname(setup.path), self.STALE_NAME)
        first_patch, second_patch = self._run_pipeline(publishers)
        with first_patch, second_patch:
            job_id = self._job(engine, monkeypatch, stale, source)

        assert _outcome(engine.jm, job_id) == {"skipped_source_gone": 1}
        [row] = engine.jm.get_file_results(job_id)
        assert (row["file"], row["outcome"], row["reason"]) == (
            stale,
            "skipped_source_gone",
            "Skipped: replaced by a newer file (Rick and Morty (2013) - S01E01 - Pilot.mkv)",
        )
        assert self._retries(engine.jm) == []
        job = engine.jm.get_job(job_id)
        assert (job.status, job.error) == (JobStatus.COMPLETED, None)
        assert job.config.get("last_outcome") is None  # no retry chain was ever started
        publishers["plex-1"].write.assert_not_called()
        logs = engine.jm.get_logs(job_id)
        assert any("INFO - Done: 1 file" in line and "1 gone from disk" in line for line in logs), logs
        assert not any("ERROR" in line or "not on disk" in line for line in logs), logs
        # One compact line for the file; the app log's longer account stays out of the job's log.
        messages = [line.split("] ", 1)[1] for line in logs]
        assert (
            "INFO - Rick and Morty (2013) S01E01: Skipped: replaced by a newer file (Rick and Morty (2013) - S01E01 - "
            "Pilot.mkv)"
        ) in messages, logs
        assert not any("Source file" in line for line in logs), logs

    def test_a_webhook_file_a_newer_file_replaces_while_it_waits_ends_the_chain_green(self, engine, setup, monkeypatch):
        _, publishers = setup.make([("plex-1", ServerType.PLEX)])
        newer = setup.path + ".partial"  # the newer release is still copying in under a temporary name
        os.rename(setup.path, newer)
        stale = os.path.join(os.path.dirname(setup.path), self.STALE_NAME)
        first_patch, second_patch = self._run_pipeline(publishers)
        with first_patch, second_patch:
            first = self._job(engine, monkeypatch, stale, "sonarr")
            (retry,) = self._retries(engine.jm)
            os.rename(newer, setup.path)  # the import finished: the old file's place is taken
            self._run_retry(monkeypatch, retry)

        assert [r.id for r in self._retries(engine.jm)] == [retry.id]  # no second retry
        head = engine.jm.get_job(first)
        assert (head.status, head.error, head.config["last_outcome"]) == (JobStatus.COMPLETED, None, "completed")
        assert _outcome(engine.jm, first) == {"skipped_source_gone": 1}
        publishers["plex-1"].write.assert_not_called()

    def test_a_webhook_file_missing_for_good_still_retries_until_the_retries_run_out(self, engine, setup, monkeypatch):
        engine.settings["webhook_retry_count"] = 1
        _, publishers = setup.make([("plex-1", ServerType.PLEX)])
        os.remove(setup.path)  # nothing took its place: it may still be copying, so it is waited for
        first_patch, second_patch = self._run_pipeline(publishers)
        with first_patch, second_patch:
            first = self._job(engine, monkeypatch, setup.path, "sonarr")
            (retry,) = self._retries(engine.jm)
            self._run_retry(monkeypatch, retry)

        head = engine.jm.get_job(first)
        assert (head.status, head.config["last_outcome"]) == (JobStatus.FAILED, "exhausted")
        assert head.error == "1 file(s) still not on disk after 1 retry. Check the Files panel for the affected paths."
        assert _outcome(engine.jm, first) == {"skipped_file_not_found": 1}
        publishers["plex-1"].write.assert_not_called()

    def test_a_scan_file_missing_gets_no_retry_and_the_next_scan_publishes_it_once_it_is_back(
        self, engine, setup, monkeypatch
    ):
        _, publishers = setup.make([("plex-1", ServerType.PLEX)])
        away = setup.path + ".away"
        os.rename(setup.path, away)
        first_patch, second_patch = self._run_pipeline(publishers)
        with first_patch, second_patch:
            first = self._job(engine, monkeypatch, setup.path, "schedule")
            # A listing only names files the server already has: waiting won't bring one back, the next scan does.
            assert self._retries(engine.jm) == []
            job = engine.jm.get_job(first)
            assert _outcome(engine.jm, first) == {"skipped_file_not_found": 1}
            assert (job.status, job.error) == (
                JobStatus.FAILED,
                "All 1 file(s) weren't found on disk. See each file's reason in the Files panel.",
            )
            os.rename(away, setup.path)
            second = self._job(engine, monkeypatch, setup.path, "schedule")

        assert _outcome(engine.jm, second) == {"markers_published": 1}
        assert engine.jm.get_job(second).status is JobStatus.COMPLETED
        assert self._retries(engine.jm) == []
        assert publishers["plex-1"].write.call_count == 1


@pytest.mark.real_job_async
class TestRealJobThread:
    def test_job_holds_no_slot_once_submitted_so_a_high_job_starts_up_then_it_finishes(self, engine, monkeypatch):
        release_item = threading.Event()
        checked = []

        def check_fn(item, *, cancel_check=None):
            checked.append(item.canonical_path)
            if item.canonical_path.endswith("slow.mkv"):
                release_item.wait(10)
            return ItemOutcome("markers_published", "ok", [])

        handlers = KindHandlers(
            check_fn=check_fn,
            process_fn=lambda item, **kw: ItemOutcome("failed", "unexpected worker stage"),
            outcome_keys=("markers_published", "failed"),
            check_share=0.25,
        )
        monkeypatch.setattr(job_runner, "build_multi_server_registry", lambda: MagicMock())
        # The real job manager stores the context's counts on the job, so those have to be real.
        monkeypatch.setattr(
            job_runner,
            "build_context",
            lambda **kw: MagicMock(decided_by=DecidedByTally(), **{"take_missing.return_value": 0}),
        )
        monkeypatch.setattr(job_runner, "kind_handlers", lambda ctx: handlers)
        items = [ProcessableItem(f"/m/{name}.mkv", "") for name in ("a", "slow", "c")]
        monkeypatch.setattr(job_runner, "build_items", lambda cfg, **kw: (items, [], {}))

        job = triggers.create_intro_credits_job(library_name="real thread", priority=3, source="manual")
        jm, gate = engine.jm, engine.gate
        try:
            wait_for(lambda: "/m/slow.mkv" in checked, what="the job thread never dispatched")
            assert jm.get_job(job.id).status is JobStatus.RUNNING
            wait_for(lambda: gate.snapshot()[0] == 0, what="a submitted job kept its start-up slot")
            assert jm.request_pause(job.id)
            assert gate.acquire(1, cancel_check=lambda: False) is True  # a HIGH preview job starts up at once
            gate.release()
            release_item.set()
            assert jm.request_resume(job.id)
            wait_for(
                lambda: jm.get_job(job.id).status is JobStatus.COMPLETED, what=lambda: f"{jm.get_job(job.id).status}"
            )
        finally:
            release_item.set()
        assert _outcome(jm, job.id) == {"markers_published": 3}
        # The job is marked completed before its thread's teardown gives the slot back.
        wait_for(lambda: gate.snapshot()[0] == 0, what="the finished job kept its slot")
        assert sorted(r["file"] for r in jm.get_file_results(job.id)) == ["/m/a.mkv", "/m/c.mkv", "/m/slow.mkv"]
        wait_for(lambda: job.id not in admission._inflight_jobs)


class TestCreditTextOnTheWorkers:
    """Worker → pipeline → credit text detector on the real runner, gate, dispatcher and worker (the text is read on the
    worker's own GPU), a GPU decode failure reruns the file on the CPU in the same worker, and a cancel or a text
    detection failure gives every worker and job slot back. Only the decode (with its start-time probe) and the helper
    pool are faked (the frame and helper boundaries)."""

    @pytest.fixture
    def setup(self, engine, tmp_path, monkeypatch):
        import numpy as np

        from media_preview_generator.markers.credits import detector, frames

        folder = tmp_path / "tv" / "Rick and Morty (2013) {tvdb-275274}" / "Season 01"
        folder.mkdir(parents=True)
        media = folder / "Rick and Morty (2013) - S01E01 - Pilot.mkv"
        media.write_bytes(b"x" * 100)
        store = MarkerStore(str(tmp_path / "markers.db"))
        raw = {
            "detect": {"intro": False, "credits": True},
            "sources": [{"id": source, "enabled": source == "credits_text"} for source in (
                "chapters", "theintrodb", "introdb", "skipdb", "season_audio", "credits_text", "server_markers")],
        }  # fmt: skip
        settings = load_global(validate_global(raw, None)[0])
        registry = FakeRegistry({"plex-1": server_config("plex-1", ServerType.PLEX, root=str(tmp_path / "tv"))})
        publisher = ready_publisher()
        # One GPU worker and no CPU worker: the CPU rerun can only be that same worker's.
        groups = groups_from_legacy(
            {"cpu_threads": 0, "gpu_config": [{"device": "cuda:0", "name": "Test GPU", "workers": 1}]}
        )
        get_settings_manager().set("worker_groups", groups)
        config = SimpleNamespace(cpu_threads=0, gpu_threads=1, scan_workers=4, ffmpeg_path="ffmpeg")
        monkeypatch.setattr(job_runner, "load_config", lambda: config)
        selected = [("NVIDIA", "cuda:0", {"name": "Test GPU"})]
        for module in (job_runner, group_runtime):  # the pool's GPUs, and the ones the capacity check counts
            monkeypatch.setattr(module, "build_selected_gpus", lambda s, **kw: selected)
        monkeypatch.setattr(job_runner, "build_multi_server_registry", lambda: registry)
        monkeypatch.setattr(triggers, "start_intro_credits_job_async", lambda job_id: None)
        monkeypatch.setattr(job_runner, "start_intro_credits_job_async", lambda job_id: None)

        monkeypatch.setattr(job_runner, "build_context", _context_factory(store, settings, credit_text=True))
        decodes: list[tuple] = []
        effects: dict = {}

        def decode_rows(path, *, gpu, gpu_device_path, detect_boxes, cancel_check, **kwargs):
            decodes.append((gpu, gpu_device_path))
            effect = effects.get("gpu" if gpu else "cpu")
            if callable(effect):
                effect()
            elif isinstance(effect, BaseException):
                raise effect
            detect_boxes(np.zeros((1, frames.FRAME_H, frames.FRAME_W), np.uint8))
            # No credit roll in the tail ("nothing found"), unless a test hands this decoder frames of its own.
            return effects.get("gpu rows" if gpu else "cpu rows", [])

        pool = MagicMock()
        pool.detect_boxes.return_value = [()]
        monkeypatch.setattr(frames, "decode_rows", decode_rows)
        # The detector reads the container's start time and which packets its keyframe pass drops once per file before
        # its decodes: part of the faked decode.
        monkeypatch.setattr(frames, "container_start_s", lambda *args, **kwargs: 0.0)
        monkeypatch.setattr(frames, "keyframe_thinning", lambda *args, **kwargs: frames.KeyframeThinning())
        monkeypatch.setattr(detector, "get_textdet_pool", lambda: pool)
        yield SimpleNamespace(path=str(media), store=store, publisher=publisher, decodes=decodes, effects=effects,
                              pool=pool)  # fmt: skip
        store.close()

    def _run(self, engine, setup):
        with (
            patch.object(pipeline, "probe_media", return_value=MediaProbe(DURATION, ())),
            patched_publisher_for(return_value=setup.publisher),
        ):
            job = triggers.create_intro_credits_job(library_name="TV", priority=2, source="manual",
                                                    file_paths=[setup.path])  # fmt: skip
            job_runner.run_intro_credits_job(job.id)
        return engine.jm.get_job(job.id)

    @staticmethod
    def _worker():
        from media_preview_generator.jobs.dispatcher import get_dispatcher

        (worker,) = get_dispatcher().worker_pool.snapshot_workers()
        return worker

    def _released(self, engine):
        worker = self._worker()
        return engine.gate.snapshot()[0] == 0 and wait_for(lambda: not worker.is_busy)

    def test_the_worker_reads_the_text_on_its_gpu(self, engine, setup):
        job = self._run(engine, setup)
        assert setup.decodes == [("NVIDIA", "cuda:0")]
        kwargs = setup.pool.detect_boxes.call_args.kwargs
        assert (kwargs["gpu"], kwargs["gpu_device_path"], kwargs["gpu_worker"]) == ("NVIDIA", "cuda:0", True)
        assert callable(kwargs["on_cpu"]) and callable(kwargs["cancel_check"])
        assert job.status is JobStatus.COMPLETED and _outcome(engine.jm, job.id) == {"markers_none": 1}
        assert self._worker().fallback_active is False
        assert self._released(engine)

    def test_a_gpu_decode_failure_reruns_the_file_on_the_cpu_in_the_same_worker(self, engine, setup):
        from media_preview_generator.marker_types import Source
        from media_preview_generator.markers.credits import detector_due, frames

        setup.effects["gpu"] = frames.GpuDecodeError("ffmpeg exited 1 decoding S01E01.mkv on the GPU")
        job = self._run(engine, setup)
        assert setup.decodes == [("NVIDIA", "cuda:0"), (None, None)]
        # Still a GPU worker's request with no GPU: its CPU text detection gets a helper of its own, not a CPU worker's.
        kwargs = setup.pool.detect_boxes.call_args.kwargs
        assert (kwargs["gpu"], kwargs["gpu_device_path"], kwargs["gpu_worker"]) == (None, None, True)
        worker = self._worker()
        assert worker.fallback_active is True and "exited 1" in worker.fallback_reason
        rec = setup.store.get_file(setup.path)
        assert setup.store.evidence_version(rec.id, Source.CREDITS_TEXT) == detector_due.CREDITS_TEXT_VERSION
        # Counted once, as the CPU rerun ended.
        assert job.status is JobStatus.COMPLETED and _outcome(engine.jm, job.id) == {"markers_none": 1}
        [row] = engine.jm.get_file_results(job.id)
        assert row["worker"] == "Test GPU · 1"
        assert self._released(engine)

    @pytest.mark.parametrize("rerun", [False, True], ids=["on-the-gpu", "cpu-rerun"])
    def test_the_job_log_gives_every_line_its_own_record_in_order(self, engine, setup, rerun):
        import re

        from media_preview_generator.markers.credits import frames

        if rerun:
            setup.effects["gpu"] = frames.GpuDecodeError("the GPU decoded no frames from S01E01.mkv")
        job = self._run(engine, setup)
        logs = engine.jm.get_logs(job.id)
        # Every entry is one record: its own time and level, then its message. A line after the file's first starts
        # with its title and " · ", so it can be told apart from another file's or worker's line interleaved with it.
        stamped = [
            re.fullmatch(r"\[\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\] (INFO|WARNING|ERROR) - (.*)", line) for line in logs
        ]
        assert all(stamped), logs
        messages = [match.group(2) for match in stamped]
        episode = "Rick and Morty (2013) S01E01"
        worker = "Test GPU · 1"
        # One start line replaces the runner's, the job manager's and the dispatcher's.
        assert messages[0] == f"Intro & Credits job {job.id[:8]} started: 1 file, manual run"
        assert not [m for m in messages if m.startswith(("Started job", "Dispatcher: submitted"))]
        reading = [f"{episode} · Reading credit text on the GPU (Test GPU)…"]
        if rerun:
            reading.append(
                f"{worker} couldn't process {setup.path} on the GPU and is retrying on CPU. "
                "Reason: the GPU decoded no frames from S01E01.mkv"
            )
            reading.append(f"{episode} · Reading credit text on the CPU…")
        start = messages.index(f"{episode}: checking credits")
        # Chapters is off here, so the file's lines go from its start straight to the worker.
        assert messages[start : start + 2 + len(reading)] == [
            f"{episode}: checking credits",
            f"{worker} picked up: {episode}, checking credits",
            *reading,
        ]
        assert re.fullmatch(rf"{re.escape(episode)} · Credit text: none found \([\d.]+ s\)", messages[-6]), messages
        assert messages[-5:-3] == [
            f"{episode} · Decided: credits nothing found",
            f"{episode} · [PLEX-1] Nothing to send",
        ]
        assert re.fullmatch(
            rf"{re.escape(worker)} completed: {re.escape(episode)} \(success"
            + (", rerun on the CPU" if rerun else "")
            + r", [\d.]+ s\)",
            messages[-3],
        )
        # The totals come after the file's lines, however the job log's queue was drained; the job manager's own
        # completion line stays last.
        assert messages[-2:] == [
            "Done: 1 file · 0 sent to PLEX-1 · 1 nothing found",
            f"Job {job.id} completed successfully",
        ]

    def test_a_file_cut_short_is_no_gpu_fallback_and_is_not_read_again(self, engine, setup, monkeypatch):
        # Most GPU->CPU fallbacks seen in production were files cut short, the GPU blamed for each.
        from media_preview_generator.marker_types import Source
        from media_preview_generator.markers.credits import detector_due, frames

        setup.effects["gpu"] = frames.GpuReadNothingError()
        measured = []
        monkeypatch.setattr(frames, "readable_video_s", lambda *a, **kw: measured.append(kw["from_s"]) or 600.0)
        job = self._run(engine, setup)
        # The GPU's reading, then the CPU's check of the same file in the same worker: no rerun of the whole file.
        assert setup.decodes == [("NVIDIA", "cuda:0"), (None, None)]
        assert measured == [DURATION / 1000 - frames.EPISODE_TAIL_S]
        worker = self._worker()
        assert (worker.fallback_active, worker.fallback_reason) == (False, None)
        rec = setup.store.get_file(setup.path)
        cut_short = "the file ends before its stated length (10:00 of 22:01 readable)"
        assert setup.store.get_detector_failure(rec.id, Source.CREDITS_TEXT) == cut_short
        # The file's own read failed and nothing was written: the file failed and says why, with no retry job.
        assert (job.status, job.error) == (JobStatus.FAILED, "All 1 file(s) failed. See the Files panel.")
        assert _outcome(engine.jm, job.id) == {"failed": 1}
        [row] = engine.jm.get_file_results(job.id)
        assert row["reason"].startswith(f"Couldn't read the credits: {cut_short}; ")
        assert [(r["id"], r["status"]) for r in row["servers"]] == [("plex-1", "failed")]
        assert self._released(engine)
        episode = "Rick and Morty (2013) S01E01"
        first = [line.split("] ", 1)[1] for line in engine.jm.get_logs(job.id)]
        assert f"INFO - {episode} · Credit text: {cut_short}" in first
        assert f"INFO - {episode} · [PLEX-1] Failed (Couldn't read the credits: {cut_short})" in first

        # The next scan of the same file: no worker, no decode; the recorded reason is kept, but the file isn't
        # counted failed again.
        again = self._run(engine, setup)
        assert setup.decodes == [("NVIDIA", "cuda:0"), (None, None)]
        assert measured == [DURATION / 1000 - frames.EPISODE_TAIL_S]
        assert again.status is not JobStatus.FAILED and _outcome(engine.jm, again.id).get("failed", 0) == 0
        assert any(cut_short in line for line in engine.jm.get_logs(again.id))
        # Nothing changed since, so the file still gets its full lines, not a decode.
        messages = [line.split("] ", 1)[1] for line in engine.jm.get_logs(again.id)]
        assert f"INFO - {episode}: checking credits" in messages
        assert f"INFO - {episode} · Credit text: {cut_short}" in messages
        assert f"INFO - {episode} · Decided: credits nothing found" in messages
        assert detector_due.credits_text_failed_here(rec, SimpleNamespace(store=setup.store)) is True

    def test_a_detector_stopped_by_a_siblings_folder_leaves_the_job_green(self, engine, setup):
        from media_preview_generator.markers.pipeline_context import DetectorUnavailableError

        # Season audio's listing error on other episodes' folders, as the detector raises it: not this file's read.
        setup.effects["gpu"] = DetectorUnavailableError("Season 02 can't be read")
        job = self._run(engine, setup)
        assert setup.decodes == [("NVIDIA", "cuda:0")]  # no CPU rerun: the GPU didn't fail
        assert job.status is JobStatus.COMPLETED and job.error is None
        assert _outcome(engine.jm, job.id) == {"markers_none": 1}
        [row] = engine.jm.get_file_results(job.id)
        assert "Couldn't read" not in (row["reason"] or "")
        assert [(r["id"], r["status"]) for r in row["servers"]] == [("plex-1", "markers_none")]
        messages = [line.split("] ", 1)[1] for line in engine.jm.get_logs(job.id)]
        assert (
            "INFO - Rick and Morty (2013) S01E01 · Credit text: no answer this time (Season 02 can't be read)"
            in messages
        )
        assert self._released(engine)

    def test_a_gpu_that_misses_frames_the_cpu_reads_is_a_gpu_fallback(self, engine, setup, monkeypatch):
        from media_preview_generator.markers.credits import frames

        setup.effects["gpu"] = frames.GpuReadNothingError()
        setup.effects["cpu rows"] = [(1000.0 + 2 * i, 0, 120.0, ()) for i in range(10)]  # frames, no credit roll
        measured = []
        monkeypatch.setattr(frames, "readable_video_s", lambda *a, **kw: measured.append(kw) or 600.0)
        job = self._run(engine, setup)
        assert setup.decodes[:2] == [("NVIDIA", "cuda:0"), (None, None)]
        assert all(device == (None, None) for device in setup.decodes[1:])  # the rest of it read on the CPU too
        assert measured == []
        worker = self._worker()
        assert worker.fallback_active is True
        assert worker.fallback_reason == (
            "The GPU read no frames in the end of Rick and Morty (2013) - S01E01 - Pilot.mkv, but the CPU did; its "
            "credits were read on the CPU"
        )
        assert job.status is JobStatus.COMPLETED and _outcome(engine.jm, job.id) == {"markers_none": 1}
        assert self._released(engine)
        import re

        credit_text = [line for line in engine.jm.get_logs(job.id) if "· Credit text: " in line]
        assert len(credit_text) == 1, credit_text
        assert re.search(
            r"· Credit text: none found \(read on the CPU after the GPU read nothing \([\d.]+ s in all\)\)$",
            credit_text[0],
        ), credit_text

    def test_text_detection_read_on_the_cpu_on_a_gpu_worker_shows_on_the_worker_row(self, engine, setup):
        # The GPU helper failed this request: the pool reads it on the CPU and says so through the worker's callback.
        def on_the_cpu(planes, **kwargs):
            kwargs["on_cpu"](
                "Credits read on the CPU: the GPU crashed (killed by SIGKILL) on this file. It's tried again shortly."
            )
            return [()] * len(planes)

        setup.pool.detect_boxes.side_effect = on_the_cpu
        job = self._run(engine, setup)
        assert setup.decodes == [("NVIDIA", "cuda:0")]  # the decode itself stayed on the GPU
        worker = self._worker()
        assert worker.fallback_active is True
        assert (
            worker.fallback_reason
            == "Credits read on the CPU: the GPU crashed (killed by SIGKILL) on this file. It's tried again shortly."
        )
        assert job.status is JobStatus.COMPLETED and _outcome(engine.jm, job.id) == {"markers_none": 1}
        assert self._released(engine)

    def test_a_cancel_during_the_decode_frees_the_worker_and_the_slot_without_a_cpu_rerun(self, engine, setup):
        from media_preview_generator.markers.credits import frames

        def cancel_then_stop():
            (running,) = engine.jm.get_running_jobs()
            engine.jm.request_cancellation(running.id)
            raise frames.DecodeCancelledError("cancelled while decoding S01E01.mkv")  # what run_decode then raises

        setup.effects["gpu"] = cancel_then_stop
        job = self._run(engine, setup)
        assert setup.decodes == [("NVIDIA", "cuda:0")]
        assert job.status is JobStatus.CANCELLED
        assert setup.publisher.write.call_count == 0
        assert self._released(engine)

    @pytest.mark.parametrize("where", ["gpu-helper", "cpu-helper-after-gpu-decode-failure"])
    def test_a_text_detection_failure_fails_the_file_unanswered_and_frees_every_slot(self, engine, setup, where):
        from media_preview_generator.marker_types import Source
        from media_preview_generator.markers.credits import frames
        from media_preview_generator.markers.credits.textdet_helper import TextDetUnavailableError

        # The pool itself moves a crashed GPU helper's device to the CPU; what reaches the detector is the CPU helper
        # failing too (``TextDetectorPool.detect_boxes``).
        setup.pool.detect_boxes.side_effect = TextDetUnavailableError("Text detection failed: the helper exited (-9)")
        if where != "gpu-helper":
            setup.effects["gpu"] = frames.GpuDecodeError("ffmpeg exited 1 decoding S01E01.mkv on the GPU")
        job = self._run(engine, setup)
        rec = setup.store.get_file(setup.path)
        assert setup.store.evidence_version(rec.id, Source.CREDITS_TEXT) is None  # asked again next run
        # Nothing written and the file's own read failed: the file failed and says why (no retry job: the next run
        # reads it again anyway).
        assert job.status is JobStatus.FAILED and _outcome(engine.jm, job.id) == {"failed": 1}
        [row] = engine.jm.get_file_results(job.id)
        failure = "Couldn't read the credits: Text detection failed: the helper exited (-9)"
        assert row["reason"].startswith(f"{failure}; ")
        assert [(r["id"], r["status"]) for r in row["servers"]] == [("plex-1", "failed")]
        assert f"INFO - Rick and Morty (2013) S01E01 · [PLEX-1] Failed ({failure})" in [
            line.split("] ", 1)[1] for line in engine.jm.get_logs(job.id)
        ]
        assert self._released(engine)


# Stands in for ffmpeg: notes its argv, then decodes until it is killed (luma frames for a rawvideo decode, nothing for
# a fingerprint). With the stop file there it fails at once, so a test's teardown can end whatever still runs.
_FAKE_FFMPEG = """#!{python}
import os, sys, time
here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, "started.log"), "a") as log:
    log.write(str(os.getpid()) + " " + " ".join(sys.argv[1:]) + "\\n")
if os.path.exists(os.path.join(here, "stop")):
    sys.exit(1)
if "rawvideo" in sys.argv:
    # Black NV12 frames: luma 0, chroma 128 (all-zero chroma is a GPU decode that lost the colours).
    frame = bytes({frame_bytes}) + bytes([128]) * ({frame_bytes} // 2)
    while True:
        sys.stdout.buffer.write(frame)
        sys.stdout.buffer.flush()
time.sleep(60)  # the test kills the process; this only bounds a leak
"""


class _Hold:
    """Holds the first thread that reaches it, once armed, until the test releases it: a step that doesn't look at the
    job's cancel meanwhile (an ffprobe, the worker picking the file up, a text detection helper starting)."""

    def __init__(self) -> None:
        self.armed = threading.Event()
        self.reached = threading.Event()
        self.released = threading.Event()
        self._lock = threading.Lock()

    def __call__(self) -> None:
        if not self.armed.is_set():
            return
        with self._lock:
            if self.reached.is_set():
                return
            self.reached.set()
        self.released.wait(30)


class TestACancelStopsTheFileWheneverItLands:
    """A cancel stops the file's work whenever it lands. The job's own thread ends as soon
    as the dispatcher lets go of a cancelled job, and its teardown clears the job's cancel flag while the file may still
    be running: a step that didn't look at the cancel in those milliseconds (a text detection helper starting on a fresh
    app, an ffprobe, the worker picking the file up) must still see it afterwards.

    Every cell holds the file at one step, lands the cancel as ``POST /api/jobs/<id>/cancel`` does, waits for the job's
    thread to end (the flag is gone from then on), and lets the file go on. Real runner, gate, dispatcher, worker,
    pipeline and detectors; only ffprobe, the server, text detection and the ffmpeg binary (a script that decodes until
    it is killed) are faked."""

    SOURCES = ("chapters", "theintrodb", "introdb", "skipdb", "season_audio", "credits_text", "server_markers")

    @pytest.fixture
    def lab(self, engine, tmp_path, monkeypatch):
        from media_preview_generator.markers.audio import end_picture, season, season_members
        from media_preview_generator.markers.credits import detector, frames
        from media_preview_generator.media.ffprobe import StreamStarts

        folder = tmp_path / "tv" / "Rick and Morty (2013) {tvdb-275274}" / "Season 01"
        folder.mkdir(parents=True)
        episodes = []
        for number in (1, 2, 3):
            media = folder / f"Rick and Morty (2013) - S01E{number:02d}.mkv"
            media.write_bytes(b"x" * (100 + number))
            episodes.append(str(media))
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        ffmpeg = bin_dir / "ffmpeg"
        ffmpeg.write_text(_FAKE_FFMPEG.format(python=sys.executable, frame_bytes=frames.FRAME_W * frames.FRAME_H))
        ffmpeg.chmod(0o755)
        db_path = str(tmp_path / "markers.db")
        store = MarkerStore(db_path)
        registry = FakeRegistry({"plex-1": server_config("plex-1", ServerType.PLEX, root=str(tmp_path / "tv"))})
        # One GPU worker and no CPU worker.
        config = SimpleNamespace(cpu_threads=0, gpu_threads=1, scan_workers=4, ffmpeg_path=str(ffmpeg))
        lab = SimpleNamespace(
            episodes=episodes, store=store, publisher=ready_publisher(), source="credits_text", hold=_Hold(),
            hold_at="", picked_up=[],
        )  # fmt: skip

        def settings():  # built at each job: a test sets ``lab.source`` after this fixture
            raw = {
                "detect": {"intro": lab.source == "season_audio", "credits": lab.source == "credits_text"},
                "sources": [{"id": source, "enabled": source == lab.source} for source in self.SOURCES],
            }
            return load_global(validate_global(raw, None)[0])

        def held_at(step):
            if lab.hold_at == step:
                lab.hold()

        def probe(path, **_kwargs):
            held_at("ffprobe")
            return MediaProbe(DURATION, ())

        real_log_pickup = pipeline.log_pickup

        def log_pickup(item, worker, *, ctx):
            lab.picked_up.append(item.canonical_path)
            held_at("pickup")
            real_log_pickup(item, worker, ctx=ctx)

        def detect_boxes(planes, **_kwargs):
            held_at("text detection")
            return [()] * len(planes)

        def read_text(planes, **_kwargs):
            held_at("card read")
            return [["The investigation is now closed."]] * len(planes)

        def frozen():
            held_at("decode poll")
            return False

        pool = MagicMock()
        pool.detect_boxes.side_effect = detect_boxes
        pool.read_text.side_effect = read_text
        monkeypatch.setattr(job_runner, "load_config", lambda: config)
        monkeypatch.setattr(
            job_runner, "build_selected_gpus", lambda s, **kw: [("NVIDIA", "cuda:0", {"name": "Test GPU"})]
        )
        monkeypatch.setattr(job_runner, "build_multi_server_registry", lambda: registry)
        monkeypatch.setattr(job_runner, "build_context", _context_factory(store, settings, credit_text=True))
        monkeypatch.setattr(job_runner, "run_detector_checks", lambda *args, **kwargs: None)
        # Every decode loop asks the job's freeze check once per poll: a poll held there hasn't looked at the cancel.
        monkeypatch.setattr(job_runner, "job_freeze_check", lambda jm, job_id: frozen)
        monkeypatch.setattr(triggers, "start_intro_credits_job_async", lambda job_id: None)
        monkeypatch.setattr(job_runner, "start_intro_credits_job_async", lambda job_id: None)
        monkeypatch.setattr(pipeline, "log_pickup", log_pickup)
        monkeypatch.setattr(pipeline, "probe_media", probe)
        monkeypatch.setattr(pipeline_server_markers, "publisher_for", lambda *args, **kwargs: lab.publisher)
        monkeypatch.setattr(pipeline_publish, "publisher_for", lambda *args, **kwargs: lab.publisher)
        monkeypatch.setattr(season_members, "probe_media", lambda path, **kwargs: MediaProbe(DURATION, ()))
        monkeypatch.setattr(season, "chromaprint_ffmpeg", lambda configured: configured)
        monkeypatch.setattr(end_picture, "stream_starts", lambda path, **kwargs: StreamStarts(0.0, 0.0))
        monkeypatch.setattr(frames, "container_start_s", lambda *args, **kwargs: 0.0)
        monkeypatch.setattr(frames, "keyframe_thinning", lambda *args, **kwargs: frames.KeyframeThinning())
        monkeypatch.setattr(detector, "get_textdet_pool", lambda: pool)

        def started() -> list[tuple[int, str]]:
            try:
                lines = (bin_dir / "started.log").read_text().splitlines()
            except FileNotFoundError:
                return []
            return [(int(pid), argv) for pid, _, argv in (line.partition(" ") for line in lines)]

        def snapshot() -> list[str]:
            db = sqlite3.connect(db_path)
            try:
                return list(db.iterdump())
            finally:
                db.close()

        lab.started, lab.snapshot = started, snapshot
        yield lab
        # Whatever a failing cell left running: nothing new decodes, what runs is killed, and the worker is let go.
        lab.hold.released.set()
        (bin_dir / "stop").touch()
        for pid, _argv in started():
            if is_running(pid):
                os.kill(pid, signal.SIGKILL)
        wait_for(lambda: not TestCreditTextOnTheWorkers._worker().is_busy, timeout=15)
        store.close()

    @staticmethod
    def _cancel_while_held(engine, lab, paths, *, hold_at, arm_on=None, before_cancel=None, before_release=None):
        """Run a job on its own thread, hold the file at ``hold_at``, land the cancel, and let the file go on once the
        job's thread has ended (``before_release`` runs just before, with the file still held). Returns the job and the
        markers database as it was when the cancel landed."""
        lab.hold_at = hold_at
        if arm_on is None:
            lab.hold.armed.set()
        job = triggers.create_intro_credits_job(library_name="TV", priority=2, source="manual", file_paths=paths)
        runner = threading.Thread(target=job_runner.run_intro_credits_job, args=(job.id,), daemon=True)
        runner.start()
        if arm_on is not None:
            wait_for(lambda: any(arm_on in argv for _pid, argv in lab.started()), what=lambda: f"{lab.started()}")
            lab.hold.armed.set()
        assert lab.hold.reached.wait(10), f"the file never reached the {hold_at}"
        if before_cancel is not None:
            before_cancel(job)
        stored = lab.snapshot()
        # POST /api/jobs/<id>/cancel
        engine.jm.cancel_job_if_active(job.id)
        runner.join(10)
        assert not runner.is_alive(), "the job's thread didn't end after the cancel"
        # The teardown cleared the job's cancel flag: from here on the file sees only what the dispatcher kept.
        assert engine.jm.is_cancellation_requested(job.id) is False
        if before_release is not None:
            before_release()
        lab.hold.released.set()
        return engine.jm.get_job(job.id), stored

    @staticmethod
    def _assert_stopped_with_nothing_kept(engine, lab, job, stored, *, decodes):
        worker = TestCreditTextOnTheWorkers._worker()
        wait_for(
            lambda: not worker.is_busy, timeout=5, what=lambda: f"the file ran on after the cancel: {lab.started()}"
        )
        assert len(lab.started()) == decodes, lab.started()
        assert not [pid for pid, _argv in lab.started() if is_running(pid)], "a decode outlived the cancel"
        assert lab.snapshot() == stored  # no answer, fingerprint, end picture or decision stored after the cancel
        assert lab.publisher.write.call_count == 0
        assert job.status is JobStatus.CANCELLED
        assert engine.gate.snapshot()[0] == 0

    def test_a_file_waiting_for_a_worker_when_the_cancel_lands_is_never_picked_up(self, engine, lab):
        # The only worker is held picking up the first episode while the second waits in the queue for it.
        from media_preview_generator.jobs.dispatcher import get_dispatcher

        # The two files are checked side by side, so either can reach the worker first.
        first, second, _third = lab.episodes
        queued: list[str] = []

        def other_queued(job):
            tracker = get_dispatcher()._trackers[job.id]
            wait_for(lambda: len(tracker.item_queue) == 1)
            queued.extend(item.canonical_path for item in tracker.item_queue)

        job, stored = self._cancel_while_held(engine, lab, [first, second], hold_at="pickup",
                                              before_cancel=other_queued)  # fmt: skip
        self._assert_stopped_with_nothing_kept(engine, lab, job, stored, decodes=0)
        assert len(queued) == 1 and lab.picked_up == [({first, second} - set(queued)).pop()]

    def test_a_cancel_as_the_worker_picks_the_file_up_starts_no_decode(self, engine, lab):
        job, stored = self._cancel_while_held(engine, lab, lab.episodes[:1], hold_at="pickup")
        self._assert_stopped_with_nothing_kept(engine, lab, job, stored, decodes=0)

    def test_a_cancel_during_the_chapters_step_stores_nothing_and_hands_no_worker_the_file(self, engine, lab):
        # The checking stage's ffprobe of the file: it runs before any worker has it.
        job, stored = self._cancel_while_held(engine, lab, lab.episodes[:1], hold_at="ffprobe")
        self._assert_stopped_with_nothing_kept(engine, lab, job, stored, decodes=0)
        assert lab.picked_up == []
        assert lab.store.get_file(lab.episodes[0]) is None

    @staticmethod
    def _decode_ends_while_held(lab):
        # The request is still busy (a helper starting takes 10-14 s): the decode must already be gone, not wait for it.
        def check():
            wait_for(
                lambda: not [pid for pid, _argv in lab.started() if is_running(pid)],
                timeout=3,
                what="the decode ran on while text detection was busy",
            )

        return check

    def test_a_cancel_while_a_fresh_apps_text_detection_helper_starts_stops_the_credit_text_decode(self, engine, lab):
        # The first text detection request of a fresh app waits for its helper to start and self-test (10-14 s): the
        # cancel lands there, just after the decode appears, and ffmpeg stops then, not after the request.
        job, stored = self._cancel_while_held(engine, lab, lab.episodes[:1], hold_at="text detection",
                                              before_release=self._decode_ends_while_held(lab))  # fmt: skip
        self._assert_stopped_with_nothing_kept(engine, lab, job, stored, decodes=1)
        assert "rawvideo" in lab.started()[0][1]

    def test_a_cancel_during_the_card_read_stops_its_decode_and_stores_nothing(self, engine, lab, monkeypatch):
        # Credit text v8 reads the card the credits start lands on: a full-size one-second decode whose frame goes to
        # the helper's reader. The roll's own readings are stood in for (a start on a dark card, and the card's 1 fps
        # rows), so the file's first decode is the card read, held in the reader when the cancel lands.
        from media_preview_generator.markers.credits import detector, detector_reads, frames

        start_s = DURATION / 1000 - 100
        card = ((30, 70, 290, 80),)
        found = detector_reads.CreditsTextResult(start_s, None, ((start_s, 1, 12.0, card),), (), (), ())
        monkeypatch.setattr(detector, "the_roll", lambda path, read: found)
        monkeypatch.setattr(frames, "decode_rows", lambda path, **kwargs: [
            (start_s + t, 1, 12.0, card) for t in range(5)
        ])  # fmt: skip
        job, stored = self._cancel_while_held(engine, lab, lab.episodes[:1], hold_at="card read",
                                              before_release=self._decode_ends_while_held(lab))  # fmt: skip
        self._assert_stopped_with_nothing_kept(engine, lab, job, stored, decodes=1)
        (read,) = [argv for _pid, argv in lab.started()]
        assert f"-ss {start_s + 2:.3f} -t 1.000" in read and "scale=1280:720" in read  # the card's read, full size

    def test_a_cancel_during_the_season_audio_fingerprint_stops_it(self, engine, lab):
        lab.source = "season_audio"
        job, stored = self._cancel_while_held(engine, lab, lab.episodes[:1], hold_at="decode poll",
                                              arm_on="chromaprint")  # fmt: skip
        self._assert_stopped_with_nothing_kept(engine, lab, job, stored, decodes=1)

    def test_a_cancel_during_the_end_picture_decode_stops_it(self, engine, lab, monkeypatch):
        # The season's fingerprints match on an intro in the first 30 s, so its end picture is decoded.
        from media_preview_generator.markers.audio import fingerprint
        from tests.markers.audio.helpers import early_points

        monkeypatch.setattr(fingerprint, "compute_fingerprint", lambda path, duration_ms, **kwargs: early_points(path))
        lab.source = "season_audio"
        job, stored = self._cancel_while_held(engine, lab, lab.episodes[:1], hold_at="decode poll", arm_on="rawvideo")
        self._assert_stopped_with_nothing_kept(engine, lab, job, stored, decodes=1)


class TestStopDuringAFile:
    def test_a_file_killed_by_the_stop_is_not_failed_and_its_job_is_revived(self, engine, monkeypatch):
        def check_fn(item, *, cancel_check=None):
            shutdown.request_shutdown()  # the stop signal reaches the app; the file's FFmpeg exits 255 with it
            return ItemOutcome("failed", "ffmpeg exited 255 decoding a.mkv: Exiting normally, received signal 15", [])

        handlers = KindHandlers(
            check_fn=check_fn,
            process_fn=lambda item, **kw: ItemOutcome("failed", "unexpected worker stage"),
            outcome_keys=("markers_published", "failed"),
        )
        monkeypatch.setattr(job_runner, "build_multi_server_registry", lambda: MagicMock())
        monkeypatch.setattr(
            job_runner,
            "build_context",
            lambda **kw: MagicMock(decided_by=DecidedByTally(), **{"take_missing.return_value": 0}),
        )
        monkeypatch.setattr(job_runner, "kind_handlers", lambda ctx: handlers)
        monkeypatch.setattr(job_runner, "build_items", lambda cfg, **kw: ([ProcessableItem("/m/a.mkv", "")], [], {}))
        monkeypatch.setattr(triggers, "start_intro_credits_job_async", lambda job_id: None)
        monkeypatch.setattr(job_runner, "start_intro_credits_job_async", lambda job_id: None)
        job = triggers.create_intro_credits_job(library_name="stopped", priority=3, source="manual")

        job_runner.run_intro_credits_job(job.id)

        stored = engine.jm.get_job(job.id)
        assert engine.jm.get_file_results(job.id) == []
        assert (stored.status, stored.error, stored.completed_at) == (JobStatus.RUNNING, None, None)
        engine.jm.close()
        shutdown._shutting_down = False
        restored = JobManager(config_dir=engine.jm.config_dir)
        try:
            assert [revived.id for revived in restored.requeue_interrupted_jobs()] == [job.id]
        finally:
            restored.close()


class TestRestartOfALargeJob:
    """A job remembers every file it finished, not only those its Files panel lists."""

    FILES = [f"/m/{name}.mkv" for name in "abcde"]

    @pytest.fixture
    def checked(self, engine, monkeypatch):
        """The files the job looked at, in order. The app stops while it looks at ``checked.stop_at``."""
        looked_at: list[str] = []

        def check_fn(item, *, cancel_check=None):
            if not shutdown.is_shutting_down():
                looked_at.append(item.canonical_path)
            if item.canonical_path == state.stop_at:
                shutdown.request_shutdown()
            if shutdown.is_shutting_down():
                return ItemOutcome("failed", "ffmpeg exited 255: received signal 15", [])
            return ItemOutcome("markers_published", "", [])

        state = SimpleNamespace(files=looked_at, stop_at=None)
        handlers = KindHandlers(
            check_fn=check_fn,
            process_fn=lambda item, **kw: ItemOutcome("failed", "unexpected worker stage"),
            outcome_keys=("markers_published", "failed"),
        )
        monkeypatch.setattr(JobManager, "FILE_RESULTS_PER_OUTCOME_CAP", 1)
        monkeypatch.setattr(job_runner, "build_multi_server_registry", lambda: MagicMock())
        monkeypatch.setattr(
            job_runner,
            "build_context",
            lambda **kw: MagicMock(decided_by=DecidedByTally(), **{"take_missing.return_value": 0}),
        )
        monkeypatch.setattr(job_runner, "kind_handlers", lambda ctx: handlers)
        monkeypatch.setattr(
            job_runner, "build_items", lambda cfg, **kw: ([ProcessableItem(path, "") for path in self.FILES], [], {})
        )
        monkeypatch.setattr(triggers, "start_intro_credits_job_async", lambda job_id: None)
        monkeypatch.setattr(job_runner, "start_intro_credits_job_async", lambda job_id: None)
        return state

    def _restart(self, engine, monkeypatch) -> JobManager:
        """A new job manager over the same config folder, as the next start makes; it revives the job."""
        engine.jm.close()
        reset_dispatcher()
        shutdown._shutting_down = False
        jm = engine.jm = JobManager(config_dir=engine.jm.config_dir)
        for module in (job_runner, lifecycle, triggers):
            monkeypatch.setattr(module, "get_job_manager", lambda: jm)
        monkeypatch.setattr("media_preview_generator.web.jobs.get_job_manager", lambda *a, **k: jm)
        jm.requeue_interrupted_jobs()
        return jm

    def test_each_restart_carries_on_where_the_job_stopped(self, engine, checked, monkeypatch):
        job_id = triggers.create_intro_credits_job(library_name="TV", priority=3, source="manual").id
        record = ledger_path(engine.jm.config_dir, job_id)

        for stop_at, looked_at in [("/m/c.mkv", self.FILES[:3]), ("/m/e.mkv", self.FILES[2:])]:
            checked.files.clear()
            checked.stop_at = stop_at
            job_runner.run_intro_credits_job(job_id)
            assert checked.files == looked_at
            assert record.exists()
            jm = self._restart(engine, monkeypatch)
        checked.files.clear()
        checked.stop_at = None
        job_runner.run_intro_credits_job(job_id)

        assert checked.files == ["/m/e.mkv"]
        job = jm.get_job(job_id)
        assert job.status is JobStatus.COMPLETED
        assert job.progress.outcome["markers_published"] == len(self.FILES)
        assert not record.exists()
