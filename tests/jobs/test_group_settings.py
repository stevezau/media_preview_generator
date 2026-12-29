"""The workers a new install starts with: one for each GPU that works, beside the CPU's."""

import pytest

from media_preview_generator.jobs import group_settings
from media_preview_generator.web.settings_manager import get_settings_manager

QUADRO = {"type": "NVIDIA", "device": "cuda:0", "name": "Quadro P5000", "status": "ok"}
IRIS = {"type": "INTEL", "device": "/dev/dri/renderD128", "name": "Iris Xe", "status": "ok"}
BROKEN = {"type": "AMD", "device": "/dev/dri/renderD129", "name": "RX 480", "status": "failed"}


@pytest.fixture
def settings(flask_app):
    return get_settings_manager()


@pytest.fixture
def detected(monkeypatch):
    """What the GPU check finds; a test changes it in place."""
    found: list[dict] = []
    monkeypatch.setattr(group_settings, "ensure_gpu_cache", lambda: found)
    return found


def _workers(settings) -> list[tuple]:
    return [
        (group["name"], member["resource"], member["device"], member["count"], group["enabled"])
        for group in settings.worker_groups
        for member in group["members"]
    ]


CPU = ("CPU workers", "cpu", None, 1, True)


def test_each_working_gpu_gets_one_worker(settings, detected):
    detected[:] = [QUADRO, IRIS, BROKEN]

    group_settings.use_detected_gpus()

    assert _workers(settings) == [
        CPU,
        ("Quadro P5000", "gpu", "cuda:0", 1, True),
        ("Iris Xe", "gpu", "/dev/dri/renderD128", 1, True),
    ]


def test_asking_twice_adds_it_once(settings, detected):
    detected[:] = [QUADRO]
    group_settings.use_detected_gpus()
    revision = settings.worker_groups_revision

    group_settings.use_detected_gpus()

    assert len(_workers(settings)) == 2
    assert settings.worker_groups_revision == revision


def test_a_gpu_that_is_already_in_a_group_keeps_its_own_count(settings, detected):
    detected[:] = [QUADRO]
    group_settings.use_detected_gpus()
    groups = settings.worker_groups
    groups[1]["members"][0]["count"] = 3
    settings.update_worker_groups(groups)
    detected.append(IRIS)

    group_settings.use_detected_gpus()

    assert [row[3] for row in _workers(settings)] == [1, 3, 1]


def test_a_nodes_gpu_at_the_same_path_is_another_gpu(settings, detected):
    detected[:] = [IRIS]
    group_settings.use_detected_gpus()
    groups = settings.worker_groups
    groups[1]["id"] = "nuc"
    groups[1]["members"][0]["node"] = "node-1"
    settings.set("nodes", [{"id": "node-1", "name": "NUC"}])
    settings.update_worker_groups(groups)

    group_settings.use_detected_gpus()

    assert [member.get("node") for group in settings.worker_groups for member in group["members"]] == [
        None,
        "node-1",
        None,
    ]


def test_no_gpu_leaves_the_cpu_worker_alone(settings, detected):
    revision = settings.worker_groups_revision

    group_settings.use_detected_gpus()

    assert _workers(settings) == [CPU]
    assert settings.worker_groups_revision == revision


def test_a_finished_install_is_never_changed(settings, detected):
    """There, a GPU without workers is what the user chose."""
    detected[:] = [QUADRO]
    settings.set("setup_complete", True)

    group_settings.use_detected_gpus()

    assert _workers(settings) == [CPU]


@pytest.mark.parametrize("path", ["/api/setup/workers", "/api/setup/skip"])
def test_the_wizard_and_skipping_it_both_use_the_gpu(flask_app, auth_headers, settings, detected, path):
    detected[:] = [QUADRO]

    answer = flask_app.test_client().post(path, headers=auth_headers)

    assert answer.status_code == 200
    assert ("Quadro P5000", "gpu", "cuda:0", 1, True) in _workers(settings)
