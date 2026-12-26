"""A retry keeps what its job asked for, and regenerates only what is missing."""

# ruff: noqa: F811 - imported fixtures

from __future__ import annotations

from unittest.mock import patch

import pytest

from media_preview_generator.jobs.run_result import RunResult
from media_preview_generator.jobs.start import start_job_async
from media_preview_generator.web.job_models import JobStatus
from media_preview_generator.web.jobs import get_job_manager
from tests.journeys.start_job_helpers import (  # noqa: F401 - fixtures
    LIBRARY,
    _all_resolved,
    _chain_env,
    _chain_head_id,
    _failing_dispatch,
    _instant_retry_countdown,
    _retries_of,
    app,
    no_retry_wait,
    owned_movies,
)

pytestmark = pytest.mark.journey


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
        from media_preview_generator.processing.publish_results import (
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
            return RunResult(outcome={"partly_failed": 1}, webhook_resolution=resolution)
        fixed = [{**row, "status": "published"} for row in rows]
        jm.record_file_result(head, local, "generated", "", "[GPU 0]", servers=fixed)
        return RunResult(outcome={"generated": 1}, webhook_resolution=_all_resolved(1, {local: sent}))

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
        return RunResult(outcome={"generated": 1}, webhook_resolution=resolution)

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
        return RunResult(outcome={}, webhook_resolution=_all_resolved(2))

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
