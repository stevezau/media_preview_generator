"""The Inspector's "a job is working on this file" check for a scan, whose config lists no files."""

from __future__ import annotations

import os

import pytest

from media_preview_generator.web.job_models import JobStatus, WorkerStatus
from media_preview_generator.web.jobs import get_job_manager
from media_preview_generator.web.routes import _shared_requests, api_inspector
from media_preview_generator.web.settings_manager import get_settings_manager

SHARED_FLASK_APP = "signed_in"


@pytest.fixture
def film(tmp_path, monkeypatch) -> str:
    """A film in an Emby library, the only server."""
    media = tmp_path.resolve() / "media"
    media.mkdir()
    path = media / "Film.mkv"
    path.write_bytes(b"film")
    monkeypatch.setattr(_shared_requests, "MEDIA_ROOT", str(media))
    monkeypatch.setattr(api_inspector, "MEDIA_ROOT", str(media))
    get_settings_manager().set(
        "media_servers",
        [
            {
                "id": "emby-1",
                "type": "emby",
                "name": "Emby",
                "enabled": True,
                "url": "http://emby",
                "auth": {"api_key": "key"},
                "libraries": [{"id": "1", "name": "Films", "remote_paths": [str(media)], "enabled": True}],
                "output": {"adapter": "emby_sidecar", "frame_interval": 10},
            }
        ],
    )
    return str(path)


@pytest.fixture
def scan():
    """A running library scan, and a way to give one of its workers a file as the job runners do."""
    manager = get_job_manager()
    job = manager.create_job(library_name="Library scan", config={})
    manager.start_job(job.id)

    def work_on(path: str, *, job_id: str | None = job.id) -> None:
        manager.update_worker_status("CPU_1", WorkerStatus(worker_id=1, job_id=job_id, current_file=path))

    return job, work_on


def test_a_scan_has_the_file_its_worker_is_on(scan, film):
    job, work_on = scan
    assert _shared_requests.active_job_for(film) is None

    work_on(film)

    found = _shared_requests.active_job_for(film)
    assert (found["id"], found["status"], found["name"]) == (job.id, "running", "Library scan")
    assert _shared_requests.active_job_for(film + ".other") is None


def test_an_idle_workers_row_and_a_finished_jobs_row_name_no_job(scan, film):
    job, work_on = scan
    work_on(film, job_id=None)
    assert _shared_requests.active_job_for(film) is None

    work_on(film)
    job.status = JobStatus.COMPLETED
    assert _shared_requests.active_job_for(film) is None


def test_a_preview_is_not_deleted_while_a_scan_works_on_its_file(client, auth_headers, scan, film):
    _job, work_on = scan
    sidecar = os.path.splitext(film)[0] + "-320-10.bif"
    for made in (sidecar, sidecar + ".meta"):
        with open(made, "w") as f:
            f.write("{}")
    work_on(film)

    resp = client.post("/api/inspector/delete-preview", json={"path": film}, headers=auth_headers)

    assert resp.status_code == 409
    assert resp.get_json()["error"] == "A job is working on this file. Try again when it finishes."
    assert os.path.exists(sidecar) and os.path.exists(sidecar + ".meta")
