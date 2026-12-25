"""POST /api/voice/jobs."""

from __future__ import annotations

import pytest

from media_preview_generator.allowed_paths import PATH_OUTSIDE_MEDIA_ROOT
from media_preview_generator.voice import job
from tests.markers.conftest import api_headers

SHARED_FLASK_APP = "signed_in"
pytestmark = pytest.mark.usefixtures("configured_servers")


@pytest.fixture(autouse=True)
def configured_servers(app):
    """The servers the requests name; an id that isn't configured is refused."""
    from media_preview_generator.web.settings_manager import get_settings_manager

    get_settings_manager().set("media_servers", [{"id": "plex-1", "type": "plex"}, {"id": "jf-1", "type": "jellyfin"}])


@pytest.fixture
def created(monkeypatch):
    calls = []

    class _Job:
        def to_dict(self):
            return {"id": "x", "kind": "voice"}

    monkeypatch.setattr(job, "create_voice_job", lambda **kw: calls.append(kw) or _Job())
    return calls


def test_create_by_libraries(client, created):
    body = {"libraries": [{"server_id": "plex-1", "library_id": 4}], "priority": "normal", "sort_by": "random"}
    resp = client.post("/api/voice/jobs", json=body, headers=api_headers())
    assert resp.status_code == 201, resp.get_json()
    assert resp.get_json()["kind"] == "voice"
    assert created == [
        {
            "library_name": "Plex voice activity: 1 library",
            "priority": 2,
            "source": "manual",
            "libraries": [{"server_id": "plex-1", "library_id": "4"}],
            "file_paths": [],
            "scan_filters": {},
            "sort_by": "random",
        }
    ]


@pytest.fixture(autouse=True)
def media_root(monkeypatch, tmp_path):
    from media_preview_generator.web.routes import _shared_requests

    monkeypatch.setattr(_shared_requests, "MEDIA_ROOT", str(tmp_path))
    return tmp_path


def test_create_by_files(client, created, tmp_path):
    movie = tmp_path / "a.mkv"
    movie.write_bytes(b"x")
    body = {"file_paths": [str(movie)], "redo_older": True}
    resp = client.post("/api/voice/jobs", json=body, headers=api_headers())
    assert resp.status_code == 201, resp.get_json()
    assert created[0]["file_paths"] == [str(movie)]
    assert created[0]["libraries"] == []
    assert created[0]["redo_older"] is True


def test_login_required(app, created):
    resp = app.test_client().post("/api/voice/jobs", json={})
    assert resp.status_code == 401
    assert created == []


@pytest.mark.parametrize("path", ["/etc/passwd", "../../etc/passwd", "/x\u0000y"])
def test_rejects_bad_paths(client, created, path):
    resp = client.post("/api/voice/jobs", json={"file_paths": [path]}, headers=api_headers())
    assert resp.status_code == 400
    assert resp.get_json() == {"error": f"{PATH_OUTSIDE_MEDIA_ROOT} ({path})"}
    assert created == []


def test_a_library_of_a_server_that_isnt_configured_is_refused(client, created):
    body = {"libraries": [{"server_id": "plex-1", "library_id": "1"}, {"server_id": "gone", "library_id": "1"}]}

    resp = client.post("/api/voice/jobs", json=body, headers=api_headers())

    assert resp.status_code == 400
    assert resp.get_json()["error"].startswith("Server not found")
    assert created == []
