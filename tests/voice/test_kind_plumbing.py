"""Voice activity is a CPU-only job kind: a GPU worker never takes it."""

from __future__ import annotations

import pytest

from media_preview_generator.jobs.worker import WorkerPool
from tests.helpers.worker_groups import group, member

GPU = [("cuda", "cuda:0", {"name": "Test GPU", "workers": 1, "ffmpeg_threads": 2})]


@pytest.mark.parametrize("resource", ["cpu", "gpu"])
def test_only_a_cpu_worker_takes_voice_even_when_a_gpu_group_lists_it(resource):
    pool = WorkerPool(0, 0, GPU)
    device_member = member("m1", resource, "cuda:0" if resource == "gpu" else None, 1, ["previews", "voice"])
    pool.reconcile_groups([group("g1", device_member)], GPU)

    assert pool._find_available_worker(kind="previews") is not None
    assert (pool._find_available_worker(kind="voice") is not None) == (resource == "cpu")
