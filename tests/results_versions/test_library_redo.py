"""Redo of one library's older Intro & Credits results."""

import pytest

from media_preview_generator.results_versions import actions, report, state
from media_preview_generator.web.jobs import get_job_manager
from media_preview_generator.web.settings_manager import get_settings_manager
from tests.helpers.results_versions import _entry

SHARED_FLASK_APP = True

URL = "/api/results-versions/intro_credits/redo"


def _server(sid, *, enabled=True, markers_on=True):
    libraries = [
        {"id": "1", "name": "TV Shows", "enabled": True, "kind": "show", "remote_paths": ["/media/tv"]},
        {"id": "2", "name": "Anime", "enabled": True, "kind": "show", "remote_paths": ["/media/anime"]},
        {"id": "3", "name": "Home videos", "enabled": True, "kind": "movie", "remote_paths": ["/media/home"]},
    ]
    return {
        "id": sid,
        "type": "emby",
        "name": sid,
        "enabled": enabled,
        "url": "http://x",
        "auth": {},
        "libraries": libraries,
        "markers": {"enabled": markers_on, "library_ids": ["1", "2"]},
    }


@pytest.fixture
def world(client, monkeypatch):
    settings = get_settings_manager()
    settings.set("_pending_migration_notice", None)
    settings.set("media_servers", [_server("one"), _server("two"), _server("off", enabled=False)])
    settings.set("results_versions", {"intro_credits": _entry("pending")})
    monkeypatch.setattr("media_preview_generator.markers.triggers.start_intro_credits_job_async", lambda *a: None)
    return client


def _jobs():
    return get_job_manager().get_all_jobs()


def _redo(world, auth_headers, server_id="one", library_id="1"):
    response = world.post(URL, headers=auth_headers, json={"server_id": server_id, "library_id": library_id})
    assert response.status_code == 202, response.get_data(as_text=True)
    return response.get_json()["job_ids"]


def test_redoing_a_library_starts_one_job_for_exactly_that_library(world, auth_headers):
    (job_id,) = _redo(world, auth_headers)

    (job,) = _jobs()
    assert job.id == job_id
    assert job.kind == "intro_credits"
    assert job.library_name == "Redo older Intro & Credits: TV Shows"
    assert job.priority == 3
    assert job.config["libraries"] == [{"server_id": "one", "library_id": "1"}]
    assert job.config["file_paths"] == []
    assert job.config["redo_older"] is True
    assert job.config["source"] == "results_versions"
    assert job.config["force"] is False
    assert actions.REDO_MARKER not in job.config


def test_a_second_redo_of_the_library_returns_the_same_job(world, auth_headers):
    assert _redo(world, auth_headers) == _redo(world, auth_headers)
    assert len(_jobs()) == 1


@pytest.mark.parametrize(("server_id", "library_id"), [("one", "2"), ("two", "1")])
def test_another_library_gets_its_own_job(world, auth_headers, server_id, library_id):
    first = _redo(world, auth_headers)

    assert _redo(world, auth_headers, server_id, library_id) != first
    assert len(_jobs()) == 2


def test_a_running_redo_of_every_library_covers_it(world, auth_headers):
    (whole,) = actions.redo("intro_credits")
    get_job_manager().start_job(whole)

    assert _redo(world, auth_headers) == [whole]
    assert len(_jobs()) == 1


@pytest.mark.parametrize(
    "config",
    [
        {"redo_older": True, "libraries": [], "file_paths": ["/media/tv/a.mkv"]},
        {"libraries": [], "file_paths": []},
        {"redo_older": True, "libraries": [], "file_paths": [], "added_filter": "last_days", "added_last_days": 7},
        {"redo_older": True, "libraries": [], "file_paths": [], "latest_seasons": 1},
    ],
    ids=["files-only", "not-a-redo", "added-filter", "latest-seasons"],
)
def test_other_intro_credits_jobs_dont_cover_it(world, auth_headers, config):
    other = get_job_manager().create_job(library_name="Other", config=config, kind="intro_credits")

    assert _redo(world, auth_headers) != [other.id]


def test_a_finished_redo_is_ignored(world, auth_headers):
    (first,) = _redo(world, auth_headers)
    get_job_manager().complete_job(first)

    assert _redo(world, auth_headers) != [first]


def test_a_library_redo_leaves_the_offer_alone_even_after_it_ends_clean(world, auth_headers):
    before = state.read_state()["intro_credits"]

    (job_id,) = _redo(world, auth_headers)
    get_job_manager().complete_job(job_id)

    assert state.read_state()["intro_credits"] == before
    assert report.redo_since("intro_credits") == before.since


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"server_id": "one"}, "server_id and library_id must both be given as text."),
        ({"library_id": "1"}, "server_id and library_id must both be given as text."),
        ({"server_id": "one", "library_id": ""}, "server_id and library_id must both be given as text."),
        ({"server_id": 1, "library_id": "1"}, "server_id and library_id must both be given as text."),
        ({"server_id": "one", "library_id": None}, "server_id and library_id must both be given as text."),
        ({"server_id": "nope", "library_id": "1"}, "isn't set up or is turned off"),
        ({"server_id": "off", "library_id": "1"}, "isn't set up or is turned off"),
        ({"server_id": "one", "library_id": "9"}, "one doesn't list that library. Check its Libraries tab."),
        ({"server_id": "one", "library_id": "3"}, "Intro & Credits is off for Home videos"),
    ],
)
def test_a_bad_library_is_refused(world, auth_headers, body, message):
    response = world.post(URL, headers=auth_headers, json=body)

    assert response.status_code == 400
    assert message in response.get_json()["error"]
    assert _jobs() == []


@pytest.mark.parametrize("feature", ["previews", "chapter_thumbnails", "loudness", "voice"])
def test_only_intro_credits_can_redo_one_library(world, auth_headers, feature):
    response = world.post(
        f"/api/results-versions/{feature}/redo", headers=auth_headers, json={"server_id": "one", "library_id": "1"}
    )

    assert response.status_code == 400
    assert "only Intro & Credits can redo one library." in response.get_json()["error"]
    assert _jobs() == []


@pytest.mark.parametrize("body", [None, {}])
def test_without_ids_every_library_is_redone(world, auth_headers, body):
    response = world.post(URL, headers=auth_headers, json=body)

    assert response.status_code == 202
    (job,) = _jobs()
    assert job.config["libraries"] == []
    assert job.config[actions.REDO_MARKER] == "intro_credits"
    assert state.read_state()["intro_credits"].offer == "redo"
