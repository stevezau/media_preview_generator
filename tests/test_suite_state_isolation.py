"""A test leaves none of the app's process-wide state behind for the next one (tests/conftest.py's autouse resets)."""

from __future__ import annotations

import pytest

from media_preview_generator.config import Config
from tests.helpers.probe_run import run_probe

pytestmark = pytest.mark.tooling

# The second test runs right after the first in the same process, so what it sees is what the resets left.
PROBE = """
import threading
import time

from media_preview_generator import plex_client
from media_preview_generator.gpu import vulkan_probe
from media_preview_generator.inspector import previews
from media_preview_generator.library_health import store as health_store
from media_preview_generator.markers import store as marker_store
from media_preview_generator.servers import plex_scheduled_jobs
from media_preview_generator.web import jobs, notifications, scheduler, settings_manager, webhooks
from media_preview_generator.web.routes import _helpers

left_behind = {}
TABLES = [
    plex_client._unreachable_plex_urls,
    plex_client._unchecked_certificate_warned,
    plex_client._partial_scan_sent_at,
    plex_scheduled_jobs._cache,
    previews._resting_since,
    webhooks._pending_timers,
    webhooks._pending_batches,
    webhooks._recent_dispatches,
    webhooks._import_file_events,
    webhooks._webhook_history,
    notifications._SESSION_DISMISSED,
]


def singletons():
    return [
        scheduler._schedule_manager,
        jobs._job_manager,
        settings_manager._settings_manager,
        marker_store._store,
        health_store._default,
        _helpers._gpu_cache["result"],
        vulkan_probe._VULKAN_DEVICE_CACHE,
    ]


def test_first_leaves_everything_behind(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr("media_preview_generator.web.auth.get_config_dir", lambda: str(tmp_path))
    left_behind["scheduler"] = scheduler.get_schedule_manager(config_dir=str(tmp_path))
    left_behind["scheduler"].start()
    jobs.get_job_manager(config_dir=str(tmp_path))
    settings_manager.get_settings_manager(str(tmp_path))
    marker_store.get_marker_store()
    health_store.default_store()
    _helpers._gpu_cache["result"] = [{"device": "cuda:0"}]
    vulkan_probe._VULKAN_DEVICE_CACHE = "llvmpipe (software)"
    left_behind["timer"] = threading.Timer(60, lambda: None)
    left_behind["timer"].start()
    for table in TABLES:
        if isinstance(table, dict):
            table["left"] = left_behind["timer"] if table is webhooks._pending_timers else time.monotonic()
        elif isinstance(table, set):
            table.add("left")
        else:
            table.append("left")
    assert all(TABLES) and all(singletons())


def test_second_finds_nothing_of_it():
    assert [len(table) for table in TABLES] == [0] * len(TABLES)
    assert singletons() == [None] * len(singletons())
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


@pytest.mark.parametrize("probe", [PROBE, SHARED_APP_PROBE], ids=["state-is-dropped", "a-shared-app-keeps-its-own"])
def test_what_one_test_leaves_for_the_next(tmp_path, probe):
    assert "2 passed" in run_probe(tmp_path, probe)


def test_mock_config_has_the_defaults_of_a_real_run_and_no_other_names(mock_config, tmp_path):
    assert isinstance(mock_config, Config)
    # A MagicMock answered these with something truthy, which made every library scan look like a webhook's job.
    assert (mock_config.webhook_source, mock_config.webhook_paths) == (None, None)
    assert not hasattr(mock_config, "no_such_setting")
    assert mock_config.tmp_folder.startswith(f"{tmp_path}/")
    assert mock_config.working_tmp_folder.startswith(f"{tmp_path}/")
    assert list(tmp_path.iterdir()) == []
