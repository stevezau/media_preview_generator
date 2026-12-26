"""What POST /api/jobs, /api/jobs/manual and the audio and marker job routes make of the request they are sent."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from media_preview_generator.allowed_paths import PATH_OUTSIDE_MEDIA_ROOT
from media_preview_generator.servers.base import Library, ServerConfig, ServerType
from media_preview_generator.servers.ownership import server_owns_path
from media_preview_generator.web.job_models import JobStatus
from media_preview_generator.web.jobs import get_job_manager
from media_preview_generator.web.routes import _shared_requests, api_jobs
from media_preview_generator.web.routes._helpers import SERVER_NOT_FOUND
from media_preview_generator.web.settings_manager import get_settings_manager
from tests.helpers.sign_in import sign_in

SHARED_FLASK_APP = "signed_in"


@pytest.fixture
def client(shared_flask_app):
    get_settings_manager().set(
        "media_servers",
        [
            {
                "id": "plex",
                "type": "plex",
                "name": "Plex",
                "enabled": True,
                "libraries": [{"id": "1", "name": "TV"}, {"id": "2", "name": "Movies"}],
            },
            {
                "id": "jf",
                "type": "jellyfin",
                "name": "Jellyfin",
                "enabled": True,
                "libraries": [{"id": "9", "name": "TV"}],
            },
        ],
    )
    client = shared_flask_app.test_client()
    sign_in(client)
    return client


@pytest.fixture
def started():
    """Every ``(job id, overrides)`` the scan and manual routes start, without starting a thread."""
    calls: list[tuple] = []
    with patch.object(api_jobs, "start_job_async", side_effect=lambda *args: calls.append(args)):
        yield calls


@pytest.fixture
def episode(tmp_path, monkeypatch) -> Path:
    """An episode in a library whose show folder links to another disk, both inside the media folder."""
    disk = tmp_path / "disk1" / "Show"
    disk.mkdir(parents=True)
    (disk / "S01E01.mkv").touch()
    library = tmp_path / "media" / "TV"
    library.mkdir(parents=True)
    (library / "Show").symlink_to(disk)
    monkeypatch.setattr(api_jobs, "MEDIA_ROOT", str(tmp_path))
    monkeypatch.setattr(_shared_requests, "MEDIA_ROOT", str(tmp_path))
    return library / "Show" / "S01E01.mkv"


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/jobs", {}),
        ("/api/jobs/manual", {"file_paths": ["/media/TV/ep.mkv"]}),
        ("/api/jobs/{finished}/reprocess", {}),
    ],
    ids=["scan", "files", "re-run"],
)
def test_a_new_job_that_cant_be_started_is_failed_with_the_reason(client, path, body):
    manager = get_job_manager()
    if "{finished}" in path:
        finished = manager.create_job(library_name="TV")
        manager.start_job(finished.id)
        manager.complete_job(finished.id)
        path = path.format(finished=finished.id)

    with patch.object(api_jobs, "start_job_async", side_effect=RuntimeError("can't start new thread")):
        response = client.post(path, json=body)

    assert response.status_code == 201
    job = manager.get_job(response.get_json()["id"])
    assert job.status == JobStatus.FAILED
    assert job.error == "Couldn't start this job: RuntimeError: can't start new thread. Reprocess the job."


class TestLibraryNames:
    @pytest.mark.parametrize(
        "body",
        [
            {"library_names": ["Films"]},
            {"library_names": ["TV", "Films"]},
            {"config": {"selected_libraries": ["Films"]}},
            {"library_names": ["Movies"], "server_id": "jf"},
        ],
        ids=["unknown", "one-unknown", "in-config", "not-on-the-pinned-server"],
    )
    def test_a_name_no_server_of_the_job_has_is_refused(self, client, started, body):
        response = client.post("/api/jobs", json=body)

        assert response.status_code == 400
        assert response.get_json()["error"].startswith("No library named ")
        assert started == []
        assert get_job_manager().get_all_jobs() == []

    def test_names_given_in_config_limit_the_job(self, client, started):
        response = client.post("/api/jobs", json={"config": {"selected_libraries": ["TV"]}})

        assert response.status_code == 201
        ((_job_id, overrides),) = started
        assert overrides["selected_libraries"] == ["TV"]

    @pytest.mark.parametrize("key", ["selected_libraries", "selected_library_ids"])
    def test_a_selection_in_config_that_isnt_a_list_is_refused(self, client, started, key):
        response = client.post("/api/jobs", json={"config": {key: "TV"}})

        assert response.status_code == 400
        assert response.get_json() == {"error": f"{key} must be a list of text values"}
        assert started == []


class TestTheServerARequestNames:
    BODIES = [
        ("/api/jobs", {}),
        ("/api/jobs", {"library_ids": ["1"]}),
        ("/api/jobs", {"library_names": ["TV"]}),
        ("/api/jobs/manual", {"file_paths": ["/media/TV/ep.mkv"]}),
    ]
    IDS = ["every-library", "library-of-another-server", "library-by-name", "files"]

    @pytest.mark.parametrize(("path", "body"), BODIES, ids=IDS)
    @pytest.mark.parametrize("server_id", ["deleted-server", ["plex"], {"id": "plex"}, 7])
    def test_a_server_that_isnt_configured_is_refused(self, client, started, path, body, server_id):
        response = client.post(path, json={**body, "server_id": server_id})

        assert response.status_code == 400
        assert response.get_json() == {"error": SERVER_NOT_FOUND}
        assert started == []
        assert get_job_manager().get_all_jobs() == []

    @pytest.mark.parametrize(("path", "body"), BODIES, ids=IDS)
    @pytest.mark.parametrize("unset", [{}, {"server_id": None}, {"server_id": ""}], ids=["absent", "null", "empty"])
    def test_no_server_id_leaves_the_choice_to_the_app(self, client, started, path, body, unset):
        response = client.post(path, json={**body, **unset})

        assert response.status_code == 201
        ((_job_id, overrides),) = started
        # The library id belongs to one server only, so that job is pinned to it; the others go to every server.
        assert overrides.get("server_id") == ("plex" if "library_ids" in body else None)

    @pytest.mark.parametrize(("path", "body"), BODIES, ids=IDS)
    def test_a_configured_server_pins_the_job(self, client, started, path, body):
        response = client.post(path, json={**body, "server_id": "jf"})

        assert response.status_code == 201
        ((job_id, overrides),) = started
        job = get_job_manager().get_job(job_id)
        assert overrides["server_id"] == "jf"
        # What a restart before the job's thread starts would revive it from.
        assert job.config == overrides
        assert (job.server_id, job.server_name, job.server_type) == ("jf", "Jellyfin", "jellyfin")


class TestAFileBehindASymlinkedFolder:
    """A library is a folder prefix, so a job has to keep the path the library has, not the one the link leads to."""

    @staticmethod
    def _owned(path: str, episode: Path) -> bool:
        library = Library(id="1", name="TV", remote_paths=(str(episode.parent.parent),), enabled=True)
        server = ServerConfig(
            id="plex", type=ServerType.PLEX, name="Plex", enabled=True, url="", auth={}, libraries=[library]
        )
        return server_owns_path(path, server) is not None

    def test_a_preview_job_keeps_the_library_path(self, client, started, episode):
        response = client.post("/api/jobs/manual", json={"file_paths": [str(episode)]})

        assert response.status_code == 201
        ((_job_id, overrides),) = started
        assert overrides["webhook_paths"] == [str(episode)]
        assert self._owned(overrides["webhook_paths"][0], episode)

    @pytest.mark.parametrize("path", ["/api/markers/jobs", "/api/loudness/jobs", "/api/voice/jobs"])
    def test_the_other_jobs_keep_the_library_path(self, client, episode, path):
        with (
            patch("media_preview_generator.markers.triggers.start_intro_credits_job_async"),
            patch("media_preview_generator.loudness.job.start_loudness_job_async"),
            patch("media_preview_generator.voice.job.start_voice_job_async"),
        ):
            response = client.post(path, json={"file_paths": [str(episode)]})

        assert response.status_code == 201, response.get_json()
        (job,) = get_job_manager().get_all_jobs()
        assert job.config["file_paths"] == [str(episode)]
        assert self._owned(job.config["file_paths"][0], episode)

    @pytest.mark.parametrize("path", ["/api/jobs/manual", "/api/markers/jobs", "/api/loudness/jobs", "/api/voice/jobs"])
    def test_a_relative_path_is_refused(self, client, started, path):
        response = client.post(path, json={"file_paths": ["TV/ep.mkv"]})

        assert response.status_code == 400
        assert response.get_json()["error"] == f"{PATH_OUTSIDE_MEDIA_ROOT} (TV/ep.mkv)"
        assert get_job_manager().get_all_jobs() == []

    @pytest.mark.parametrize("path", ["/api/jobs/manual", "/api/markers/jobs", "/api/loudness/jobs", "/api/voice/jobs"])
    def test_a_link_out_of_the_media_folder_is_refused(self, client, started, episode, monkeypatch, path):
        media = str(episode.parent.parent.parent)
        monkeypatch.setattr(api_jobs, "MEDIA_ROOT", media)
        monkeypatch.setattr(_shared_requests, "MEDIA_ROOT", media)

        response = client.post(path, json={"file_paths": [str(episode)]})

        assert response.status_code == 400
        assert response.get_json()["error"] == f"{PATH_OUTSIDE_MEDIA_ROOT} ({episode})"
        assert get_job_manager().get_all_jobs() == []

    @pytest.mark.parametrize("typed", ["{folder}//{name}", "{folder}/../Show/./{name}", "/{folder}/{name}"])
    def test_a_loosely_typed_path_is_tidied(self, client, started, episode, typed):
        body = {"file_paths": [typed.format(folder=episode.parent, name=episode.name)]}

        assert client.post("/api/jobs/manual", json=body).status_code == 201
        ((_job_id, overrides),) = started
        assert overrides["webhook_paths"] == [str(episode)]
