"""Two Intro & Credits jobs on one file, on the real dispatcher, workers and pipeline."""

from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.marker_types import MarkerType, Source
from media_preview_generator.markers import pipeline
from media_preview_generator.markers.pipeline_context import LocalDetectorSpec
from media_preview_generator.processing.ffmpeg_exits import CodecNotSupportedError
from media_preview_generator.processing.types import ProcessableItem
from media_preview_generator.servers.base import ServerType
from tests.helpers.pools import counted_pool
from tests.helpers.waiting import wait_for
from tests.markers.fakes import ready_publisher
from tests.markers.pipeline_helpers import (
    CHAPTERS_BOTH,
    _ctx,
    _probe,
    _registry,
    detector_answer,
    patched_publisher_for,
)

pytest_plugins = ("tests.helpers.dispatcher",)

# A pair of jobs that gets anywhere finishes in about a second.
CAP_S = 20.0
GPUS = [("NVIDIA", "cuda:0", {"name": "GPU 0"}), ("NVIDIA", "cuda:1", {"name": "GPU 1"})]


def _config():
    config = MagicMock()
    config.cpu_threads = 2
    config.gpu_threads = 0
    config.scan_workers = 2
    config.server_id_filter = None
    return config


@pytest.mark.parametrize("apart_s", [0.0, 0.005], ids=["together", "5ms-apart"])
@pytest.mark.parametrize("gpus", [False, True], ids=["cpu-workers", "gpus-that-cant-decode"])
def test_two_jobs_on_one_file_both_finish(store, media, make_dispatcher, gpus, apart_s):
    reads: list[str | None] = []
    release = threading.Event()

    def detect(rec, *, gpu, **kwargs):
        if gpu is not None:
            raise CodecNotSupportedError("the GPU can't decode this")
        assert release.wait(CAP_S * 2)
        reads.append(gpu)
        return detector_answer()

    spec = LocalDetectorSpec(Source.CREDITS_TEXT, frozenset({MarkerType.CREDITS}), detect, reads_every_answer=True)
    registry = _registry(media, ServerType.PLEX)
    pool = (
        counted_pool(cpu_workers=0, gpu_workers=2, selected_gpus=GPUS)
        if gpus
        else counted_pool(cpu_workers=2, gpu_workers=0, selected_gpus=[])
    )
    dispatcher = make_dispatcher(pool)
    item = ProcessableItem(canonical_path=media, server_id="plex-1", title="Pilot")
    plex = ready_publisher()

    with (
        patch.object(pipeline, "probe_media", return_value=_probe(CHAPTERS_BOTH)),
        patched_publisher_for(side_effect=lambda server, cfg, **kw: plex),
        patch("media_preview_generator.jobs.worker.notify_file_result"),
        patch("media_preview_generator.jobs.file_results.notify_file_result"),
        patch("media_preview_generator.jobs.worker.get_gpu_fallback_tracker"),
        patch("media_preview_generator.web.jobs.get_job_manager"),
    ):
        trackers = []
        try:
            for job_id in ("first", "second"):
                ctx = _ctx(store, registry, detectors=(spec,))
                ctx.busy_writes_retried = True
                trackers.append(
                    dispatcher.submit_items(
                        job_id,
                        [item],
                        _config(),
                        MagicMock(),
                        kind="intro_credits",
                        handlers=pipeline.kind_handlers(ctx),
                    )
                )
                time.sleep(apart_s)
            # The read goes on only once the other job's worker has met it, so the two jobs always contend.
            wait_for(lambda: any(t.held for t in trackers), timeout=CAP_S, what="one job to keep the file aside")
            release.set()
            finished = [tracker.wait(timeout=CAP_S) for tracker in trackers]
        finally:
            release.set()
            for tracker in trackers:
                tracker.cancel()  # a job that never finished mustn't run on
            dispatcher.shutdown()

    assert finished == [True, True]
    assert reads == [None]
    outcomes = sorted(key for tracker in trackers for key, count in tracker.outcome_counts.items() if count)
    assert outcomes == ["markers_published", "markers_up_to_date"]
    assert [(tracker.failed, tracker.successful) for tracker in trackers] == [(0, 1), (0, 1)]
    assert plex.write.call_count == 1
