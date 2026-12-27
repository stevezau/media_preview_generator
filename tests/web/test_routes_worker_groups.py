"""Older worker counts and settings while Worker Groups have members."""

# ruff: noqa: F811 - imported fixtures

from unittest.mock import MagicMock, patch

import pytest

from tests.helpers import worker_groups as shapes
from tests.helpers.routes_app import _api_headers, app, client  # noqa: F401 - fixtures

SHARED_FLASK_APP = True


MODULE_APP_ENV = {"CONFIG_DIR": "{config_dir}", "WEB_AUTH_TOKEN": "test-token-12345678", "WEB_PORT": "8099"}


MODULE_APP_SETTINGS = {"setup_complete": True}


MODULE_APP_AUTH_TOKEN = "test-token-12345678"


# The api blueprint is exempt from CSRF; tests of the forms turn it on themselves.
MODULE_APP_CONFIG = {"WTF_CSRF_ENABLED": False}


def _save_groups(*groups):
    """Save groups given as ``(id, [members])`` using the validated v22 shape."""
    from media_preview_generator.web.settings_manager import get_settings_manager

    get_settings_manager().update_worker_groups(
        [shapes.group(gid, *members, name=gid.title()) for gid, members in groups]
    )


def _saved_counts():
    from media_preview_generator.web.settings_manager import get_settings_manager

    return {(g["id"], m["id"]): m["count"] for g in get_settings_manager().worker_groups for m in g["members"]}


class TestLegacyWorkerScalingWithMembers:
    """``/api/workers/add|remove`` pick the one member with that resource, or refuse with the candidates."""

    def test_unique_member_in_multi_member_group_is_scaled_and_reported(self, client):
        _save_groups(("off", [shapes.member("g1", "gpu", "cuda:0", 3), shapes.member("c1", count=10)]))
        with patch("media_preview_generator.jobs.group_settings.reconcile_group_settings", return_value=None):
            response = client.post("/api/workers/add", headers=_api_headers(), json={"worker_type": "CPU", "count": 1})
        assert response.status_code == 200
        body = response.get_json()
        assert (body["group_id"], body["member_id"], body["added"]) == ("off", "c1", 1)
        assert _saved_counts() == {("off", "g1"): 3, ("off", "c1"): 11}

    def test_several_matching_members_are_409_listing_group_and_member(self, client):
        _save_groups(("a", [shapes.member("c1", count=2)]), ("b", [shapes.member("c9", count=4)]))
        response = client.post("/api/workers/add", headers=_api_headers(), json={"worker_type": "CPU", "count": 1})
        assert response.status_code == 409
        body = response.get_json()
        assert body["members"] == [{"group_id": "a", "member_id": "c1"}, {"group_id": "b", "member_id": "c9"}]
        assert body["groups"] == ["a", "b"]
        assert _saved_counts() == {("a", "c1"): 2, ("b", "c9"): 4}

    def test_member_id_picks_one_of_several(self, client):
        _save_groups(("a", [shapes.member("c1", count=2)]), ("b", [shapes.member("c9", count=4)]))
        with patch("media_preview_generator.jobs.group_settings.reconcile_group_settings", return_value=None):
            response = client.post(
                "/api/workers/add",
                headers=_api_headers(),
                json={"worker_type": "CPU", "count": 1, "group_id": "b", "member_id": "c9"},
            )
        assert response.status_code == 200
        assert response.get_json()["member_id"] == "c9"
        assert _saved_counts() == {("a", "c1"): 2, ("b", "c9"): 5}

    def test_remove_below_one_in_multi_member_group_is_400(self, client):
        _save_groups(("off", [shapes.member("g1", "gpu", "cuda:0", 3), shapes.member("c1", count=1)]))
        response = client.post("/api/workers/remove", headers=_api_headers(), json={"worker_type": "CPU", "count": 1})
        assert response.status_code == 400
        assert _saved_counts()[("off", "c1")] == 1

    def test_remove_at_one_in_single_member_group_disables_it(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        _save_groups(("solo", [shapes.member("m1", count=1)]))
        with patch("media_preview_generator.jobs.group_settings.reconcile_group_settings", return_value=None):
            response = client.post(
                "/api/workers/remove", headers=_api_headers(), json={"worker_type": "CPU", "count": 1}
            )
        assert response.status_code == 200
        assert get_settings_manager().worker_groups[0]["enabled"] is False

    def test_remove_reports_scheduled_from_the_members_own_snapshot_row(self, client):
        _save_groups(("off", [shapes.member("g1", "gpu", "cuda:0", 3), shapes.member("c1", count=4)]))
        pool = MagicMock()
        pool.member_snapshots.side_effect = [
            [
                {"group_id": "off", "member_id": "c1", "finishing": 0},
                {"group_id": "off", "member_id": "g1", "finishing": 5},
            ],
            [
                {"group_id": "off", "member_id": "c1", "finishing": 1},
                {"group_id": "off", "member_id": "g1", "finishing": 5},
            ],
        ]
        with (
            patch("media_preview_generator.jobs.shared_pool.get_shared_worker_pool", return_value=pool),
            patch("media_preview_generator.jobs.group_settings.reconcile_group_settings", return_value=None),
        ):
            response = client.post(
                "/api/workers/remove", headers=_api_headers(), json={"worker_type": "CPU", "count": 1}
            )
        body = response.get_json()
        assert (body["removed"], body["scheduled_removal"], body["unavailable"]) == (0, 1, 0)
        assert _saved_counts()[("off", "c1")] == 3


class TestLegacySettingsCountsWithMembers:
    """``POST /api/settings`` legacy counts map to the unique matching member."""

    @pytest.fixture(autouse=True)
    def _no_live_reconcile(self):
        with patch("media_preview_generator.jobs.group_settings.reconcile_group_settings", return_value=None):
            yield

    def test_cpu_threads_sets_the_cpu_member_only(self, client):
        _save_groups(("off", [shapes.member("g1", "gpu", "cuda:0", 3), shapes.member("c1", count=10)]))
        assert client.post("/api/settings", headers=_api_headers(), json={"cpu_threads": 6}).status_code == 200
        assert _saved_counts() == {("off", "g1"): 3, ("off", "c1"): 6}

    def test_gpu_config_workers_sets_the_member_on_that_device(self, client):
        _save_groups(("off", [shapes.member("g1", "gpu", "cuda:0", 3), shapes.member("g2", "gpu", "cuda:1", 2)]))
        response = client.post(
            "/api/settings", headers=_api_headers(), json={"gpu_config": [{"device": "cuda:1", "workers": 5}]}
        )
        assert response.status_code == 200
        assert _saved_counts() == {("off", "g1"): 3, ("off", "g2"): 5}

    def test_gpu_config_disabled_disables_the_single_member_group(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        _save_groups(("solo", [shapes.member("g1", "gpu", "cuda:0", 3)]))
        response = client.post(
            "/api/settings", headers=_api_headers(), json={"gpu_config": [{"device": "cuda:0", "enabled": False}]}
        )
        assert response.status_code == 200
        saved = get_settings_manager().worker_groups[0]
        assert saved["enabled"] is False
        assert saved["members"][0]["count"] == 3

    def test_no_matching_member_creates_a_one_member_group(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        _save_groups(("gpus", [shapes.member("g1", "gpu", "cuda:0", 3)]))
        assert client.post("/api/settings", headers=_api_headers(), json={"cpu_threads": 4}).status_code == 200
        created = get_settings_manager().worker_groups[-1]
        assert (created["name"], created["enabled"]) == ("CPU workers", True)
        assert created["members"] == [
            {
                "id": "m1",
                "resource": "cpu",
                "device": None,
                "count": 4,
                "job_types": ["previews", "intro_credits", "loudness", "voice"],
            }
        ]

    def test_several_matching_members_are_refused_unchanged(self, client):
        _save_groups(("a", [shapes.member("c1", count=2)]), ("b", [shapes.member("c9", count=4)]))
        response = client.post("/api/settings", headers=_api_headers(), json={"cpu_threads": 1})
        assert response.status_code == 400
        assert "Several worker groups use this resource" in response.get_json()["error"]
        assert _saved_counts() == {("a", "c1"): 2, ("b", "c9"): 4}

    def test_zero_on_a_shared_group_member_is_refused(self, client):
        _save_groups(("off", [shapes.member("g1", "gpu", "cuda:0", 3), shapes.member("c1", count=10)]))
        response = client.post("/api/settings", headers=_api_headers(), json={"cpu_threads": 0})
        assert response.status_code == 400
        assert _saved_counts()[("off", "c1")] == 10


class TestLegacySettingsOnSharedGroups:
    """A group with several members is only changed under Workers; the legacy keys refuse and change nothing."""

    @pytest.fixture(autouse=True)
    def _no_live_reconcile(self):
        with patch("media_preview_generator.jobs.group_settings.reconcile_group_settings", return_value=None):
            yield

    def _save_shared(self, enabled=True):
        from media_preview_generator.web.settings_manager import get_settings_manager

        _save_groups(("off", [shapes.member("g1", "gpu", "cuda:0", 3), shapes.member("c1", count=10)]))
        if not enabled:
            groups = get_settings_manager().worker_groups
            groups[0]["enabled"] = False
            get_settings_manager().update_worker_groups(groups)

    @pytest.mark.parametrize("enabled", [True, False])
    def test_flipping_enabled_on_a_shared_group_is_refused_unchanged(self, client, enabled):
        from media_preview_generator.web.settings_manager import get_settings_manager

        self._save_shared(enabled=enabled)
        response = client.post(
            "/api/settings", headers=_api_headers(), json={"gpu_config": [{"device": "cuda:0", "enabled": not enabled}]}
        )
        assert response.status_code == 400
        assert get_settings_manager().worker_groups[0]["enabled"] is enabled
        assert _saved_counts() == {("off", "g1"): 3, ("off", "c1"): 10}

    def test_count_on_a_disabled_shared_group_does_not_enable_it(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        self._save_shared(enabled=False)
        response = client.post("/api/settings", headers=_api_headers(), json={"cpu_threads": 4})
        assert response.status_code == 400
        assert get_settings_manager().worker_groups[0]["enabled"] is False
        assert _saved_counts() == {("off", "g1"): 3, ("off", "c1"): 10}

    def test_count_on_an_enabled_shared_group_changes_that_member_and_keeps_it_enabled(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        self._save_shared()
        assert client.post("/api/settings", headers=_api_headers(), json={"cpu_threads": 4}).status_code == 200
        assert get_settings_manager().worker_groups[0]["enabled"] is True
        assert _saved_counts() == {("off", "g1"): 3, ("off", "c1"): 4}

    def test_unchanged_enabled_echo_on_a_shared_group_is_accepted(self, client):
        self._save_shared()
        response = client.post(
            "/api/settings",
            headers=_api_headers(),
            json={"gpu_config": [{"device": "cuda:0", "enabled": True, "workers": 3}]},
        )
        assert response.status_code == 200
        assert _saved_counts() == {("off", "g1"): 3, ("off", "c1"): 10}


class TestGetSettingsWorkerGroupsEcho:
    def test_single_member_groups_carry_the_flat_echo_and_shared_groups_do_not(self, client):
        _save_groups(
            ("solo", [shapes.member("m1", "gpu", "cuda:0", 4)]),
            ("shared", [shapes.member("c1", count=2), shapes.member("g9", "gpu", "cuda:1", 1)]),
        )

        rows = {g["id"]: g for g in client.get("/api/settings", headers=_api_headers()).get_json()["worker_groups"]}

        assert (rows["solo"]["resource"], rows["solo"]["device"], rows["solo"]["count"]) == ("gpu", "cuda:0", 4)
        assert not {"resource", "device", "count", "job_types"} & rows["shared"].keys()


class TestIdleWorkerRowsPerMember:
    def test_synthesised_rows_carry_group_and_member_ids_per_member(self, app):
        from media_preview_generator.jobs.idle_workers import idle_worker_statuses

        _save_groups(("off", [shapes.member("g1", "gpu", "cuda:0", 2), shapes.member("c1", count=1)]))
        gpus = [{"device": "cuda:0", "name": "RTX", "type": "nvidia", "status": "ok"}]
        with patch("media_preview_generator.jobs.idle_workers.ensure_gpu_cache", return_value=gpus):
            rows = idle_worker_statuses()
        keys = [(r["group_id"], r["member_id"], r["worker_type"], r["worker_name"], r["slot_number"]) for r in rows]
        assert keys == [
            ("off", "g1", "GPU", "GPU Worker 1 (RTX)", 1),
            ("off", "g1", "GPU", "GPU Worker 2 (RTX)", 2),
            ("off", "c1", "CPU", "CPU Worker 1", 1),
        ]
        assert all(r["group_resource"] == ("gpu" if r["worker_type"] == "GPU" else "cpu") for r in rows)
        assert [r["device"] for r in rows] == ["cuda:0", "cuda:0", None]

    def test_member_with_missing_gpu_gets_no_rows_but_cpu_member_does(self, app):
        from media_preview_generator.jobs.idle_workers import idle_worker_statuses

        _save_groups(("off", [shapes.member("g1", "gpu", "cuda:1", 2), shapes.member("c1", count=1)]))
        with patch("media_preview_generator.jobs.idle_workers.ensure_gpu_cache", return_value=[]):
            rows = idle_worker_statuses()
        assert [(r["member_id"], r["worker_type"]) for r in rows] == [("c1", "CPU")]
