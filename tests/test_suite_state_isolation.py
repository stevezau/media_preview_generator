"""A test leaves none of the app's process-wide state behind for the next one (tests/conftest.py's autouse resets)."""

from __future__ import annotations

import ast
import threading
from pathlib import Path

import pytest

from media_preview_generator.config import Config
from media_preview_generator.job_kinds import JOB_KINDS
from media_preview_generator.jobs.admission import start_job_thread
from media_preview_generator.servers import plex_client
from media_preview_generator.web.jobs import JobManager
from tests.helpers.probe_run import run_probe

pytestmark = pytest.mark.tooling

# The second test runs right after the first in the same process, so what it sees is what the resets left.
PROBE = """
import os
import threading
import time

from media_preview_generator.gpu import cache, vulkan_probe
from media_preview_generator.inspector import lookups
from media_preview_generator.jobs import worker
from media_preview_generator.library_health import store as health_store
from media_preview_generator.markers import store as marker_store
from media_preview_generator.servers import plex_client, plex_scheduled_jobs
from media_preview_generator.web import (
    jobs,
    notifications,
    scheduler,
    settings_manager,
    webhook_batching,
    webhook_history,
)

left_behind = {}
DEFAULT_CONFIG_DIR = os.environ["CONFIG_DIR"]
TABLES = [
    plex_client._plex_outages,
    plex_client._unchecked_certificate_warned,
    plex_client._partial_scan_sent_at,
    plex_scheduled_jobs._cache,
    lookups._silent,
    worker._job_thread_to_job_id,
    webhook_batching._pending_timers,
    webhook_batching._pending_batches,
    webhook_batching._recent_dispatches,
    webhook_batching._import_file_events,
    webhook_history.webhook_history,
    notifications._SESSION_DISMISSED,
    notifications._LAST_MOUNT_ISSUES,
]


def singletons():
    return [
        scheduler.schedule_manager,
        jobs.job_manager,
        settings_manager._settings_manager,
        marker_store._store,
        health_store._default,
        cache._gpu_cache["result"],
        vulkan_probe._VULKAN_DEVICE_CACHE,
    ]


def test_first_leaves_everything_behind(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    left_behind["scheduler"] = scheduler.get_schedule_manager(config_dir=str(tmp_path))
    left_behind["scheduler"].start()
    jobs.get_job_manager(config_dir=str(tmp_path))
    settings_manager.get_settings_manager(str(tmp_path))
    marker_store.get_marker_store()
    health_store.default_store()
    cache._gpu_cache["result"] = [{"device": "cuda:0"}]
    vulkan_probe._VULKAN_DEVICE_CACHE = "llvmpipe (software)"
    left_behind["timer"] = threading.Timer(60, lambda: None)
    left_behind["timer"].start()
    for table in TABLES:
        if isinstance(table, dict):
            table["left"] = left_behind["timer"] if table is webhook_batching._pending_timers else time.monotonic()
        elif isinstance(table, set):
            table.add("left")
        else:
            table.append("left")
    with open(os.path.join(DEFAULT_CONFIG_DIR, "settings.json"), "w", encoding="utf-8") as saved:
        saved.write("{}")
    assert all(TABLES) and all(singletons())


def test_second_finds_nothing_of_it():
    assert [len(table) for table in TABLES] == [0] * len(TABLES)
    assert singletons() == [None] * len(singletons())
    assert not os.path.exists(os.path.join(DEFAULT_CONFIG_DIR, "settings.json"))
    assert left_behind["scheduler"].scheduler.running is False
    left_behind["timer"].join(5)
    assert not left_behind["timer"].is_alive()
"""

SHARED_APP_PROBE = """
from media_preview_generator.web import settings_manager

SHARED_FLASK_APP = True
seen = []


def test_first(client):
    seen.append(settings_manager._settings_manager)
    assert seen[0] is not None


def test_second():
    assert settings_manager._settings_manager is seen[0]
"""

# A dispatcher a test builds for itself and never shuts down, as when an assertion fails before its shutdown().
DISPATCHER_PROBE = """
from unittest.mock import MagicMock

from media_preview_generator.jobs.dispatcher import JobDispatcher

left_behind = []


def test_first_leaves_the_loop_running():
    dispatcher = JobDispatcher(MagicMock())
    dispatcher._ensure_dispatch_running()
    left_behind.append(dispatcher._dispatch_thread)
    assert left_behind[0].is_alive()


def test_second_finds_it_stopped():
    assert not left_behind[0].is_alive()
"""


@pytest.mark.parametrize(
    "probe",
    [PROBE, SHARED_APP_PROBE, DISPATCHER_PROBE],
    ids=["state-is-dropped", "a-shared-app-keeps-its-own", "a-tests-own-dispatcher-is-shut-down"],
)
def test_what_one_test_leaves_for_the_next(tmp_path, probe):
    assert "2 passed" in run_probe(tmp_path, probe)


@pytest.mark.parametrize("kind", JOB_KINDS)
def test_a_job_runners_thread_runs_inline(kind, tmp_path):
    manager = JobManager(config_dir=str(tmp_path))
    job = manager.create_job(kind=kind)
    ran_on = []
    start_job_thread(
        manager,
        job.id,
        lambda: ran_on.append(threading.current_thread()),
        name=f"run_job_{kind}_{job.id}",
        last_seen=job,
    )
    assert ran_on == [threading.current_thread()]


@pytest.fixture
def plex_credentials():
    """Stands in for the live-server suite's fixture of this name (tests/integration/conftest.py)."""
    return {}


def test_a_test_that_asks_for_the_live_plex_server_keeps_the_real_client(plex_credentials):
    assert plex_client.plex_server.__module__ == plex_client.__name__


def test_a_test_that_does_not_gets_a_stand_in():
    assert plex_client.plex_server(None).library.sections() == []


def test_mock_config_has_the_defaults_of_a_real_run_and_no_other_names(mock_config, tmp_path):
    assert isinstance(mock_config, Config)
    # A MagicMock answered these with something truthy, which made every library scan look like a webhook's job.
    assert (mock_config.webhook_source, mock_config.webhook_paths) == (None, None)
    assert not hasattr(mock_config, "no_such_setting")
    assert mock_config.tmp_folder.startswith(f"{tmp_path}/")
    assert mock_config.working_tmp_folder.startswith(f"{tmp_path}/")
    assert list(tmp_path.iterdir()) == []


def test_no_test_undoes_the_shared_monkeypatch():
    """``monkeypatch.undo()`` also takes back every autouse safety patch of conftest; ``monkeypatch.context()`` takes
    back only what was patched inside it."""
    tests = Path(__file__).parent
    offenders = [
        f"{path.relative_to(tests)}:{node.lineno}"
        for path in sorted(tests.rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Attribute) and node.attr == "undo" and getattr(node.value, "id", "") == "monkeypatch"
    ]
    assert offenders == []
