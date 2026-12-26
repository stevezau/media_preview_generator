"""Jobs, retry chains and fixtures shared by the ``start_job_async`` journeys."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from unittest.mock import patch

import pytest

from .waiting import patch_job_runner_sleep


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


@pytest.fixture()
def app(plex_emby_app):
    return plex_emby_app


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
    with patch("media_preview_generator.jobs.preview_wait.is_force_fire_now_set", return_value=True):
        yield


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
    from media_preview_generator.processing.failures import ProcessingResult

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
