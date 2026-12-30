"""``POST /api/__test/reset``, which the browser tests call between tests."""

from __future__ import annotations

import os

import pytest
from flask import Flask

from media_preview_generator.web import settings_manager
from media_preview_generator.web.routes import api_test


@pytest.fixture()
def config_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("MPG_TEST_RESET", "1")
    return tmp_path


def test_a_reset_deletes_the_schedules_and_the_stores(config_dir):
    names = ["schedules.json", "schedules.json.bak", "schedules.json.20260101-000000.bak"]
    names += ["markers.db", "markers.db-wal", "library_health.db", "library_health.db-wal"]
    for name in names:
        (config_dir / name).write_text("[]")
    (config_dir / "auth.json").write_text("{}")

    with Flask(__name__).test_request_context("/api/__test/reset", method="POST", json={}):
        response, status = api_test.__dict__["__test_reset"]()

    assert status == 200
    assert set(names) <= set(response.get_json()["deleted_files"])
    assert [name for name in names if os.path.exists(config_dir / name) and name.startswith("schedules")] == []
    assert (config_dir / "auth.json").exists()


def _reset(body: dict) -> dict:
    with Flask(__name__).test_request_context("/api/__test/reset", method="POST", json=body):
        response, status = api_test.__dict__["__test_reset"]()
    assert status == 200
    return response.get_json()


CLEARED = [
    "ScheduleManager",
    "JobManager",
    "JobGate",
    "Stores",
    "SettingsManager",
    "ScheduleManager:restarted",
    "WebhookState",
    "NotificationSession",
]


@pytest.mark.parametrize(
    ("body", "seeded"), [({}, []), ({"settings": {"setup_complete": True}}, ["SettingsManager:seeded"])]
)
def test_a_reset_runs_every_step_in_order(config_dir, body, seeded):
    answer = _reset(body)

    assert answer["errors"] == []
    assert answer["cleared_singletons"] == [*CLEARED, *seeded, "JobManager:rebuilt"]


def test_a_step_that_fails_is_reported_and_the_others_still_run(config_dir, monkeypatch):
    def broken() -> None:
        raise RuntimeError("stuck")

    monkeypatch.setattr("media_preview_generator.web.job_gate.reset_job_gate", broken)

    answer = _reset({})

    assert answer["errors"] == ["JobGate: RuntimeError: stuck"]
    assert answer["cleared_singletons"] == [name for name in [*CLEARED, "JobManager:rebuilt"] if name != "JobGate"]


def test_settings_read_during_a_reset_do_not_bring_the_old_ones_back(config_dir, monkeypatch):
    settings_manager.reset_settings_manager()
    settings_manager.get_settings_manager(str(config_dir)).complete_setup()
    # The app's background threads read settings at any moment, also halfway through a reset.
    monkeypatch.setattr("media_preview_generator.web.job_gate.reset_job_gate", settings_manager.get_settings_manager)

    answer = _reset({})

    assert answer["errors"] == []
    assert settings_manager.get_settings_manager().is_setup_complete() is False
