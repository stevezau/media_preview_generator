"""POST /api/loudness/jobs, a loudness job's retries, and what only loudness needs on the servers PUT route.

What that route does with the loudness and voice blocks alike is in ``tests/test_api_server_job_blocks.py``.
"""

from __future__ import annotations

import pytest

from tests.markers.conftest import api_headers

CONFIRMED = {"plex": {"db_write_confirmed_at": "2026-09-29T00:00:00+00:00"}}


SHARED_FLASK_APP = "signed_in"


def _retry_chain():
    """A loudness retry chain: its head job and the pending child waiting to run."""
    from media_preview_generator.web.jobs import get_job_manager

    jm = get_job_manager()
    head = jm.create_job(kind="loudness", config={"is_retry_chain": True, "max_retries": 3})
    child = jm.create_job(
        kind="loudness",
        config={"is_retry": True, "parent_job_id": head.id, "retry_attempt": 1, "server_id": "plex-1"},
    )
    return jm, head, child


@pytest.mark.parametrize(
    "counts,expected",
    [
        ({"loudness_waiting": 2, "loudness_not_in_library": 1, "loudness_written": 4}, 3),
        ({"loudness_up_to_date": 2, "loudness_written": 1}, 0),
        ({"failed": 2}, 0),
    ],
)
def test_loudness_attempts_explain_pending_plex(client, counts, expected):
    jm, head, child = _retry_chain()
    jm.set_publishers(
        child.id,
        [{"server_id": "plex-1", "server_name": "Home Plex", "server_type": "plex", "counts": counts}],
    )
    response = client.get(f"/api/jobs/{head.id}/attempts", headers=api_headers())
    assert response.status_code == 200
    attempt = next(row for row in response.get_json()["attempts"] if row["id"] == child.id)
    assert attempt["pending_servers"] == (
        [{"server_id": "plex-1", "server_name": "Home Plex", "server_type": "plex", "count": expected}]
        if expected
        else []
    )


def test_retry_now_keeps_the_loudness_childs_config(client):
    _jm, head, child = _retry_chain()

    response = client.post(f"/api/jobs/{head.id}/retry-now", headers=api_headers())

    assert response.status_code == 200
    assert response.get_json()["retry_job_id"] == child.id
    assert child.config == {
        "is_retry": True,
        "parent_job_id": head.id,
        "retry_attempt": 1,
        "server_id": "plex-1",
        "force_fire_now": True,
    }


def _add_plex(markers=None, loudness=None):
    from media_preview_generator.web.settings_manager import get_settings_manager

    entry = {
        "id": "plex-1",
        "type": "plex",
        "name": "plex",
        "enabled": True,
        "url": "http://x:1",
        "auth": {},
        "libraries": [],
        "path_mappings": [],
        "exclude_paths": [],
        "output": {"plex_config_folder": "/tmp"},
        "markers": markers or {"enabled": False, "library_ids": None, **CONFIRMED},
    }
    if loudness is not None:
        entry["loudness"] = loudness
    get_settings_manager().set("media_servers", [entry])
    return entry["id"]


def _add_helper_node():
    from media_preview_generator.web.settings_manager import get_settings_manager

    node = {"id": "n1", "name": "helper", "url": "http://helper:8765", "key": "test-helper-key-0123456789"}
    get_settings_manager().set("nodes", [{**node, "enabled": True, "path_mappings": []}])


def _saved():
    from media_preview_generator.web.settings_manager import get_settings_manager

    return get_settings_manager().get("media_servers")[0]["loudness"]


def test_save_enables_loudness_without_marker_write_confirmation(client):
    sid = _add_plex(markers={"enabled": False, "library_ids": None, "plex": {"db_write_confirmed_at": None}})
    resp = client.put(f"/api/servers/{sid}", json={"loudness": {"enabled": True}})
    assert resp.status_code == 200, resp.get_json()
    assert _saved()["enabled"] is True
    assert resp.get_json()["markers"]["enabled"] is False
    assert not resp.get_json()["markers"]["plex"].get("db_write_confirmed_at")


_HELPER = {"plex": {"agent": {"enabled": True, "node_id": "n1"}}}


def test_save_allows_loudness_through_the_helper(client):
    _add_helper_node()
    sid = _add_plex(markers={"enabled": False, **_HELPER})
    resp = client.put(f"/api/servers/{sid}", json={"loudness": {"enabled": True}})
    assert resp.status_code == 200, resp.get_json()
    assert _saved()["enabled"] is True


def test_enabling_the_helper_keeps_loudness_on(client):
    _add_helper_node()
    sid = _add_plex(loudness={"enabled": True})
    resp = client.put(f"/api/servers/{sid}", json={"markers": _HELPER})
    assert resp.status_code == 200, resp.get_json()
    assert _saved()["enabled"] is True


@pytest.fixture
def created(monkeypatch):
    from media_preview_generator.loudness import job

    calls = []

    class _Job:
        def to_dict(self):
            return {"id": "x", "kind": "loudness"}

    monkeypatch.setattr(job, "create_loudness_job", lambda **kw: calls.append(kw) or _Job())
    return calls


def test_job_route_starts_a_library_job(client, created):
    body = {"libraries": [{"server_id": "plex-1", "library_id": 4}], "priority": "normal"}
    resp = client.post("/api/loudness/jobs", json=body, headers=api_headers())
    assert resp.status_code == 201, resp.get_json()
    assert created == [
        {
            "library_name": "Plex loudness: 1 library",
            "priority": 2,
            "source": "manual",
            "libraries": [{"server_id": "plex-1", "library_id": "4"}],
            "file_paths": [],
            "scan_filters": {},
            "sort_by": None,
        }
    ]


@pytest.mark.parametrize(("sent", "passed"), [("random", "random"), ("oldest", "oldest"), ("default", None)])
def test_job_route_passes_the_processing_order(client, created, sent, passed):
    body = {"libraries": [{"server_id": "plex-1", "library_id": "4"}], "sort_by": sent}
    resp = client.post("/api/loudness/jobs", json=body, headers=api_headers())
    assert resp.status_code == 201, resp.get_json()
    assert created[0]["sort_by"] == passed


def test_job_route_rejects_an_unknown_processing_order(client, created):
    body = {"libraries": [{"server_id": "plex-1", "library_id": "4"}], "sort_by": "shuffle"}
    resp = client.post("/api/loudness/jobs", json=body, headers=api_headers())
    assert resp.status_code == 400 and created == []


def test_job_route_refuses_libraries_and_files_together(client, created):
    body = {"libraries": [{"server_id": "p", "library_id": "1"}], "file_paths": ["/x"]}
    resp = client.post("/api/loudness/jobs", json=body, headers=api_headers())
    assert resp.status_code == 400 and created == []


def test_job_route_passes_validated_scan_filters(client, created):
    filters = {"added_filter": "last_days", "added_last_days": 3, "movie_year_to": 2010}
    body = {"libraries": [{"server_id": "plex-1", "library_id": "4"}], "scan_filters": filters}
    resp = client.post("/api/loudness/jobs", json=body, headers=api_headers())
    assert resp.status_code == 201, resp.get_json()
    assert created[0]["scan_filters"]["added_last_days"] == 3 and created[0]["scan_filters"]["movie_year_to"] == 2010


def test_job_route_rejects_bad_scan_filters(client, created):
    body = {"scan_filters": {"added_filter": "last_days", "added_last_days": 0}}
    resp = client.post("/api/loudness/jobs", json=body, headers=api_headers())
    assert resp.status_code == 400 and created == []
