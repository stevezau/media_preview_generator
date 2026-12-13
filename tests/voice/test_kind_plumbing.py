"""Voice activity is a CPU-only, self-paused job kind that shares the loudness plumbing."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from media_preview_generator.jobs.worker import WorkerPool
from media_preview_generator.worker_groups import supports_job, validate_worker_groups


def test_gpu_worker_never_gets_voice():
    pool = WorkerPool.__new__(WorkerPool)
    pool._policies = None
    pool._workers_lock = MagicMock()
    gpu = SimpleNamespace(worker_type="GPU", allowed_job_types=None)
    cpu = SimpleNamespace(worker_type="CPU", allowed_job_types=None)
    assert not pool._worker_supports_kind(gpu, "voice", budget=False)
    assert pool._worker_supports_kind(cpu, "voice", budget=False)


def _member(resource, job_types):
    return {
        "id": "m1",
        "resource": resource,
        "device": "cuda:0" if resource == "gpu" else None,
        "count": 1,
        "job_types": job_types,
    }


def _group(member):
    return {
        "id": "g1",
        "name": "Off-hours",
        "enabled": True,
        "availability": {"mode": "always", "windows": []},
        "members": [member],
    }


def test_gpu_group_with_voice_refused():
    with pytest.raises(ValueError, match="voice activity on Plex needs CPU workers"):
        validate_worker_groups([_group(_member("gpu", ["previews", "voice"]))])
    assert not supports_job(_member("gpu", ["voice"]), "voice")
    assert supports_job(_member("cpu", ["voice"]), "voice")


def test_default_cpu_group_lists_voice():
    from media_preview_generator.worker_groups import groups_from_legacy

    groups = groups_from_legacy(
        {"cpu_threads": 2, "gpu_config": [{"device": "cuda:0", "enabled": True, "workers": 1}]},
    )
    kinds = {g["members"][0]["resource"]: g["members"][0]["job_types"] for g in groups}
    assert "voice" in kinds["cpu"]
    assert "voice" not in kinds["gpu"]
