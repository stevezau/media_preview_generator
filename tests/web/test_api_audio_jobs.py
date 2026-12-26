# ruff: noqa: F811
"""POST /api/loudness/jobs and /api/voice/jobs share one body; each keeps its own path and job title."""

from __future__ import annotations

import pytest

from media_preview_generator.web.routes import _shared_requests
from tests.markers.conftest import api_headers, app, client, configured_servers, seed_servers  # noqa: F401 - fixtures

KINDS = [
    pytest.param(
        ("/api/loudness/jobs", "media_preview_generator.loudness.job.create_loudness_job", "Plex loudness"),
        id="loudness",
    ),
    pytest.param(
        ("/api/voice/jobs", "media_preview_generator.voice.job.create_voice_job", "Plex voice activity"),
        id="voice",
    ),
]
LIBRARY = {"server_id": "plex-1", "library_id": "4"}


SHARED_FLASK_APP = "signed_in"
pytestmark = pytest.mark.usefixtures("configured_servers")


@pytest.fixture(params=KINDS)
def route(request, monkeypatch):
    url, create_path, title = request.param
    calls: list[dict] = []

    class _Job:
        def to_dict(self):
            return {"id": "x"}

    monkeypatch.setattr(create_path, lambda **kw: calls.append(kw) or _Job())
    return type("Route", (), {"url": url, "title": title, "calls": calls})


@pytest.mark.parametrize("sort_by", ["shuffle", "NEWEST", 5])
def test_a_bad_sort_order_is_a_400_naming_the_choices(client, route, sort_by):
    resp = client.post(route.url, json={"libraries": [LIBRARY], "sort_by": sort_by}, headers=api_headers())

    assert resp.status_code == 400
    assert resp.get_json() == {"error": "sort_by must be one of default, newest, oldest, random"}
    assert route.calls == []


@pytest.mark.parametrize(("sent", "passed"), [("random", "random"), ("default", None), (None, None)])
def test_the_sort_order_reaches_the_job(client, route, sent, passed):
    body = {"libraries": [LIBRARY], **({"sort_by": sent} if sent else {})}
    resp = client.post(route.url, json=body, headers=api_headers())

    assert resp.status_code == 201, resp.get_json()
    assert route.calls[0]["sort_by"] == passed
    assert route.calls[0]["library_name"] == f"{route.title}: 1 library"


@pytest.mark.parametrize(("sent", "forwarded"), [(True, True), ("true", True), (False, False), (None, False)])
def test_redo_older_is_passed_only_when_asked(client, route, sent, forwarded):
    body = {"libraries": [LIBRARY], **({"redo_older": sent} if sent is not None else {})}
    resp = client.post(route.url, json=body, headers=api_headers())

    assert resp.status_code == 201, resp.get_json()
    assert ("redo_older" in route.calls[0]) is forwarded
    if forwarded:
        assert route.calls[0]["redo_older"] is True


def test_libraries_and_files_together_are_refused(client, route, monkeypatch, tmp_path):
    # A file the route would accept on its own, so only the "not both" rule can refuse the request.
    monkeypatch.setattr(_shared_requests, "MEDIA_ROOT", str(tmp_path))
    movie = tmp_path / "a.mkv"
    movie.write_bytes(b"x")

    resp = client.post(route.url, json={"libraries": [LIBRARY], "file_paths": [str(movie)]}, headers=api_headers())

    assert resp.status_code == 400
    assert resp.get_json() == {"error": "Choose libraries or file_paths, not both"}
    assert route.calls == []
