"""The schedules and quiet hours APIs."""

# ruff: noqa: F811 - imported fixtures

from unittest.mock import patch

import pytest

from tests.helpers.routes_app import (
    _api_headers,
    client,  # noqa: F401 - fixtures
)

SHARED_FLASK_APP = True


MODULE_APP_ENV = {"CONFIG_DIR": "{config_dir}", "WEB_AUTH_TOKEN": "test-token-12345678", "WEB_PORT": "8099"}


MODULE_APP_SETTINGS = {"setup_complete": True}


MODULE_APP_AUTH_TOKEN = "test-token-12345678"


# The api blueprint is exempt from CSRF; tests of the forms turn it on themselves.
MODULE_APP_CONFIG = {"WTF_CSRF_ENABLED": False}


# ---------------------------------------------------------------------------
# Schedules API
# ---------------------------------------------------------------------------


class TestQuietHoursAPI:
    """/api/quiet-hours GET + POST (multi-window)."""

    def test_get_returns_default_when_unset(self, client):
        resp = client.get("/api/quiet-hours", headers=_api_headers())
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["enabled"] is False
        assert body["windows"] == []
        # With no windows configured the dashboard badge MUST report False
        # (key-presence let a regression returning True here pass — the
        # badge would mis-render as "in quiet window" while no window was
        # actually defined).
        assert body["currently_in_quiet_window"] is False

    def test_post_multi_window_persists_and_round_trips(self, client):
        body = {
            "enabled": True,
            "windows": [
                {"start": "08:00", "end": "17:00", "days": ["mon", "tue", "wed", "thu", "fri"]},
                {"start": "22:00", "end": "06:00", "days": ["sat", "sun"]},
            ],
        }
        resp = client.post("/api/quiet-hours", headers=_api_headers(), json=body)
        assert resp.status_code == 200
        out = resp.get_json()
        assert len(out["windows"]) == 2
        assert out["windows"][0]["days"] == ["mon", "tue", "wed", "thu", "fri"]
        assert out["windows"][1]["days"] == ["sat", "sun"]

        get = client.get("/api/quiet-hours", headers=_api_headers()).get_json()
        assert len(get["windows"]) == 2
        assert get["windows"][1]["start"] == "22:00"

    def test_post_invalid_window_time_returns_400(self, client):
        resp = client.post(
            "/api/quiet-hours",
            headers=_api_headers(),
            json={"enabled": True, "windows": [{"start": "25:00", "end": "01:00"}]},
        )
        assert resp.status_code == 400
        assert "Window #1" in resp.get_json().get("error", "")

    def test_post_invalid_day_name_returns_400(self, client):
        resp = client.post(
            "/api/quiet-hours",
            headers=_api_headers(),
            json={
                "enabled": True,
                "windows": [{"start": "08:00", "end": "17:00", "days": ["mon", "moonday"]}],
            },
        )
        assert resp.status_code == 400
        assert "moonday" in resp.get_json().get("error", "")


class TestSchedulesAPI:
    """Test /api/schedules/* endpoints."""

    @pytest.mark.parametrize(
        ("outcome", "error"),
        [
            (
                {"status": "no_backup", "message": "No backup could be read.", "recovery_hint": "Run chown on it."},
                "No backup could be read. Run chown on it.",
            ),
            (
                {"status": "write_failed", "error": "PermissionError: denied", "recovery_hint": "Fix ownership."},
                "PermissionError: denied. Fix ownership.",
            ),
            ({"status": "no_backup", "message": "No backup file was found."}, "No backup file was found."),
        ],
        ids=["unreadable_backups", "write_failed", "no_backup"],
    )
    def test_a_failed_restore_says_why_and_how_to_fix_it(self, client, outcome, error):
        from media_preview_generator.web.scheduler import get_schedule_manager

        with patch.object(get_schedule_manager(), "recover_schedules_from_backup", return_value=outcome):
            resp = client.post("/api/schedules/recover_from_backup", headers=_api_headers())

        assert resp.status_code == 409
        assert resp.get_json()["status"] == outcome["status"]
        assert resp.get_json()["error"] == error

    def test_a_server_that_isnt_configured_is_refused_on_create_and_update(self, client):
        base = {"name": "Nightly", "cron_expression": "0 1 * * *"}
        created = client.post("/api/schedules", headers=_api_headers(), json=base).get_json()

        refused = [
            client.post("/api/schedules", headers=_api_headers(), json={**base, "server_id": "gone"}),
            client.put(f"/api/schedules/{created['id']}", headers=_api_headers(), json={"server_id": "gone"}),
        ]

        assert [r.status_code for r in refused] == [400, 400]
        listed = client.get("/api/schedules", headers=_api_headers()).get_json()["schedules"]
        assert [(s["id"], s["server_id"]) for s in listed] == [(created["id"], None)]

    @pytest.mark.parametrize("server_id", ["emby-1", "jf-1"])
    @pytest.mark.parametrize("job_type", ["full_library", "recently_added"])
    def test_a_schedule_for_an_emby_or_jellyfin_server_is_created_and_keeps_it(self, client, job_type, server_id):
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().set(
            "media_servers",
            [
                {"id": "emby-1", "type": "emby", "name": "Emby", "enabled": True, "url": "http://e", "auth": {}},
                {"id": "jf-1", "type": "jellyfin", "name": "Jellyfin", "enabled": True, "url": "http://j", "auth": {}},
            ],
        )

        created = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={
                "name": "One server",
                "cron_expression": "0 3 * * *",
                "server_id": server_id,
                "config": {"job_type": job_type},
            },
        )

        assert created.status_code == 201, created.get_json()
        listed = client.get("/api/schedules", headers=_api_headers()).get_json()["schedules"]
        assert [(s["server_id"], s["config"]["job_type"]) for s in listed] == [(server_id, job_type)]

    @pytest.mark.parametrize("priority", ["urgent", 7, True])
    def test_a_priority_that_doesnt_exist_is_refused_on_create_and_update(self, client, priority):
        base = {"name": "Nightly", "cron_expression": "0 1 * * *"}
        created = client.post("/api/schedules", headers=_api_headers(), json=base).get_json()

        refused = [
            client.post("/api/schedules", headers=_api_headers(), json={**base, "priority": priority}),
            client.put(f"/api/schedules/{created['id']}", headers=_api_headers(), json={"priority": priority}),
        ]

        assert [r.status_code for r in refused] == [400, 400]

    def test_a_named_priority_is_stored_as_its_number_and_null_stays_unpinned(self, client):
        base = {"name": "Nightly", "cron_expression": "0 1 * * *"}
        created = client.post("/api/schedules", headers=_api_headers(), json={**base, "priority": "low"}).get_json()
        assert created["priority"] == 3

        updated = client.put(f"/api/schedules/{created['id']}", headers=_api_headers(), json={"priority": None})

        assert updated.get_json()["priority"] is None

    def test_a_schedule_keeps_only_the_config_keys_it_reads(self, client):
        created = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={
                "name": "Nightly",
                "cron_expression": "0 1 * * *",
                "config": {"job_type": "full_library", "sort_by": "newest", "file_paths_ref": "../settings.json"},
            },
        )

        assert created.status_code == 201, created.get_json()
        assert created.get_json()["config"] == {
            "job_type": "full_library",
            "job_kinds": ["previews"],
            "sort_by": "newest",
        }

    def test_get_schedules_empty(self, client):
        resp = client.get("/api/schedules", headers=_api_headers())
        assert resp.status_code == 200
        assert resp.get_json()["schedules"] == []

    def test_create_schedule_missing_name(self, client):
        resp = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={"cron_expression": "0 */6 * * *"},
        )
        assert resp.status_code == 400
        # Pin reason — bare 400 collides with the missing-trigger branch.
        assert "Name is required" in resp.get_json()["error"]

    def test_create_schedule_missing_trigger(self, client):
        resp = client.post("/api/schedules", headers=_api_headers(), json={"name": "Test"})
        assert resp.status_code == 400
        # Pin reason — both validators 400, so without this assert a
        # regression that always fired the name validator would pass.
        body = resp.get_json()
        assert "cron_expression" in body["error"] or "interval_minutes" in body["error"]

    def test_update_schedule_invalid_cron_returns_400(self, client):
        """A malformed cron in PUT /api/schedules/<id> is a 400, as on create, so the UI can show it inline."""
        # Create a valid schedule first
        create_resp = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={"name": "valid", "cron_expression": "0 3 * * *"},
        )
        assert create_resp.status_code == 201
        schedule_id = create_resp.get_json()["id"]

        # Update with malformed cron — must return 400, not 500
        bad = client.put(
            f"/api/schedules/{schedule_id}",
            headers=_api_headers(),
            json={"cron_expression": "not a cron"},
        )
        assert bad.status_code == 400
        assert "error" in bad.get_json()

    @pytest.mark.parametrize(
        "libraries",
        [
            "plex-1:1",
            [{"server_id": "plex-1"}],
            [{"server_id": "", "library_id": "1"}],
            [{"server_id": 1, "library_id": "1"}],
            ["x"],
        ],
    )
    def test_schedule_libraries_must_be_server_library_pairs(self, client, libraries):
        resp = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={"name": "bad", "cron_expression": "0 3 * * *", "config": {"libraries": libraries}},
        )

        assert resp.status_code == 400
        assert "libraries must be a list of {server_id, library_id}" in resp.get_json()["error"]

    def test_schedule_keeps_exact_library_picks_and_a_put_without_them_drops_them(self, client):
        pairs = [{"server_id": "plex-1", "library_id": "1"}, {"server_id": "jf-1", "library_id": "1"}]
        created = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={"name": "two", "cron_expression": "0 3 * * *", "config": {"libraries": pairs}},
        )
        assert created.status_code == 201
        assert created.get_json()["config"]["libraries"] == pairs

        updated = client.put(
            f"/api/schedules/{created.get_json()['id']}",
            headers=_api_headers(),
            json={"config": {"job_kinds": ["previews"]}, "server_id": ""},
        )

        assert updated.status_code == 200
        assert "libraries" not in updated.get_json()["config"]
        assert updated.get_json()["server_id"] is None


# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Schedule CRUD
# ---------------------------------------------------------------------------


class TestSchedulesCRUD:
    """Test schedule create, read, update, delete, enable, disable, run."""

    def test_create_schedule_cron(self, client):
        resp = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={"name": "Nightly", "cron_expression": "0 3 * * *"},
        )
        assert resp.status_code == 201
        data = resp.get_json()
        assert data["name"] == "Nightly"
        # The id must name a schedule that is really in the list.
        assert isinstance(data["id"], str) and data["id"], data
        sched_id = data["id"]
        list_resp = client.get("/api/schedules", headers=_api_headers())
        assert list_resp.status_code == 200
        listed_ids = {s["id"] for s in list_resp.get_json()["schedules"]}
        assert sched_id in listed_ids, list_resp.get_json()

    def test_create_schedule_interval(self, client):
        resp = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={"name": "Every 6h", "interval_minutes": 360},
        )
        assert resp.status_code == 201
        body = resp.get_json()
        assert body["name"] == "Every 6h"
        assert body["id"]
        sched_id = body["id"]
        assert body["trigger_type"] == "interval"
        assert body["trigger_value"] == "360"

        # Confirm it really persisted by fetching it back.
        get_resp = client.get(f"/api/schedules/{sched_id}", headers=_api_headers())
        assert get_resp.status_code == 200
        got = get_resp.get_json()
        assert got["name"] == "Every 6h"
        assert got["trigger_type"] == "interval"
        assert got["trigger_value"] == "360"

    def test_get_nonexistent_schedule(self, client):
        resp = client.get("/api/schedules/nonexistent", headers=_api_headers())
        assert resp.status_code == 404

    def test_update_schedule(self, client):
        create_resp = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={"name": "Original", "cron_expression": "0 0 * * *"},
        )
        schedule_id = create_resp.get_json()["id"]
        resp = client.put(
            f"/api/schedules/{schedule_id}",
            headers=_api_headers(),
            json={"name": "Updated"},
        )
        assert resp.status_code == 200
        assert resp.get_json()["name"] == "Updated"

    def test_update_nonexistent_schedule(self, client):
        resp = client.put(
            "/api/schedules/nonexistent",
            headers=_api_headers(),
            json={"name": "Nope"},
        )
        assert resp.status_code == 404

    def test_create_schedule_without_priority_stores_no_pin(self, client):
        """Issue #285 — an unpinned schedule must persist as null, not 2.

        The recently-added dispatch path applies the global incoming
        priority only when the stored value is None; a schedule that
        silently records Normal can never inherit it.
        """
        resp = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={"name": "Unpinned", "cron_expression": "0 0 * * *"},
        )
        assert resp.status_code == 201
        assert resp.get_json()["priority"] is None

    def test_update_schedule_null_priority_clears_the_pin(self, client):
        """Switching the modal back to "Default (from Settings)" posts null
        and must actually unpin."""
        create_resp = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={"name": "Pinned", "cron_expression": "0 0 * * *", "priority": 1},
        )
        schedule_id = create_resp.get_json()["id"]
        assert create_resp.get_json()["priority"] == 1

        resp = client.put(
            f"/api/schedules/{schedule_id}",
            headers=_api_headers(),
            json={"name": "Pinned", "priority": None},
        )
        assert resp.status_code == 200
        assert resp.get_json()["priority"] is None
        assert client.get(f"/api/schedules/{schedule_id}", headers=_api_headers()).get_json()["priority"] is None

    def test_update_schedule_without_priority_key_keeps_the_pin(self, client):
        """A partial PUT (e.g. the enable/disable toggle) must not unpin.

        This is the other half of the null contract — if "absent" and
        "null" collapsed, every unrelated update would wipe the pin.
        """
        create_resp = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={"name": "Pinned", "cron_expression": "0 0 * * *", "priority": 3},
        )
        schedule_id = create_resp.get_json()["id"]

        resp = client.put(
            f"/api/schedules/{schedule_id}",
            headers=_api_headers(),
            json={"name": "Renamed"},
        )
        assert resp.status_code == 200
        assert resp.get_json()["priority"] == 3

    def test_delete_schedule(self, client):
        create_resp = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={"name": "ToDelete", "cron_expression": "0 0 * * *"},
        )
        schedule_id = create_resp.get_json()["id"]
        resp = client.delete(f"/api/schedules/{schedule_id}", headers=_api_headers())
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True
        assert client.get(f"/api/schedules/{schedule_id}", headers=_api_headers()).status_code == 404

    def test_delete_nonexistent_schedule(self, client):
        resp = client.delete("/api/schedules/nonexistent", headers=_api_headers())
        assert resp.status_code == 404

    def test_enable_schedule(self, client):
        create_resp = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={"name": "S", "cron_expression": "0 0 * * *", "enabled": False},
        )
        schedule_id = create_resp.get_json()["id"]
        resp = client.post(f"/api/schedules/{schedule_id}/enable", headers=_api_headers())
        assert resp.status_code == 200
        assert resp.get_json()["enabled"] is True

    def test_enable_nonexistent_schedule(self, client):
        resp = client.post("/api/schedules/nonexistent/enable", headers=_api_headers())
        assert resp.status_code == 404

    def test_disable_schedule(self, client):
        create_resp = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={"name": "S", "cron_expression": "0 0 * * *"},
        )
        schedule_id = create_resp.get_json()["id"]
        resp = client.post(f"/api/schedules/{schedule_id}/disable", headers=_api_headers())
        assert resp.status_code == 200
        assert resp.get_json()["enabled"] is False

    def test_disable_nonexistent_schedule(self, client):
        resp = client.post("/api/schedules/nonexistent/disable", headers=_api_headers())
        assert resp.status_code == 404

    @pytest.mark.real_job_async
    def test_run_now(self, client, monkeypatch):
        create_resp = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={"name": "RunMe", "cron_expression": "0 0 * * *"},
        )
        schedule_id = create_resp.get_json()["id"]
        # Pre-state: schedule has never run yet.
        before = client.get(f"/api/schedules/{schedule_id}", headers=_api_headers()).get_json()
        assert before["last_run"] is None

        # Patch the run_job_callback at the boundary so the route reaches
        # ``execute_scheduled_job`` and we can verify it actually
        # dispatched (rather than no-opping with success=True).
        from media_preview_generator.web.scheduler import get_schedule_manager

        sm = get_schedule_manager()
        called: list[dict] = []

        def fake_run_job(**kwargs):
            called.append(kwargs)

        monkeypatch.setattr(sm, "run_job_callback", fake_run_job)

        resp = client.post(f"/api/schedules/{schedule_id}/run", headers=_api_headers())
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True

        # The route must have invoked the schedule's run_job_callback with
        # the expected schedule_id propagated as parent_schedule_id —
        # bare success=True was tautological because a no-op route
        # would have looked identical to a working one.
        assert len(called) == 1, called
        assert called[0]["parent_schedule_id"] == schedule_id

        # And schedule's last_run advanced.
        after = client.get(f"/api/schedules/{schedule_id}", headers=_api_headers()).get_json()
        assert after["last_run"] is not None, after

    def test_run_now_reports_paused_when_processing_is_paused(self, client, monkeypatch):
        schedule_id = client.post(
            "/api/schedules", headers=_api_headers(), json={"name": "Held", "cron_expression": "0 0 * * *"}
        ).get_json()["id"]
        from media_preview_generator.web.scheduler import get_schedule_manager
        from media_preview_generator.web.settings_manager import get_settings_manager

        monkeypatch.setattr(get_schedule_manager(), "run_job_callback", lambda **kwargs: None)
        get_settings_manager().processing_paused = True

        body = client.post(f"/api/schedules/{schedule_id}/run", headers=_api_headers()).get_json()
        assert body == {"success": True, "paused": True}

    def test_run_now_nonexistent(self, client):
        resp = client.post("/api/schedules/nonexistent/run", headers=_api_headers())
        assert resp.status_code == 404


class TestFullScanFilterAPI:
    @pytest.mark.parametrize("endpoint", ["jobs", "schedules", "schedule_update"])
    @pytest.mark.parametrize(
        "config",
        [
            {"added_filter": "last_days", "added_last_days": True},
            {"added_filter": "last_days", "added_last_days": 0},
            {"added_filter": "last_days", "added_last_days": 10**100},
            {"added_filter": "date_range", "added_from": "2026-02-30", "added_to": "2026-03-01"},
            {"latest_seasons": 1.5},
            {"movie_year_from": 2026, "movie_year_to": 2025},
        ],
    )
    def test_rejects_invalid_filter_before_mutating_job_or_schedule(self, client, endpoint: str, config: dict) -> None:
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.scheduler import get_schedule_manager

        manager = get_schedule_manager()
        old_schedule = manager.create_schedule(name="Original", cron_expression="0 3 * * *", enabled=False)
        before = manager.get_all_schedules()
        with patch("media_preview_generator.web.routes.api_jobs.start_job_async") as start:
            if endpoint == "schedule_update":
                response = client.put(
                    f"/api/schedules/{old_schedule['id']}", headers=_api_headers(), json={"config": config}
                )
            else:
                response = client.post(
                    f"/api/{endpoint}",
                    headers=_api_headers(),
                    json={"name": "Filtered", "cron_expression": "0 3 * * *", "config": config},
                )
        assert response.status_code == 400, response.get_json()
        assert response.get_json()["error"]
        start.assert_not_called()
        assert get_job_manager().get_all_jobs() == []
        assert manager.get_all_schedules() == before

    def test_valid_filter_config_roundtrips_job_overrides_and_schedule_edits(self, client) -> None:
        filters = {"added_filter": "last_days", "added_last_days": 30, "latest_seasons": 2, "movie_year_from": 2020}
        with patch("media_preview_generator.web.routes.api_jobs.start_job_async") as start:
            response = client.post("/api/jobs", headers=_api_headers(), json={"config": filters})
        assert response.status_code == 201, response.get_json()
        stored = response.get_json()["config"]
        overrides = start.call_args.args[1]
        for key, value in filters.items():
            assert stored[key] == overrides[key] == value
        assert stored["added_from"] is stored["added_to"] is stored["movie_year_to"] is None

        response = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={"name": "Filtered", "cron_expression": "0 3 * * *", "enabled": False, "config": filters},
        )
        assert response.status_code == 201, response.get_json()
        schedule = response.get_json()
        from media_preview_generator.scan_filters import FILTER_CONFIG_KEYS

        assert schedule["config"] == {
            **{key: stored[key] for key in FILTER_CONFIG_KEYS},
            "job_kinds": ["previews"],
            "job_type": "full_library",
        }
        reset = client.put(
            f"/api/schedules/{schedule['id']}",
            headers=_api_headers(),
            json={"config": {"added_filter": "all", "added_last_days": 30, "added_from": "invalid"}},
        )
        assert reset.status_code == 200, reset.get_json()
        reset_config = reset.get_json()["config"]
        assert reset_config["added_filter"] == "all"
        assert all(
            reset_config[key] is None
            for key in (
                "added_last_days",
                "added_from",
                "added_to",
                "latest_seasons",
                "movie_year_from",
                "movie_year_to",
            )
        )

    def test_recently_added_schedule_drops_full_scan_filters(self, client) -> None:
        response = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={
                "name": "Recent",
                "interval_minutes": 60,
                "enabled": False,
                "config": {
                    "job_type": "recently_added",
                    "lookback_hours": 1,
                    "latest_seasons": -1,
                    "added_filter": "last_days",
                    "added_last_days": False,
                },
            },
        )
        assert response.status_code == 201, response.get_json()
        assert response.get_json()["config"] == {
            "job_type": "recently_added",
            "lookback_hours": 1,
            "job_kinds": ["previews", "intro_credits", "loudness", "voice"],
        }

    def test_every_kind_keeps_whole_library_filters_and_bad_kinds_are_refused(self, client) -> None:
        body = {
            "name": "Markers",
            "interval_minutes": 60,
            "enabled": False,
            "config": {"job_kinds": ["loudness", "intro_credits"], "added_filter": "last_days", "added_last_days": 5},
        }
        response = client.post("/api/schedules", headers=_api_headers(), json=body)
        assert response.status_code == 201, response.get_json()
        config = response.get_json()["config"]
        assert config["job_kinds"] == ["intro_credits", "loudness"] and config["job_type"] == "full_library"
        assert config["added_filter"] == "last_days" and config["added_last_days"] == 5

        for bad in ([], ["previews", "bogus"], "previews"):
            body["config"] = {"job_kinds": bad}
            assert client.post("/api/schedules", headers=_api_headers(), json=body).status_code == 400
