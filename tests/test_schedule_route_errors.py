"""Schedule and Pause schedule routes: what they answer when a change can't be saved or applied, and what they store."""

from __future__ import annotations

import threading
from unittest.mock import MagicMock

import pytest

from media_preview_generator.web.scheduler import ScheduleSaveError
from media_preview_generator.web.settings_manager import get_settings_manager

SHARED_FLASK_APP = "signed_in"

_UNWRITABLE = {"writable": False, "detail": "The config folder is read-only.", "hint": "Remove :ro."}
_SCHEDULE = {"name": "Nightly", "cron_expression": "0 3 * * *"}
_WINDOW = {"start": "08:00", "end": "17:00"}

WRITES = [
    ("POST", "/api/schedules", _SCHEDULE, "create_schedule"),
    ("PUT", "/api/schedules/x", {"name": "New"}, "update_schedule"),
    ("DELETE", "/api/schedules/x", None, "delete_schedule"),
    ("POST", "/api/schedules/x/enable", None, "enable_schedule"),
    ("POST", "/api/schedules/x/disable", None, "disable_schedule"),
    ("POST", "/api/schedules/x/run", None, "run_now"),
    ("POST", "/api/schedules/recover_from_backup", None, "recover_schedules_from_backup"),
    ("POST", "/api/quiet-hours", {"enabled": True, "windows": [_WINDOW]}, "apply_quiet_hours"),
]


@pytest.fixture
def manager(monkeypatch) -> MagicMock:
    manager = MagicMock()
    monkeypatch.setattr("media_preview_generator.web.routes.api_schedules.get_schedule_manager", lambda: manager)
    return manager


@pytest.fixture
def send(client, auth_headers):
    return lambda method, url, body=None: client.open(url, method=method, headers=auth_headers, json=body)


@pytest.mark.parametrize(
    ("method", "url", "body", "call"),
    WRITES
    + [
        ("PUT", "/api/schedules/builtin/library_health", {"enabled": False}, "apply_builtin_jobs"),
        ("POST", "/api/schedules/builtin/check_servers/run", None, "apply_builtin_jobs"),
    ],
)
def test_nothing_is_changed_while_the_config_folder_cannot_be_written(
    send, manager, monkeypatch, method, url, body, call
):
    monkeypatch.setattr("media_preview_generator.web.config_health.probe_config_health", lambda _dir: _UNWRITABLE)
    before = get_settings_manager().get_all()

    response = send(method, url, body)

    assert response.status_code == 503
    assert response.get_json()["hint"] == "Remove :ro."
    getattr(manager, call).assert_not_called()
    assert get_settings_manager().get_all() == before


@pytest.mark.parametrize(("method", "url", "body", "call"), WRITES)
@pytest.mark.parametrize(
    ("error", "status", "message"),
    [
        (Exception("(sqlite3.OperationalError) attempt to write a readonly database"), 503, "readonly database"),
        (ValueError("bad cron"), 400, "Invalid schedule parameters: bad cron"),
        (RuntimeError("database is locked"), 500, "Couldn't save the schedule: database is locked"),
    ],
    ids=["read-only-database", "bad-value", "anything-else"],
)
def test_every_write_route_answers_a_failed_write_the_same_way(
    send, manager, method, url, body, call, error, status, message
):
    getattr(manager, call).side_effect = error

    response = send(method, url, body)

    assert response.status_code == status
    if status == 503:
        assert response.get_json()["hint"]
    else:
        assert response.get_json() == {"error": message}


@pytest.mark.parametrize(("method", "url", "body", "call"), WRITES)
def test_a_schedules_file_that_refuses_the_save_answers_503_with_what_to_do(send, manager, method, url, body, call):
    message = "Couldn't save schedules to /config/schedules.json. Check that the config directory is writable."
    getattr(manager, call).side_effect = ScheduleSaveError(message)

    response = send(method, url, body)

    assert (response.status_code, response.get_json()) == (503, {"error": message})


@pytest.mark.parametrize(
    ("window", "error"),
    [
        ({"start": "08:00", "end": "25:00"}, "Window #1: end must be HH:MM from 00:00 to 23:59, got '25:00'"),
        ({"start": "8", "end": "09:00"}, "Window #1: start must be HH:MM from 00:00 to 23:59, got '8'"),
        ({"start": "8:00", "end": "09:00"}, "Window #1: start must be HH:MM from 00:00 to 23:59, got '8:00'"),
        ({"start": "08:00", "end": "08:00"}, "Window #1: start and end can't be the same time"),
    ],
)
@pytest.mark.parametrize("enabled", [True, False])
def test_a_bad_pause_window_is_refused_naming_its_field(send, window, error, enabled):
    response = send("POST", "/api/quiet-hours", {"enabled": enabled, "windows": [window]})

    assert (response.status_code, response.get_json()) == (400, {"error": error})


def test_a_pause_window_is_stored_in_its_normalised_form(send):
    window = {"start": " 08:05 ", "end": "17:00", "days": ["Fri", "mon"]}

    assert send("POST", "/api/quiet-hours", {"enabled": False, "windows": [window]}).status_code == 200

    assert get_settings_manager().get("quiet_hours")["windows"] == [
        {"start": "08:05", "end": "17:00", "days": ["mon", "fri"]}
    ]


@pytest.mark.parametrize(("sent", "stored"), [("false", False), ("true", True)])
def test_the_pause_switch_sent_as_text_is_read_as_its_word(send, sent, stored):
    assert send("POST", "/api/quiet-hours", {"enabled": sent, "windows": [_WINDOW]}).status_code == 200

    assert get_settings_manager().get("quiet_hours")["enabled"] is stored


@pytest.mark.parametrize(
    "body", [{"enabled": False}, {"enabled": True, "start": "08:00", "end": "17:00"}, {"window": []}]
)
def test_a_body_without_windows_is_refused_and_keeps_the_saved_ones(send, body):
    saved = {"enabled": True, "day_basis": "start", "windows": [{**_WINDOW, "days": ["mon"]}]}
    get_settings_manager().set("quiet_hours", saved)

    response = send("POST", "/api/quiet-hours", body)

    assert (response.status_code, response.get_json()) == (400, {"error": "windows must be a list"})
    assert get_settings_manager().get("quiet_hours") == saved


def test_the_pause_schedule_is_saved_and_applied_under_one_lock(send, manager):
    held: list[bool] = []

    def apply(qh: dict, *, drain: bool) -> None:
        assert drain is False

        def probe() -> None:
            lock = get_settings_manager()._lock
            got = lock.acquire(blocking=False)
            if got:
                lock.release()
            held.append(not got)

        thread = threading.Thread(target=probe)
        thread.start()
        thread.join()

    manager.apply_quiet_hours.side_effect = apply

    assert send("POST", "/api/quiet-hours", {"enabled": True, "windows": [_WINDOW]}).status_code == 200

    assert held == [True]


@pytest.mark.parametrize(
    ("paused_after", "starts"), [(False, True), (True, False)], ids=["pause-ended", "still-paused"]
)
def test_waiting_jobs_start_when_a_save_ends_the_pause(send, manager, monkeypatch, paused_after, starts):
    settings = get_settings_manager()
    settings.set_processing_pause_reason("quiet_hours", True)
    manager.apply_quiet_hours.side_effect = lambda qh, drain: settings.set_processing_pause_reason(
        "quiet_hours", paused_after
    )
    drain = MagicMock()
    monkeypatch.setattr("media_preview_generator.web.routes.job_runner.start_pending_jobs", drain)

    assert send("POST", "/api/quiet-hours", {"enabled": False, "windows": []}).status_code == 200

    assert drain.called is starts
