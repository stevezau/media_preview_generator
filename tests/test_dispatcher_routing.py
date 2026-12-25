"""Routing rules label preview files with what they need from a worker, matched to what workers offer (``jobs.routing``).

The checking stage asks the rules a job switches on before it queues a file (``JobDispatcher._queue_for_generation``);
``JobDispatcher._claim_worker`` keeps a file labelled as needing a GPU off CPU workers while a GPU worker runs previews,
busy or not, and hands it to any worker once none does. These tests route by a neutral test rule (AV1 files need a GPU);
the HDR rule's own tests are in test_hdr_detection.py.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from unittest.mock import MagicMock, call, patch

import pytest
from loguru import logger

from media_preview_generator.jobs import dispatcher as dispatcher_module
from media_preview_generator.jobs import routing
from media_preview_generator.jobs.dispatcher import (
    EXCLUDED_SCAN_LIMIT,
    JobDispatcher,
    JobTracker,
    _forget_file_limits,
    _nodes_off,
)
from media_preview_generator.jobs.routing import NEEDS, PREFERS, Requirement, Rule, file_requirement
from media_preview_generator.jobs.worker import Worker, WorkerPool
from media_preview_generator.processing.generator import CodecNotSupportedError
from media_preview_generator.processing.multi_server import MultiServerResult, MultiServerStatus
from tests.dispatcher_helpers import (
    QUADRO,
    add_node_gpu,
    dispatch_config,
    fresh_dispatch_state,
    job_log,
    named_pool,
    queued_items,
)

MEDIAINFO = "media_preview_generator.processing.generator.MediaInfo"
PROCESS = "media_preview_generator.processing.multi_server.process_canonical_path"


def _av1_reason(media_info) -> str | None:
    tracks = getattr(media_info, "video_tracks", None) or []
    return "AV1" if tracks and tracks[0].format == "AV1" else None


AV1_RULE = Rule(
    id="av1",
    title="AV1 files on GPUs",
    description="Labels AV1 files as needing a GPU.",
    strength=NEEDS,
    default=False,
    match=_av1_reason,
)


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    with fresh_dispatch_state():
        monkeypatch.setattr(routing, "RULES", (AV1_RULE,))
        yield


def _config(*, rule_on: bool = True):
    return dispatch_config(scan_workers=4, routing_rules={"av1": rule_on})


def _job(*paths: str, labelled: tuple[str, ...] = ()) -> JobTracker:
    """A previews job with ``paths`` queued for the workers, ``labelled`` among them needing a GPU as the check left them."""
    tracker = JobTracker("j1", queued_items(), _config(), MagicMock())
    tracker.item_queue.extend(queued_items(*paths))
    tracker.requirements.update({path: _needs_gpu("AV1") for path in labelled})
    tracker.needed.update(tracker.requirements)
    return tracker


def _needs_gpu(reason: str) -> Requirement:
    return Requirement(reason, needs=True)


def _prefers_gpu(reason: str) -> Requirement:
    return Requirement(reason, needs=False)


def _media_info(video_format: str) -> MagicMock:
    return MagicMock(video_tracks=[MagicMock(format=video_format)])


class TestClaim:
    """Which free worker takes which queued file (``_claim_worker``)."""

    def test_a_labelled_file_takes_the_free_gpu(self):
        pool = named_pool("quadro", "cpu")
        tracker = _job("/m/dune.mkv", labelled=("/m/dune.mkv",))

        worker, item = JobDispatcher(pool)._claim_worker(tracker, [])

        assert (worker, item.canonical_path) == (pool.workers[0], "/m/dune.mkv")

    def test_a_labelled_file_waits_for_the_busy_gpu_while_the_cpu_takes_a_later_unlabelled_file(self):
        pool = named_pool("quadro", "cpu")
        pool.workers[0].is_busy = True
        tracker = _job("/m/dune.mkv", "/m/news.mkv", labelled=("/m/dune.mkv",))

        worker, item = JobDispatcher(pool)._claim_worker(tracker, [])

        assert (worker, item.canonical_path) == (pool.workers[1], "/m/news.mkv")
        assert [i.canonical_path for i in tracker.item_queue] == ["/m/dune.mkv"]

    def test_the_cpu_stays_free_while_only_labelled_files_wait_and_the_gpu_takes_one_once_free(self):
        pool = named_pool("quadro", "cpu")
        quadro = pool.workers[0]
        quadro.is_busy = True
        tracker = _job("/m/dune.mkv", "/m/arrival.mkv", labelled=("/m/dune.mkv", "/m/arrival.mkv"))
        dispatcher = JobDispatcher(pool)

        assert dispatcher._claim_worker(tracker, []) is None
        assert not pool.workers[1].is_busy  # the CPU wasn't claimed and left claimed
        quadro.is_busy = False
        worker, item = dispatcher._claim_worker(tracker, [])

        assert (worker, item.canonical_path) == (quadro, "/m/dune.mkv")

    def test_an_unlabelled_file_takes_the_free_cpu_while_a_labelled_file_waits_for_the_gpu(self):
        pool = named_pool("quadro", "cpu")
        tracker = _job("/m/news.mkv", "/m/dune.mkv", labelled=("/m/dune.mkv",))
        dispatcher = JobDispatcher(pool)

        first = dispatcher._claim_worker(tracker, [])
        second = dispatcher._claim_worker(tracker, [])

        assert (first[0], first[1].canonical_path) == (pool.workers[1], "/m/news.mkv")
        assert (second[0], second[1].canonical_path) == (pool.workers[0], "/m/dune.mkv")

    def test_an_unlabelled_file_goes_to_the_cpu_when_the_gpu_is_busy(self):
        pool = named_pool("quadro", "cpu")
        pool.workers[0].is_busy = True

        worker, item = JobDispatcher(pool)._claim_worker(_job("/m/dune.mkv"), [])

        assert (worker, item.canonical_path) == (pool.workers[1], "/m/dune.mkv")

    def test_with_no_gpu_worker_a_labelled_file_goes_to_the_cpu(self):
        pool = named_pool("cpu")

        worker, item = JobDispatcher(pool)._claim_worker(_job("/m/dune.mkv", labelled=("/m/dune.mkv",)), [])

        assert (worker, item.canonical_path) == (pool.workers[0], "/m/dune.mkv")

    @pytest.mark.parametrize("why", ["being-removed", "no-previews", "frozen-job"])
    def test_a_labelled_file_doesnt_wait_for_a_gpu_that_wont_take_previews(self, why):
        pool = named_pool("quadro", "cpu")
        quadro = pool.workers[0]
        quadro.is_busy = True
        dispatcher = JobDispatcher(pool)
        frozen: frozenset[str] = frozenset()
        if why == "being-removed":
            quadro._pending_removal = True
        elif why == "no-previews":
            quadro.allowed_job_types = frozenset({"intro_credits"})
        else:
            quadro.current_job_id = "night"
            frozen = frozenset({"night"})

        worker, item = dispatcher._claim_worker(_job("/m/dune.mkv", labelled=("/m/dune.mkv",)), [], frozen_jobs=frozen)

        assert (worker, item.canonical_path) == (pool.workers[1], "/m/dune.mkv")

    def test_a_labelled_file_every_gpu_refused_goes_to_the_cpu(self):
        pool = named_pool("quadro", "cpu")
        pool.workers[0].is_busy = True
        tracker = _job("/m/dune.mkv", labelled=("/m/dune.mkv",))
        tracker.gpus_refused["/m/dune.mkv"] = {f"gpu:{QUADRO}": "Quadro M1200"}
        tracker.refused_keys["/m/dune.mkv"] = frozenset({f"gpu:{QUADRO}"})

        worker, item = JobDispatcher(pool)._claim_worker(tracker, [])

        assert (worker, item.canonical_path) == (pool.workers[1], "/m/dune.mkv")

    def test_a_labelled_file_one_gpu_refused_waits_for_the_other_gpu(self):
        pool = named_pool("quadro", "intel", "cpu")
        intel = pool.workers[1]
        intel.is_busy = True
        tracker = _job("/m/dune.mkv", "/m/news.mkv", labelled=("/m/dune.mkv",))
        tracker.gpus_refused["/m/dune.mkv"] = {f"gpu:{QUADRO}": "Quadro M1200"}
        tracker.refused_keys["/m/dune.mkv"] = frozenset({f"gpu:{QUADRO}"})
        dispatcher = JobDispatcher(pool)

        first = dispatcher._claim_worker(tracker, [])
        second = dispatcher._claim_worker(tracker, [])
        intel.is_busy = False
        third = dispatcher._claim_worker(tracker, [])

        assert (first[0], first[1].canonical_path) == (
            pool.workers[2],
            "/m/news.mkv",
        )  # the CPU, for the unlabelled file
        assert second is None  # the Quadro is free, but the file waits for the Intel
        assert (third[0], third[1].canonical_path) == (intel, "/m/dune.mkv")

    def test_a_job_with_node_limits_keeps_its_labelled_files_off_the_cpu_too(self):
        pool = named_pool("quadro", "cpu")
        pool.workers[0].is_busy = True
        tracker = _job("/m/dune.mkv", "/m/news.mkv", labelled=("/m/dune.mkv",))
        tracker.excluded_nodes["/m/elsewhere.mkv"] = {"n1": "NAS"}  # another file's: the job is checked file by file

        worker, item = JobDispatcher(pool)._claim_worker(tracker, [])

        assert (worker, item.canonical_path) == (pool.workers[1], "/m/news.mkv")
        assert [i.canonical_path for i in tracker.item_queue] == ["/m/dune.mkv"]

    def test_a_gpu_freeing_up_is_seen_on_the_next_pass(self, monkeypatch):
        monkeypatch.setattr(dispatcher_module, "GPU_WAIT_RECHECK_S", 3600)
        pool = named_pool("quadro", "cpu")
        quadro = pool.workers[0]
        quadro.is_busy = True
        tracker = _job("/m/dune.mkv", labelled=("/m/dune.mkv",))
        dispatcher = JobDispatcher(pool)

        with patch.object(dispatcher, "_first_free_file", wraps=dispatcher._first_free_file) as sweep:
            assert dispatcher._claim_worker(tracker, []) is None
            assert dispatcher._claim_worker(tracker, []) is None  # nothing changed: no second sweep
            quadro.is_busy = False
            worker, item = dispatcher._claim_worker(tracker, [])

        assert sweep.call_count == 2
        assert (worker, item.canonical_path) == (quadro, "/m/dune.mkv")

    @pytest.mark.parametrize("frozen", [True, False], ids=["frozen", "running"])
    def test_a_dispatch_pass_hands_a_labelled_file_to_the_cpu_only_when_the_busy_gpus_job_is_frozen(self, frozen):
        pool = named_pool("quadro", "cpu")
        quadro = pool.workers[0]
        quadro.is_busy, quadro.current_job_id = True, "night"
        dispatcher = JobDispatcher(pool)
        night = JobTracker("night", queued_items(), _config(), MagicMock(), callbacks={"freeze_check": lambda: frozen})
        dispatcher._trackers.update(night=night, j1=_job("/m/dune.mkv", labelled=("/m/dune.mkv",)))

        with patch.object(Worker, "assign_task", autospec=True) as assign:
            dispatcher._assign_tasks()

        if frozen:  # its schedule may keep the Quadro busy for hours
            worker, item = assign.call_args.args[:2]
            assert (worker, item.canonical_path) == (pool.workers[1], "/m/dune.mkv")
        else:
            assign.assert_not_called()


class TestNodes:
    """A labelled file waits only for a GPU it can go to: never for one on a node that can't see it."""

    def test_it_waits_for_the_busy_local_gpu_not_the_free_node_gpu_that_cant_see_it(self):
        pool = add_node_gpu(named_pool("quadro", "cpu"))
        quadro = pool.workers[0]
        quadro.is_busy = True
        tracker = _job("/m/dune.mkv", labelled=("/m/dune.mkv",))
        tracker.excluded_nodes["/m/dune.mkv"] = {"n1": "NAS"}
        dispatcher = JobDispatcher(pool)

        assert dispatcher._claim_worker(tracker, []) is None
        quadro.is_busy = False
        worker, item = dispatcher._claim_worker(tracker, [])

        assert (worker, item.canonical_path) == (quadro, "/m/dune.mkv")

    def test_it_goes_to_the_cpu_when_the_only_gpu_is_on_a_node_that_cant_see_it(self):
        pool = add_node_gpu(named_pool("cpu"))
        tracker = _job("/m/dune.mkv", labelled=("/m/dune.mkv",))
        tracker.excluded_nodes["/m/dune.mkv"] = {"n1": "NAS"}

        worker, item = JobDispatcher(pool)._claim_worker(tracker, [])

        assert (worker, item.canonical_path) == (pool.workers[0], "/m/dune.mkv")

    def test_it_goes_to_the_cpu_when_the_only_gpu_is_busy_on_a_node_that_cant_see_it(self):
        pool = add_node_gpu(named_pool("cpu"))
        pool.workers[1].is_busy = True  # the NAS's GPU, the only one
        tracker = _job("/m/dune.mkv", labelled=("/m/dune.mkv",))
        tracker.excluded_nodes["/m/dune.mkv"] = {"n1": "NAS"}

        worker, item = JobDispatcher(pool)._claim_worker(tracker, [])

        assert (worker, item.canonical_path) == (pool.workers[0], "/m/dune.mkv")

    def test_a_free_node_gpu_takes_it(self):
        pool = add_node_gpu(named_pool("cpu"))

        worker, item = JobDispatcher(pool)._claim_worker(_job("/m/dune.mkv", labelled=("/m/dune.mkv",)), [])

        assert (worker.node_id, item.canonical_path) == ("n1", "/m/dune.mkv")


class TestGroups:
    """A GPU group that can't run previews now leaves no GPU worker to wait for (``WorkerPool.reconcile_groups``)."""

    @staticmethod
    def _groups(*, gpu_enabled: bool = True, gpu_job_types: tuple[str, ...] = ("previews",)) -> list[dict]:
        def group(group_id: str, member: dict, enabled: bool = True) -> dict:
            return {
                "id": group_id,
                "name": group_id.upper(),
                "enabled": enabled,
                "availability": {"mode": "always", "windows": []},
                "members": [{"id": "m1", "count": 1, **member}],
            }

        return [
            group("gpu", {"resource": "gpu", "device": QUADRO, "job_types": list(gpu_job_types)}, gpu_enabled),
            group("cpu", {"resource": "cpu", "device": None, "job_types": ["previews"]}),
        ]

    @pytest.mark.parametrize(
        ("groups", "gpu_takes_it"),
        [
            ({}, True),
            ({"gpu_enabled": False}, False),
            ({"gpu_job_types": ("intro_credits",)}, False),
        ],
        ids=["gpu-group-runs-previews", "gpu-group-switched-off", "gpu-group-without-previews"],
    )
    def test_a_labelled_file_waits_only_for_a_gpu_group_that_runs_previews(self, groups, gpu_takes_it):
        selected = [("nvidia", QUADRO, {"name": "Quadro M1200", "ffmpeg_threads": 2})]
        pool = WorkerPool(cpu_workers=0, gpu_workers=0, selected_gpus=selected)
        pool.reconcile_groups(self._groups(**groups), selected)
        gpus = [w for w in pool.workers if w.worker_type == "GPU"]
        for gpu in gpus:
            gpu.is_busy = True
        tracker = _job("/m/dune.mkv", labelled=("/m/dune.mkv",))

        claimed = JobDispatcher(pool)._claim_worker(tracker, [])

        if gpu_takes_it:
            assert claimed is None  # the busy GPU is waited for
        else:
            worker, item = claimed
            assert (worker.worker_type, item.canonical_path) == ("CPU", "/m/dune.mkv")


class TestFindWorker:
    def test_requiring_a_gpu_finds_a_free_gpu_worker_and_never_the_cpu(self):
        pool = named_pool("cpu", "quadro", "intel")
        quadro, intel = pool.workers[1], pool.workers[2]

        assert pool._find_available_worker(kind="previews", gpu_only=True) is quadro
        assert pool._find_available_worker(kind="previews", gpu_only=True, exclude_gpus={f"gpu:{QUADRO}"}) is intel
        quadro.is_busy = intel.is_busy = True
        assert pool._find_available_worker(kind="previews", gpu_only=True) is None
        assert pool._find_available_worker(kind="previews") is pool.workers[0]


class TestCheck:
    """The checking stage marks a file before it queues it (``_queue_for_generation``)."""

    @staticmethod
    def _check(tracker, item, media_info, *, result_path: str | None = None):
        dispatcher = JobDispatcher(named_pool("quadro", "cpu"))
        result = MultiServerResult(
            canonical_path=result_path or item.canonical_path, status=MultiServerStatus.NEEDS_GENERATION
        )
        with (
            patch(PROCESS, return_value=result),
            patch(MEDIAINFO) as mediainfo,
        ):
            mediainfo.parse.side_effect = media_info
            dispatcher._run_check(tracker, item)
        return mediainfo.parse

    def test_the_check_queues_a_labelled_file_with_its_requirement_and_reads_only_its_headers(self):
        tracker = JobTracker("j1", queued_items(), _config(), MagicMock())
        (item,) = queued_items("/m/Film (2020).mkv")

        parse = self._check(tracker, item, lambda path, **_kw: _media_info("AV1"))

        assert list(tracker.item_queue) == [item]
        assert tracker.requirements == {item.canonical_path: _needs_gpu("AV1")}
        assert parse.call_args_list == [call(item.canonical_path, parse_speed=0)]

    def test_the_check_queues_a_file_no_rule_labels_as_it_is(self):
        tracker = JobTracker("j1", queued_items(), _config(), MagicMock())
        (item,) = queued_items("/m/Film (2020).mkv")

        self._check(tracker, item, lambda path, **_kw: _media_info("HEVC"))

        assert list(tracker.item_queue) == [item]
        assert tracker.requirements == {}

    def test_with_the_setting_off_the_check_reads_nothing_and_marks_nothing(self):
        tracker = JobTracker("j1", queued_items(), _config(rule_on=False), MagicMock())
        (item,) = queued_items("/m/Film (2020).mkv")

        parse = self._check(tracker, item, lambda path, **_kw: _media_info("AV1"))

        assert list(tracker.item_queue) == [item]
        assert tracker.requirements == {}
        parse.assert_not_called()

    def test_a_config_that_doesnt_say_true_leaves_the_setting_off(self):
        config = _config()
        config.routing_rules = {"av1": MagicMock()}  # truthy, but not True: no stray mock switches a rule on
        tracker = JobTracker("j1", queued_items(), config, MagicMock())
        (item,) = queued_items("/m/dune.mkv")

        parse = self._check(tracker, item, lambda path, **_kw: _media_info("AV1"))

        assert tracker.requirements == {}
        parse.assert_not_called()

    def test_the_check_reads_the_file_where_the_check_found_it(self):
        tracker = JobTracker("j1", queued_items(), _config(), MagicMock())
        (item,) = queued_items("/disk3/Film (2020).mkv")

        parse = self._check(tracker, item, lambda path, **_kw: _media_info("AV1"), result_path="/disk/Film (2020).mkv")

        assert parse.call_args_list == [call("/disk/Film (2020).mkv", parse_speed=0)]
        assert set(tracker.requirements) == {"/disk3/Film (2020).mkv"}  # the queued item's path

    def test_a_file_whose_check_raised_is_queued_without_reading_it_again(self):
        tracker = JobTracker("j1", queued_items(), _config(), MagicMock())
        (item,) = queued_items("/m/dune.mkv")
        dispatcher = JobDispatcher(named_pool("quadro", "cpu"))

        with (
            patch(
                PROCESS,
                side_effect=RuntimeError("server API down"),
            ),
            patch(MEDIAINFO) as mediainfo,
        ):
            mediainfo.parse.return_value = _media_info("AV1")
            dispatcher._run_check(tracker, item)

        assert list(tracker.item_queue) == [item]
        assert tracker.requirements == {}  # its mount may be stalled: its worker reads it anyway
        mediainfo.parse.assert_not_called()

    def test_a_job_cancelled_during_the_read_queues_nothing(self):
        tracker = JobTracker("j1", queued_items(), _config(), MagicMock())
        (item,) = queued_items("/m/dune.mkv")

        def read_then_cancel(path, **_kw):
            tracker.cancel()
            return _media_info("AV1")

        self._check(tracker, item, read_then_cancel)

        assert list(tracker.item_queue) == []
        assert tracker.requirements == {}

    def test_a_job_cancelled_while_an_unmatched_file_is_queued_keeps_it_out(self):
        tracker = JobTracker("j1", queued_items(), _config(), MagicMock())
        (item,) = queued_items("/m/news.mkv")

        class CancelAfterTheGuard(threading.Event):
            """The guard's last look finds the job running; the cancel lands before the append."""

            def is_set(self) -> bool:
                seen = super().is_set()
                if not seen and not tracker.cancelled:
                    tracker.cancel()
                return seen

        tracker.done_event = CancelAfterTheGuard()
        with patch(MEDIAINFO) as mediainfo:
            mediainfo.parse.return_value = _media_info("HEVC")
            JobDispatcher(named_pool("quadro", "cpu"))._queue_for_generation(tracker, item, item.canonical_path)

        assert list(tracker.item_queue) == []


class TestPreviewsJob:
    """A previews job end to end: the dispatch loop, its checking threads and its workers."""

    @staticmethod
    def _run(pool: WorkerPool, paths: list[str], *, rule_on: bool, labelled: set[str], check=None, run=None):
        """Run ``paths`` as a previews job; MediaInfo reads ``labelled`` as AV1 and the rest as HEVC.

        Args:
            check: Called with each file's path and the dispatcher as its check starts.
            run: Called with each file's path and GPU device as a worker runs it.

        Returns:
            The tracker, and each run as ``(path, gpu_device_path)``.
        """
        runs: list[tuple[str, str | None]] = []
        lock = threading.Lock()
        dispatcher = JobDispatcher(pool)

        def pcp(**kwargs):
            path = kwargs["canonical_path"]
            if kwargs.get("check_only"):
                if check is not None:
                    check(path, dispatcher)
                return MultiServerResult(canonical_path=path, status=MultiServerStatus.NEEDS_GENERATION)
            with lock:
                runs.append((path, kwargs["gpu_device_path"]))
            if run is not None:
                run(path, kwargs["gpu_device_path"])
            return MagicMock(status=MultiServerStatus.PUBLISHED, publishers=[], message="", slow_path_interval=None)

        try:
            with (
                patch(PROCESS, side_effect=pcp),
                patch(MEDIAINFO) as mediainfo,
                patch("media_preview_generator.processing.generator._notify_file_result"),
                patch("media_preview_generator.jobs.worker._notify_file_result"),
                patch("media_preview_generator.web.jobs.get_job_manager"),
            ):
                mediainfo.parse.side_effect = lambda path, **_kw: _media_info("AV1" if path in labelled else "HEVC")
                tracker = dispatcher.submit_items("j1", queued_items(*paths), _config(rule_on=rule_on), MagicMock())
                assert tracker.wait(timeout=15)
        finally:
            dispatcher.shutdown()
        return tracker, runs

    @pytest.mark.parametrize("rule_on", [True, False], ids=["on", "off"])
    def test_while_the_gpu_is_busy_the_cpu_takes_the_unlabelled_file_and_not_the_labelled_one_only_when_on(
        self, rule_on
    ):
        gpu_busy, cpu_ran = threading.Event(), threading.Event()

        def check(path, dispatcher):
            # dune.mkv is queued alone, so the free Quadro takes it; then arrival.mkv, then news.mkv.
            if path == "/m/dune.mkv":
                return
            assert gpu_busy.wait(timeout=10)
            if path == "/m/news.mkv":
                tracker = dispatcher._trackers["j1"]
                deadline = time.monotonic() + 10
                while not ("/m/arrival.mkv" in tracker.requirements or cpu_ran.is_set()):
                    assert time.monotonic() < deadline, "arrival.mkv was never queued"
                    time.sleep(0.01)

        def run(path, device):
            if path == "/m/dune.mkv":
                gpu_busy.set()
                assert cpu_ran.wait(timeout=10), "the CPU worker never ran a file"  # the Quadro stays busy till then
            elif device is None:
                cpu_ran.set()

        tracker, runs = self._run(
            named_pool("quadro", "cpu"),
            ["/m/dune.mkv", "/m/arrival.mkv", "/m/news.mkv"],
            rule_on=rule_on,
            labelled={"/m/dune.mkv", "/m/arrival.mkv"},
            check=check,
            run=run,
        )

        devices = dict(runs)
        assert len(runs) == 3
        if rule_on:
            assert devices == {"/m/dune.mkv": QUADRO, "/m/arrival.mkv": QUADRO, "/m/news.mkv": None}
        else:
            assert devices["/m/dune.mkv"] == QUADRO
            assert devices["/m/arrival.mkv"] is None  # the free CPU took the labelled file, as before
        assert (tracker.successful, tracker.failed) == (3, 0)
        assert tracker.requirements == {}  # forgotten once each file finished

    def test_labelled_files_left_when_the_last_gpu_worker_goes_run_on_the_cpu(self):
        pool = named_pool("quadro", "cpu")
        gpu_busy, news_ran = threading.Event(), threading.Event()
        dispatchers: list[JobDispatcher] = []
        ran_on_the_cpu: list[str] = []
        ran_while_the_gpu_stayed: list[str] = []

        def check(path, dispatcher):
            dispatchers.append(dispatcher)
            if path != "/m/dune.mkv":  # dune.mkv is queued alone, so the free Quadro takes it
                assert gpu_busy.wait(timeout=10)

        def run(path, device):
            if device is None:
                ran_on_the_cpu.append(path)
                news_ran.set()
                return
            gpu_busy.set()
            assert news_ran.wait(timeout=10)
            deadline = time.monotonic() + 10
            while "/m/arrival.mkv" not in dispatchers[0]._trackers["j1"].requirements:
                assert time.monotonic() < deadline, "arrival.mkv was never queued"
                time.sleep(0.01)
            ran_while_the_gpu_stayed.extend(ran_on_the_cpu)
            pool.workers[0]._pending_removal = True  # removed from Settings while arrival.mkv waits for it

        tracker, runs = self._run(
            pool,
            ["/m/dune.mkv", "/m/arrival.mkv", "/m/news.mkv"],
            rule_on=True,
            labelled={"/m/dune.mkv", "/m/arrival.mkv"},
            check=check,
            run=run,
        )

        assert ran_while_the_gpu_stayed == ["/m/news.mkv"]
        assert dict(runs) == {"/m/dune.mkv": QUADRO, "/m/arrival.mkv": None, "/m/news.mkv": None}
        assert (tracker.successful, tracker.failed) == (3, 0)
        assert tracker.requirements == {}

    def test_a_labelled_file_the_gpu_cant_decode_reruns_on_its_cpu_rather_than_waiting(self):
        def run(path, device):
            if device == QUADRO:
                raise CodecNotSupportedError(f"GPU processing failed for {path} (exit code 1)")

        tracker, runs = self._run(
            named_pool("quadro", "cpu"), ["/m/dune.mkv"], rule_on=True, labelled={"/m/dune.mkv"}, run=run
        )

        assert runs == [("/m/dune.mkv", QUADRO), ("/m/dune.mkv", None)]
        assert (tracker.successful, tracker.failed, tracker.cpu_fallback_files) == (1, 0, 1)
        assert tracker.requirements == {}


class TestClaimCost:
    def test_thousands_of_waiting_labelled_files_cost_one_gpu_check_per_pass(self):
        pool = named_pool("quadro", "cpu")
        pool.workers[0].is_busy = True
        dispatcher = JobDispatcher(pool)
        waiting = [f"/m/av1{n}.mkv" for n in range(2000)]
        tracker = _job(*waiting, "/m/news.mkv", labelled=tuple(waiting))
        assert len(waiting) > EXCLUDED_SCAN_LIMIT  # the unlabelled file sits past the usual scan

        with (
            patch.object(pool, "runs_kind_on_other_gpu", wraps=pool.runs_kind_on_other_gpu) as check,
            patch("media_preview_generator.jobs.dispatcher._nodes_off", wraps=_nodes_off) as nodes_off,
        ):
            worker, item = dispatcher._claim_worker(tracker, [])

        assert (worker, item.canonical_path) == (pool.workers[1], "/m/news.mkv")
        assert check.call_args_list == [call("previews", frozenset(), (), ())]
        assert nodes_off.call_count == 0  # the 2,000 waiting files are swept past in one go
        assert len(tracker.item_queue) == 2000

    def test_a_job_whose_labelled_files_finished_takes_the_fast_path_again(self):
        pool = named_pool("quadro", "cpu")
        dispatcher = JobDispatcher(pool)
        tracker = _job("/m/news.mkv", labelled=("/m/dune.mkv",))
        with dispatcher._trackers_lock:
            _forget_file_limits(tracker, "/m/dune.mkv")

        with patch.object(dispatcher, "_first_free_file") as sweep:
            worker, item = dispatcher._claim_worker(tracker, [])

        sweep.assert_not_called()
        assert (worker, item.canonical_path) == (pool.workers[0], "/m/news.mkv")


class TestRules:
    """Adding a rule takes one function and its entry in ``routing.RULES``."""

    @staticmethod
    def _vc1_rule(reason=None) -> Rule:
        def vc1_reason(media_info) -> str | None:
            tracks = getattr(media_info, "video_tracks", None) or []
            return "VC-1" if tracks and tracks[0].codec_id == "WVC1" else None

        return Rule(
            id="vc1",
            title="VC-1 files on GPUs",
            description="Labels VC-1 files as needing a GPU.",
            strength=NEEDS,
            default=False,
            match=reason or vc1_reason,
        )

    def test_a_new_rule_needs_only_its_function_and_its_entry(self, monkeypatch):
        monkeypatch.setattr(routing, "RULES", (AV1_RULE, self._vc1_rule()))
        config = _config(rule_on=False)
        config.routing_rules = {"vc1": True}
        tracker = JobTracker("j1", queued_items(), config, MagicMock())
        (item,) = queued_items("/m/Film (2020).mkv")
        pool = named_pool("quadro", "cpu")
        quadro = pool.workers[0]
        quadro.is_busy = True
        dispatcher = JobDispatcher(pool)
        result = MultiServerResult(canonical_path=item.canonical_path, status=MultiServerStatus.NEEDS_GENERATION)

        with patch(PROCESS, return_value=result), patch(MEDIAINFO) as mediainfo:
            mediainfo.parse.return_value = MagicMock(video_tracks=[MagicMock(format="VC-1", codec_id="WVC1")])
            dispatcher._run_check(tracker, item)

        assert tracker.requirements == {item.canonical_path: _needs_gpu("VC-1")}
        assert dispatcher._claim_worker(tracker, []) is None  # the busy Quadro is waited for, not the free CPU
        quadro.is_busy = False
        assert dispatcher._claim_worker(tracker, []) == (quadro, item)

    def test_each_rule_that_gives_a_reason_adds_it(self, monkeypatch):
        monkeypatch.setattr(routing, "RULES", (AV1_RULE, self._vc1_rule(lambda media_info: "VC-1")))
        config = _config()
        config.routing_rules = {"av1": True, "vc1": True}

        with patch(MEDIAINFO) as mediainfo:
            mediainfo.parse.return_value = _media_info("AV1")
            assert file_requirement("/m/Film (2020).mkv", config) == _needs_gpu("AV1, VC-1")

    def test_a_rule_starts_on_its_default_and_only_a_saved_true_switches_one_on(self, monkeypatch):
        on_by_default = Rule(**{**self._vc1_rule().__dict__, "id": "dv", "default": True})
        monkeypatch.setattr(routing, "RULES", (AV1_RULE, self._vc1_rule(), on_by_default))

        assert routing.rule_states(None) == {"av1": False, "vc1": False, "dv": True}
        assert routing.rule_states({"av1": True, "vc1": "true", "dv": False, "gone": True}) == {
            "av1": True,
            "vc1": False,
            "dv": False,
        }

    def test_a_prefers_rule_and_a_needs_rule_matching_together_need_a_gpu(self, monkeypatch):
        prefers = Rule(**{**self._vc1_rule(lambda media_info: "VC-1").__dict__, "strength": PREFERS})
        monkeypatch.setattr(routing, "RULES", (AV1_RULE, prefers))
        config = _config()
        config.routing_rules = {"av1": True, "vc1": True}

        with patch(MEDIAINFO) as mediainfo:
            mediainfo.parse.return_value = _media_info("AV1")
            assert file_requirement("/m/Film (2020).mkv", config) == _needs_gpu("AV1, VC-1")
            mediainfo.parse.return_value = _media_info("HEVC")
            assert file_requirement("/m/Film (2020).mkv", config) == _prefers_gpu("VC-1")

    def test_the_file_is_read_with_the_configured_ffmpegs_ffprobe_to_hand(self, monkeypatch):
        monkeypatch.setattr(routing, "RULES", (AV1_RULE,))
        read = MagicMock(return_value=_media_info("AV1"))
        monkeypatch.setattr(routing, "read_media_info", read)
        config = _config()

        file_requirement("/m/Film (2020).mkv", config)

        read.assert_called_once_with("/m/Film (2020).mkv", ffmpeg_path=config.ffmpeg_path, parse_speed=0)

    def test_a_rule_whose_switch_is_off_isnt_asked_and_nothing_is_read(self, monkeypatch):
        asked: list[str] = []
        monkeypatch.setattr(routing, "RULES", (self._vc1_rule(lambda media_info: asked.append(media_info) or "VC-1"),))

        with patch(MEDIAINFO) as mediainfo:
            assert file_requirement("/m/Film (2020).mkv", _config()) is None  # only av1 is on, and it isn't listed

        assert asked == []
        mediainfo.parse.assert_not_called()

    def test_a_rule_that_raises_is_skipped_and_the_file_is_still_queued(self, monkeypatch):
        def broken(media_info) -> str | None:
            raise ValueError("a bug in a rule")

        monkeypatch.setattr(routing, "RULES", (self._vc1_rule(broken), AV1_RULE))
        config = _config()
        config.routing_rules = {"av1": True, "vc1": True}
        tracker = JobTracker("j1", queued_items(), config, MagicMock())
        (item,) = queued_items("/m/Film (2020).mkv")
        result = MultiServerResult(canonical_path=item.canonical_path, status=MultiServerStatus.NEEDS_GENERATION)

        with patch(PROCESS, return_value=result), patch(MEDIAINFO) as mediainfo:
            mediainfo.parse.return_value = _media_info("AV1")
            JobDispatcher(named_pool("quadro", "cpu"))._run_check(tracker, item)

        assert list(tracker.item_queue) == [item]
        assert tracker.requirements == {item.canonical_path: _needs_gpu("AV1")}  # the rule after it still answered


class TestQueueing:
    """A checking thread queues a file together with its requirement, under the locks the dispatch loop takes it under."""

    def test_a_file_never_reaches_the_queue_without_its_requirement(self):
        dispatcher = JobDispatcher(named_pool("quadro", "cpu"))
        tracker = JobTracker("j1", queued_items(), _config(), MagicMock())
        seen: list[tuple[bool, bool]] = []

        class Recording(deque):
            def append(self, item):
                seen.append((item.canonical_path in tracker.requirements, dispatcher._trackers_lock._is_owned()))
                super().append(item)

        tracker.item_queue = Recording()
        formats = {"/m/dune.mkv": "AV1", "/m/news.mkv": "HEVC"}

        with patch(MEDIAINFO) as mediainfo:
            mediainfo.parse.side_effect = lambda path, **_kw: _media_info(formats[path])
            for item in queued_items("/m/dune.mkv", "/m/news.mkv"):
                dispatcher._queue_for_generation(tracker, item, item.canonical_path)

        assert seen == [(True, True), (False, False)]  # an unlabelled file is appended without the lock, as before

    def test_a_cancel_while_the_file_waits_for_a_dispatch_pass_keeps_it_out(self):
        dispatcher = JobDispatcher(named_pool("quadro", "cpu"))
        checked = threading.Event()

        def cancel_check() -> bool:
            checked.set()
            return False

        tracker = JobTracker("j1", queued_items(), _config(), MagicMock(), callbacks={"cancel_check": cancel_check})
        (item,) = queued_items("/m/dune.mkv")

        with patch(MEDIAINFO) as mediainfo:
            mediainfo.parse.return_value = _media_info("AV1")
            with dispatcher._trackers_lock:  # a dispatch pass holds it
                thread = threading.Thread(
                    target=dispatcher._queue_for_generation, args=(tracker, item, item.canonical_path), daemon=True
                )
                thread.start()
                assert checked.wait(timeout=5)  # past the cancel check, now waiting for the lock
                time.sleep(0.1)
                tracker.cancel()
            thread.join(timeout=5)

        assert not thread.is_alive()
        assert list(tracker.item_queue) == []
        assert tracker.requirements == {}


class TestSiblingMount:
    def test_a_file_found_on_a_sibling_mount_drops_its_requirement_when_it_finishes(self):
        dispatcher = JobDispatcher(named_pool("quadro", "cpu"))

        def pcp(**kwargs):
            if kwargs.get("check_only"):
                return MultiServerResult(
                    canonical_path=kwargs["canonical_path"], status=MultiServerStatus.NEEDS_GENERATION
                )
            # FFmpeg's progress names the file where it found it, as ffmpeg_runner reports it.
            kwargs["progress_callback"](50.0, 1.0, 2.0, "1.0x", media_file="/disk/Film (2020).mkv")
            return MagicMock(status=MultiServerStatus.PUBLISHED, publishers=[], message="", slow_path_interval=None)

        try:
            with (
                patch(PROCESS, side_effect=pcp),
                patch(MEDIAINFO) as mediainfo,
                patch("media_preview_generator.processing.generator._notify_file_result"),
                patch("media_preview_generator.jobs.worker._notify_file_result"),
                patch("media_preview_generator.web.jobs.get_job_manager"),
            ):
                mediainfo.parse.return_value = _media_info("AV1")
                tracker = dispatcher.submit_items("j1", queued_items("/disk3/Film (2020).mkv"), _config(), MagicMock())
                assert tracker.wait(timeout=15)
        finally:
            dispatcher.shutdown()

        assert (tracker.successful, tracker.failed) == (1, 0)
        assert tracker.requirements == {}


class TestNodeLimits:
    """One file's node limits (a node that can't see it, or dropped it) don't hide a job's unlabelled files from a free CPU."""

    def test_a_free_cpu_still_reaches_an_unlabelled_file_behind_many_files_that_need_a_gpu(self):
        pool = named_pool("quadro", "cpu")
        pool.workers[0].is_busy = True
        waiting = [f"/m/av1{n}.mkv" for n in range(EXCLUDED_SCAN_LIMIT + 36)]
        tracker = _job(*waiting, "/m/news.mkv", labelled=tuple(waiting))
        tracker.excluded_nodes["/m/elsewhere.mkv"] = {"n1": "NAS"}  # another file's, long finished

        worker, item = JobDispatcher(pool)._claim_worker(tracker, [])

        assert (worker, item.canonical_path) == (pool.workers[1], "/m/news.mkv")

    def test_thousands_of_waiting_files_cost_one_gpu_check_per_pass(self):
        pool = named_pool("quadro", "cpu")
        pool.workers[0].is_busy = True
        dispatcher = JobDispatcher(pool)
        waiting = [f"/m/av1{n}.mkv" for n in range(2000)]
        tracker = _job(*waiting, "/m/hidden.mkv", "/m/news.mkv", labelled=tuple(waiting))
        tracker.excluded_nodes["/m/hidden.mkv"] = {"n1": "NAS"}  # queued, and the node can't see it

        with (
            patch.object(pool, "runs_kind_on_other_gpu", wraps=pool.runs_kind_on_other_gpu) as check,
            patch("media_preview_generator.jobs.dispatcher._nodes_off", wraps=_nodes_off) as nodes_off,
        ):
            worker, item = dispatcher._claim_worker(tracker, [])

        assert (worker, item.canonical_path) == (pool.workers[1], "/m/hidden.mkv")  # this app's CPU can see it
        assert check.call_args_list == [call("previews", frozenset(), (), ())]
        assert nodes_off.call_count == 0  # the 2,000 waiting files are swept past in one go

    def test_with_no_free_worker_a_file_no_worker_can_see_still_fails(self):
        pool = WorkerPool(cpu_workers=0, gpu_workers=0, selected_gpus=[])
        nas = Worker(0, "CPU", node_id="n1", node_name="NAS")
        nas.display_name = "Worker 1"
        nas.is_busy = True
        pool.workers.append(nas)
        tracker = _job("/m/hidden.mkv", "/m/dune.mkv", labelled=("/m/dune.mkv",))
        tracker.excluded_nodes["/m/hidden.mkv"] = {"n1": "NAS"}
        stranded: list = []

        assert JobDispatcher(pool)._claim_worker(tracker, stranded) is None

        assert [(job, item.canonical_path) for job, item, _why in stranded] == [(tracker, "/m/hidden.mkv")]


class TestWhyItWaits:
    """The reason a file waits for a GPU is in the job log and on the job card."""

    @staticmethod
    def _started_job(dispatcher: JobDispatcher) -> JobTracker:
        tracker = _job("/m/dune.mkv", "/m/news.mkv", "/m/arrival.mkv", "/m/mad-max.mkv")
        tracker.requirements.update(
            {
                "/m/dune.mkv": _needs_gpu("AV1"),
                "/m/arrival.mkv": _needs_gpu("VC-1"),
                "/m/mad-max.mkv": _needs_gpu("AV1"),
            }
        )
        tracker.total_items = 10
        tracker.work_started = tracker.generation_started = True
        dispatcher._trackers["j1"] = tracker
        return tracker

    def test_the_job_card_counts_the_files_waiting_for_a_gpu_and_says_why(self):
        pool = named_pool("quadro", "cpu")
        pool.workers[0].is_busy = True
        dispatcher = JobDispatcher(pool)
        tracker = self._started_job(dispatcher)

        dispatcher._emit_progress_updates()

        assert tracker.progress_message(3) == "3 files waiting for a GPU (AV1, VC-1) · 3/10 completed"

    def test_a_job_whose_first_file_waits_for_a_gpu_says_so_not_checking(self):
        pool = named_pool("quadro", "cpu")
        pool.workers[0].is_busy = True
        dispatcher = JobDispatcher(pool)
        tracker = self._started_job(dispatcher)
        tracker.generation_started = False

        assert tracker.progress_message(0) == "Checking existing previews… 0/10"
        dispatcher._emit_progress_updates()

        assert tracker.progress_message(0) == "3 files waiting for a GPU (AV1, VC-1) · 0/10 completed"

    def test_the_job_card_says_nothing_of_it_once_no_gpu_worker_runs_previews(self):
        pool = named_pool("quadro", "cpu")
        pool.workers[0]._pending_removal = True
        dispatcher = JobDispatcher(pool)
        tracker = self._started_job(dispatcher)

        dispatcher._emit_progress_updates()

        assert tracker.progress_message(3) == "3/10 completed"

    def test_the_job_log_says_why_a_file_waits_for_a_gpu(self):
        lines: list[str] = []
        sink = logger.add(lambda message: lines.append(message.record["message"]), level="INFO")
        tracker = JobTracker("j1", queued_items(), _config(), MagicMock())
        (item,) = queued_items("/m/Film (2020).mkv")
        try:
            TestCheck._check(tracker, item, lambda path, **_kw: _media_info("AV1"))
        finally:
            logger.remove(sink)

        assert "Film (2020).mkv is AV1, so it waits for a GPU worker." in lines


class TestRoutingLog:
    """Where each labelled file went, in its job's log; and the worker card's reason."""

    @staticmethod
    def _assign(pool: WorkerPool) -> tuple[JobDispatcher, list[tuple[str, str]]]:
        dispatcher = JobDispatcher(pool)
        dispatcher._trackers["j1"] = _job("/m/dune.mkv", labelled=("/m/dune.mkv",))
        with job_log() as lines, patch.object(Worker, "_process_item"):  # the worker takes the file, does nothing
            dispatcher._assign_tasks()
        return dispatcher, lines

    def test_a_gpu_worker_that_takes_a_labelled_file_is_logged_at_debug(self):
        _dispatcher, lines = self._assign(named_pool("quadro", "cpu"))

        assert ("DEBUG", "dune.mkv goes to Worker 1, as its routing rule asks (AV1)") in lines

    def test_with_no_gpu_worker_a_needed_file_goes_to_the_cpu_with_a_warning(self):
        _dispatcher, lines = self._assign(named_pool("cpu"))

        assert (
            "WARNING",
            "dune.mkv needs a GPU (AV1), but no GPU worker can take it, so Worker 1 does. It will be slow, and its "
            "thumbnails may come out wrong.",
        ) in lines

    def test_a_preferred_file_a_cpu_takes_is_logged_at_info(self):
        pool = named_pool("quadro", "cpu")
        pool.workers[0].is_busy = True
        dispatcher = JobDispatcher(pool)
        tracker = _job("/m/dune.mkv")
        tracker.requirements["/m/dune.mkv"] = _prefers_gpu("HDR")
        dispatcher._trackers["j1"] = tracker

        with job_log() as lines, patch.object(Worker, "_process_item"):
            dispatcher._assign_tasks()

        assert ("INFO", "dune.mkv prefers a GPU (HDR), but none was free, so Worker 2 takes it.") in lines

    @pytest.mark.parametrize(
        ("paths", "said"),
        [
            (("/m/dune.mkv",), "1 file is waiting for a GPU worker (AV1)"),
            (("/m/dune.mkv", "/m/arrival.mkv"), "2 files are waiting for a GPU worker (AV1)"),
        ],
    )
    def test_the_wait_is_logged_once_when_files_start_waiting(self, paths, said):
        pool = named_pool("quadro", "cpu")
        pool.workers[0].is_busy = True
        dispatcher = JobDispatcher(pool)
        tracker = _job(*paths, labelled=paths)
        tracker.work_started = tracker.generation_started = True
        dispatcher._trackers["j1"] = tracker
        with job_log() as lines:
            dispatcher._emit_progress_updates()
            tracker.node_wait_checked_at = 0.0
            dispatcher._emit_progress_updates()  # still waiting: nothing new to say

        assert [line for _level, line in lines if "waiting for a GPU worker" in line] == [said]


class TestPrefers:
    """A file a ``PREFERS`` rule matched waits for a GPU only while the free workers have other files to take."""

    @staticmethod
    def _tracker(job_id: str, *paths: str, prefers=(), needs=(), priority: int = 2) -> JobTracker:
        tracker = JobTracker(job_id, queued_items(), _config(), MagicMock(), priority=priority)
        tracker.item_queue.extend(queued_items(*paths))
        tracker.requirements.update({path: _prefers_gpu("HDR") for path in prefers})
        tracker.requirements.update({path: _needs_gpu("AV1") for path in needs})
        tracker.needed.update({path: tracker.requirements[path] for path in needs})
        return tracker

    @staticmethod
    def _assign(pool: WorkerPool, *trackers: JobTracker) -> dict[str, str]:
        """Run one dispatch pass; return each claimed worker's display name -> its file."""
        dispatcher = JobDispatcher(pool)
        for tracker in trackers:
            dispatcher._trackers[tracker.job_id] = tracker
        with patch.object(Worker, "_process_item"):
            dispatcher._assign_tasks()
        return {w.display_name: w.current_task for w in pool.workers if w.current_task}

    @staticmethod
    def _busy_gpu_pool() -> WorkerPool:
        pool = named_pool("quadro", "cpu")
        pool.workers[0].is_busy = True
        return pool

    def test_the_free_gpu_takes_a_preferred_file(self):
        assigned = self._assign(named_pool("quadro", "cpu"), self._tracker("j1", "/m/hdr.mkv", prefers=("/m/hdr.mkv",)))

        assert assigned["Worker 1"] == "/m/hdr.mkv"

    def test_while_the_gpu_is_busy_the_cpu_takes_a_later_file_of_the_job(self):
        tracker = self._tracker("j1", "/m/hdr.mkv", "/m/news.mkv", prefers=("/m/hdr.mkv",))

        assert self._assign(self._busy_gpu_pool(), tracker) == {"Worker 2": "/m/news.mkv"}
        assert [i.canonical_path for i in tracker.item_queue] == ["/m/hdr.mkv"]

    @pytest.mark.parametrize("strength", ["needs", "prefers"])
    def test_a_plain_file_takes_the_free_cpu_leaving_the_free_gpu_to_a_routed_file(self, strength):
        routed = {strength: ("/m/av1.mkv",)}
        tracker = self._tracker("j1", "/m/news.mkv", "/m/av1.mkv", **routed)

        assert self._assign(named_pool("quadro", "cpu"), tracker) == {
            "Worker 1": "/m/av1.mkv",
            "Worker 2": "/m/news.mkv",
        }

    def test_without_routed_files_a_plain_file_takes_the_free_gpu_first(self):
        tracker = self._tracker("j1", "/m/news.mkv")

        assert self._assign(named_pool("quadro", "cpu"), tracker) == {"Worker 1": "/m/news.mkv"}

    def test_a_plain_file_takes_the_gpu_when_no_cpu_is_free(self):
        pool = named_pool("quadro", "cpu")
        pool.workers[1].is_busy = True
        tracker = self._tracker("j1", "/m/news.mkv", "/m/av1.mkv", needs=("/m/av1.mkv",))

        assert self._assign(pool, tracker) == {"Worker 1": "/m/news.mkv"}

    def test_a_cpu_with_nothing_else_to_do_takes_the_preferred_file(self):
        tracker = self._tracker("j1", "/m/hdr.mkv", "/m/hdr2.mkv", prefers=("/m/hdr.mkv", "/m/hdr2.mkv"))

        assert self._assign(self._busy_gpu_pool(), tracker) == {"Worker 2": "/m/hdr.mkv"}

    def test_a_cpu_takes_another_jobs_file_before_a_preferred_one(self):
        first = self._tracker("j1", "/m/hdr.mkv", prefers=("/m/hdr.mkv",), priority=1)
        second = self._tracker("j2", "/m/news.mkv", priority=3)

        assert self._assign(self._busy_gpu_pool(), first, second) == {"Worker 2": "/m/news.mkv"}

    def test_a_cpu_with_nothing_else_to_do_still_leaves_a_needed_file_for_the_gpu(self):
        tracker = self._tracker("j1", "/m/av1.mkv", "/m/hdr.mkv", needs=("/m/av1.mkv",), prefers=("/m/hdr.mkv",))

        assert self._assign(self._busy_gpu_pool(), tracker) == {"Worker 2": "/m/hdr.mkv"}
        assert [i.canonical_path for i in tracker.item_queue] == ["/m/av1.mkv"]

    def test_only_needed_files_left_keep_the_cpu_idle(self):
        tracker = self._tracker("j1", "/m/av1.mkv", needs=("/m/av1.mkv",))

        assert self._assign(self._busy_gpu_pool(), tracker) == {}

    def test_the_idle_pass_remembers_that_every_queued_file_still_waits(self, monkeypatch):
        monkeypatch.setattr(dispatcher_module, "GPU_WAIT_RECHECK_S", 3600)
        pool = self._busy_gpu_pool()
        tracker = self._tracker(
            "j1", *(f"/m/av1-{n}.mkv" for n in range(50)), needs=tuple(f"/m/av1-{n}.mkv" for n in range(50))
        )
        tracker.requirements["/m/hdr-running.mkv"] = _prefers_gpu("HDR")  # a preferred file a worker runs
        dispatcher = JobDispatcher(pool)

        with patch.object(dispatcher, "_first_free_file", wraps=dispatcher._first_free_file) as sweep:
            for _ in range(5):
                assert dispatcher._claim_worker(tracker, [], idle=True) is None

        assert sweep.call_count == 1

    def test_an_idle_cpu_takes_a_preferred_file_some_node_cant_see(self):
        tracker = self._tracker("j1", "/m/hdr.mkv", prefers=("/m/hdr.mkv",))
        tracker.excluded_nodes["/m/hdr.mkv"] = {"nas": "NAS"}

        assert self._assign(self._busy_gpu_pool(), tracker) == {"Worker 2": "/m/hdr.mkv"}

    def test_a_preferred_file_one_gpu_refused_still_waits_for_the_other_gpu(self):
        pool = named_pool("quadro", "intel", "cpu")
        pool.workers[1].is_busy = True
        tracker = self._tracker("j1", "/m/hdr.mkv", prefers=("/m/hdr.mkv",))
        quadro = f"gpu:{QUADRO}"
        tracker.gpus_refused["/m/hdr.mkv"] = {quadro: "Quadro M1200"}
        tracker.refused_keys["/m/hdr.mkv"] = frozenset({quadro})
        pool.workers[0].is_busy = True  # the Quadro is busy too, but it refused the file anyway

        assert self._assign(pool, tracker) == {}  # the CPU waits: Intel can still take it

    def test_a_finished_file_drops_its_needed_entry_too(self):
        tracker = self._tracker("j1", "/m/av1.mkv", needs=("/m/av1.mkv",))

        _forget_file_limits(tracker, "/m/av1.mkv")

        assert (tracker.requirements, tracker.needed) == ({}, {})


class TestOnlyMixedPoolsAreChecked:
    """The check reads a file for the rules only when the pool has GPU and CPU workers for previews."""

    @pytest.mark.parametrize(
        ("workers", "previews_on_gpu", "checked"),
        [
            (("quadro", "cpu"), True, True),
            (("quadro", "intel"), True, False),
            (("cpu",), True, False),
            (("quadro", "cpu"), False, False),  # the GPU group runs only Intro & Credits
        ],
        ids=["gpu-and-cpu", "gpus-only", "cpu-only", "gpu-not-for-previews"],
    )
    def test_the_check_reads_the_file_only_when_a_rule_could_change_its_worker(self, workers, previews_on_gpu, checked):
        pool = named_pool(*workers)
        if not previews_on_gpu:
            pool.workers[0].allowed_job_types = frozenset({"intro_credits"})
        tracker = JobTracker("j1", queued_items(), _config(), MagicMock())
        (item,) = queued_items("/m/Film (2020).mkv")
        result = MultiServerResult(canonical_path=item.canonical_path, status=MultiServerStatus.NEEDS_GENERATION)

        with patch(PROCESS, return_value=result), patch(MEDIAINFO) as mediainfo:
            mediainfo.parse.return_value = _media_info("AV1")
            JobDispatcher(pool)._run_check(tracker, item)

        assert list(tracker.item_queue) == [item]
        assert tracker.requirements == ({item.canonical_path: _needs_gpu("AV1")} if checked else {})
        assert tracker.needed == tracker.requirements
        assert mediainfo.parse.called is checked
