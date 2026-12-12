"""``read_limits``: at most N files under a folder are processed at once, wherever their workers run.

The dispatcher counts the files its workers (this app's and nodes') are busy with by their app-side path and hands a
free worker a later file while a folder is full. Nothing is dropped: a held file stays queued and goes once a slot
frees, which happens when the file's run ends however it ended.
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.config import read_limits
from media_preview_generator.config.read_limits import (
    ReadLimit,
    current_read_limits,
    full_folders,
    is_held,
    parse_read_limits,
    validate_read_limits,
)
from media_preview_generator.job_kinds import ItemOutcome, KindHandlers
from media_preview_generator.jobs.dispatcher import EXCLUDED_SCAN_LIMIT, JobDispatcher, JobTracker
from media_preview_generator.jobs.routing import Requirement
from tests.test_dispatcher_node_requeue import KEYS, _items, _pool

# The read_limits setting as the dispatcher reads it (``current_read_limits``), per test.
SETTING: dict[str, tuple[ReadLimit, ...]] = {"limits": ()}
DISPATCHER = "media_preview_generator.jobs.dispatcher"
SETTINGS_MANAGER = "media_preview_generator.web.settings_manager.get_settings_manager"


@pytest.fixture(autouse=True)
def _read_limits_setting():
    SETTING["limits"] = ()
    with patch(f"{DISPATCHER}.current_read_limits", lambda: SETTING["limits"]):
        yield


@pytest.fixture
def warnings():
    from loguru import logger

    seen: list[str] = []
    handler = logger.add(lambda m: seen.append(m.record["message"]), level="WARNING")
    yield seen
    logger.remove(handler)


def _config(limits: list[ReadLimit] | None = None) -> MagicMock:
    """A job config; ``limits`` also become the read_limits setting."""
    c = MagicMock()
    c.cpu_threads = 1
    c.gpu_threads = 0
    c.scan_workers = 2
    c.regenerate_thumbnails = False
    c.server_id_filter = None
    SETTING["limits"] = tuple(limits or ())
    return c


def _tracker(*paths: str, limits: list[ReadLimit] | None = None) -> JobTracker:
    tracker = JobTracker(job_id="j", items=[], config=_config(limits), registry=MagicMock())
    tracker.item_queue.extend(_items(*paths))
    return tracker


def _dispatcher(pool) -> JobDispatcher:
    """A dispatcher whose last assign pass read ``SETTING`` (``JobDispatcher._read_limits``)."""
    dispatcher = JobDispatcher(pool)
    dispatcher._read_limits = SETTING["limits"]
    return dispatcher


def _claim(dispatcher: JobDispatcher, tracker: JobTracker, frozen_jobs=(), idle=False):
    dispatcher._read_limits = SETTING["limits"]
    return dispatcher._claim_worker(tracker, [], frozen_jobs=frozen_jobs, idle=idle)


def _busy_with(worker, path: str) -> None:
    worker.is_busy = True
    worker.current_task = path


def _reading(*paths: str, job: str = "j") -> list[SimpleNamespace]:
    return [SimpleNamespace(is_busy=True, current_task=path, current_job_id=job) for path in paths]


def over_read_limit(path: str, limits, in_flight: list[str]) -> bool:
    """Whether a file at ``path`` waits, the way the dispatcher asks it: the full folders once, then the file."""
    return is_held(path, full_folders(limits, _reading(*in_flight)))


USB = [ReadLimit("/mnt/usb-share", 1)]


class TestParse:
    def test_keeps_valid_rows(self):
        raw = [{"path": "/mnt/usb-share/", "max_files": 3}, {"path": " /mnt/nas ", "max_files": " 2 "}]
        assert parse_read_limits(raw) == (ReadLimit("/mnt/usb-share", 3), ReadLimit("/mnt/nas", 2))

    @pytest.mark.parametrize(
        "bad",
        [
            {"path": "/x", "max_files": "\u00b2"},  # str.isdigit() is True, int() refuses it
            {"path": "/x", "max_files": "abc"},
            {"path": "/x", "max_files": 0},
            {"path": "/x", "max_files": -1},
            {"path": "/x", "max_files": "0"},
            {"path": "/x", "max_files": ""},
            {"path": "/x", "max_files": None},
            {"path": "/x"},
            {"path": "/x", "max_files": True},
            {"path": "/x", "max_files": 2.5},
            {"path": "relative/dir", "max_files": 1},
            {"path": "", "max_files": 1},
            {"max_files": 1},
            "not a row",
        ],
        ids=lambda bad: repr(bad),
    )
    def test_a_bad_row_is_skipped_with_a_warning_naming_it_and_the_good_row_beside_it_applies(self, bad, warnings):
        raw = [{"path": "/mnt/usb-share", "max_files": 2}, bad]

        assert parse_read_limits(raw) == (ReadLimit("/mnt/usb-share", 2),)
        assert len(warnings) == 1
        assert "row 2" in warnings[0]

    @pytest.mark.parametrize("raw", [None, []])
    def test_nothing_stored_is_no_limit(self, raw, warnings):
        assert parse_read_limits(raw) == ()
        assert warnings == []

    @pytest.mark.parametrize("raw", [{}, "x", 3])
    def test_a_value_that_isnt_a_list_is_no_limit_with_a_warning(self, raw, warnings):
        assert parse_read_limits(raw) == ()
        assert len(warnings) == 1


class TestValidateForSave:
    def test_cleans_the_rows_it_stores(self):
        posted = [{"path": " /mnt/usb-share/ ", "max_files": "3"}, {"path": "/mnt/nas", "max_files": 1}]
        assert validate_read_limits(posted) == [
            {"path": "/mnt/usb-share/", "max_files": 3},
            {"path": "/mnt/nas", "max_files": 1},
        ]

    @pytest.mark.parametrize("max_files", ["\u00b2", "abc", "0", 0, -1, "-1", "", None, True, 1.5])
    def test_refuses_a_number_of_files_that_isnt_a_whole_number_of_1_or_more(self, max_files):
        with pytest.raises(ValueError, match=r"row 2: /x: the number of files must be"):
            validate_read_limits([{"path": "/ok", "max_files": 1}, {"path": "/x", "max_files": max_files}])

    @pytest.mark.parametrize("path", ["", "relative", None, 3])
    def test_refuses_a_folder_that_isnt_absolute(self, path):
        with pytest.raises(ValueError, match="row 1: the folder must be an absolute path"):
            validate_read_limits([{"path": path, "max_files": 1}])

    @pytest.mark.parametrize("raw", [None, {}, "x"])
    def test_refuses_anything_but_a_list(self, raw):
        with pytest.raises(ValueError, match="expected a list"):
            validate_read_limits(raw)


class TestLiveSetting:
    """Every job uses the setting as it stands, read on each assign pass, not a copy taken when the job started."""

    @pytest.fixture(autouse=True)
    def _fresh(self, monkeypatch):
        monkeypatch.setattr(read_limits, "_live_setting", read_limits._LiveSetting())

    def test_reads_and_parses_the_setting_once_per_change(self):
        stored = {"read_limits": [{"path": "/mnt/usb-share/", "max_files": 2}]}
        manager = MagicMock()
        manager.get.side_effect = lambda key, default=None: stored.get(key, default)
        with (
            patch(SETTINGS_MANAGER, return_value=manager),
            patch.object(read_limits, "parse_read_limits", wraps=parse_read_limits) as parse,
        ):
            assert current_read_limits() == (ReadLimit("/mnt/usb-share", 2),)
            assert current_read_limits() == (ReadLimit("/mnt/usb-share", 2),)
            assert parse.call_count == 1
            stored["read_limits"][0]["max_files"] = 4  # changed in place: the copy kept for comparing still differs
            assert current_read_limits() == (ReadLimit("/mnt/usb-share", 4),)
            del stored["read_limits"]
            assert current_read_limits() == ()

    def test_a_bad_row_warns_once_per_change_not_on_every_pass(self, warnings):
        manager = MagicMock()
        manager.get.return_value = [{"path": "/x", "max_files": "\u00b2"}, {"path": "/y", "max_files": 1}]
        with patch(SETTINGS_MANAGER, return_value=manager):
            for _ in range(5):
                assert current_read_limits() == (ReadLimit("/y", 1),)

        assert len(warnings) == 1

    def test_an_unreadable_setting_keeps_the_last_limits_and_warns_once_until_it_reads_again(self, warnings):
        manager = MagicMock()
        manager.get.return_value = [{"path": "/mnt/usb-share", "max_files": 1}]
        broken = patch(SETTINGS_MANAGER, side_effect=OSError("gone"))
        with patch(SETTINGS_MANAGER, return_value=manager):
            current_read_limits()
        with broken:
            for _ in range(5):
                assert current_read_limits() == (ReadLimit("/mnt/usb-share", 1),)
        assert len(warnings) == 1
        with patch(SETTINGS_MANAGER, return_value=manager):
            current_read_limits()
        with broken:
            current_read_limits()
        assert len(warnings) == 2, "a read that works again rearms the warning"


class TestDispatchNeverStops:
    def test_a_bad_stored_row_leaves_dispatch_running_on_the_other_rows(self, monkeypatch, warnings):
        """A hand-edited "\u00b2" once raised out of every assign pass; now the row is skipped and files still go."""
        monkeypatch.setattr(read_limits, "_live_setting", read_limits._LiveSetting())
        manager = MagicMock()
        manager.get.return_value = [{"path": "/mnt/usb-share", "max_files": "\u00b2"}, {"path": "/a", "max_files": 1}]
        pool = _pool((None, "local"), (None, "local"))
        _busy_with(pool.workers[0], "/a/0.mkv")
        dispatcher = JobDispatcher(pool)
        tracker = _tracker("/a/1.mkv", "/mnt/usb-share/2.mkv")
        dispatcher._trackers = {"j": tracker}
        with (
            patch(f"{DISPATCHER}.current_read_limits", current_read_limits),
            patch(SETTINGS_MANAGER, return_value=manager),
            patch.object(pool.workers[1], "assign_task") as assign,
        ):
            dispatcher._assign_tasks()

        assert assign.call_args.args[0].canonical_path == "/mnt/usb-share/2.mkv"
        assert [i.canonical_path for i in tracker.item_queue] == ["/a/1.mkv"], "the valid row still holds /a"
        assert any("row 1" in w for w in warnings)


class TestMatching:
    @pytest.mark.parametrize(
        ("path", "under"),
        [
            ("/a/b/x.mkv", True),
            ("/a/b", True),
            ("/a/bc/x.mkv", False),
            ("/a/x.mkv", False),
            ("/a/b/c/d/x.mkv", True),
        ],
    )
    def test_matches_on_a_folder_boundary(self, path, under):
        assert is_held(path, ("/a/b",)) is under

    def test_a_full_folder_holds_only_its_own_files(self):
        limits = (ReadLimit("/a/b", 2),)
        assert over_read_limit("/a/b/3.mkv", limits, ["/a/b/1.mkv", "/a/b/2.mkv"])
        assert not over_read_limit("/a/b/3.mkv", limits, ["/a/b/1.mkv", "/a/bc/2.mkv"])
        assert not over_read_limit("/a/bc/3.mkv", limits, ["/a/b/1.mkv", "/a/b/2.mkv"])
        assert not over_read_limit("/a/b/3.mkv", (), ["/a/b/1.mkv", "/a/b/2.mkv"])

    @pytest.mark.parametrize("spelling", ["/a/b/", "/a//b", "/a/./b", "/a/c/../b", "//a/b"])
    def test_a_limit_spelled_differently_still_matches(self, spelling):
        (limit,) = parse_read_limits([{"path": spelling, "max_files": 1}])

        assert limit.path == "/a/b"
        assert over_read_limit("/a/b/2.mkv", (limit,), ["/a/b/1.mkv"])

    def test_a_file_spelled_differently_is_counted_and_held(self):
        limits = parse_read_limits([{"path": "/a/b", "max_files": 1}])

        assert over_read_limit("/a//b/./2.mkv", limits, ["/a/b/../b//1.mkv"])

    def test_a_folder_typed_in_nfc_matches_files_spelled_in_nfd(self):
        nfc, nfd = "/mnt/café", "/mnt/café"
        (limit,) = parse_read_limits([{"path": nfc, "max_files": 1}])

        assert over_read_limit(f"{nfd}/2.mkv", (limit,), [f"{nfd}/1.mkv"])

    def test_any_full_folder_holds_a_file_under_several(self):
        limits = (ReadLimit("/a", 5), ReadLimit("/a/b", 1))
        assert over_read_limit("/a/b/2.mkv", limits, ["/a/b/1.mkv"])
        assert not over_read_limit("/a/c/2.mkv", limits, ["/a/b/1.mkv"])

    def test_a_limit_on_the_root_covers_every_file(self):
        assert over_read_limit("/a/2.mkv", (ReadLimit("/", 1),), ["/b/1.mkv"])

    def test_idle_and_frozen_workers_dont_count(self):
        workers = [
            SimpleNamespace(is_busy=False, current_task="/a/1.mkv", current_job_id="j"),
            SimpleNamespace(is_busy=True, current_task=None, current_job_id="j"),
            *_reading("/a/2.mkv", job="paused"),
        ]
        assert full_folders((ReadLimit("/a", 1),), workers, frozenset({"paused"})) == ()
        assert full_folders((ReadLimit("/a", 1),), workers) == ("/a",)


class TestClaimWorker:
    def test_no_limit_takes_the_queue_head(self):
        pool = _pool((None, "local"), (None, "local"))
        _busy_with(pool.workers[0], "/mnt/usb-share/1.mkv")
        tracker = _tracker("/mnt/usb-share/2.mkv", "/data/3.mkv")

        worker, item = _claim(JobDispatcher(pool), tracker)

        assert worker is pool.workers[1]
        assert item.canonical_path == "/mnt/usb-share/2.mkv"

    def test_a_full_folder_hands_the_worker_a_later_file(self):
        pool = _pool((None, "local"), (None, "local"))
        _busy_with(pool.workers[0], "/mnt/usb-share/1.mkv")
        tracker = _tracker("/mnt/usb-share/2.mkv", "/data/3.mkv", limits=USB)

        worker, item = _claim(JobDispatcher(pool), tracker)

        assert worker is pool.workers[1]
        assert item.canonical_path == "/data/3.mkv"
        assert [i.canonical_path for i in tracker.item_queue] == ["/mnt/usb-share/2.mkv"]

    def test_a_file_on_a_node_counts_by_its_app_side_path(self):
        pool = _pool(("n1", "Mac"), (None, "local"))
        _busy_with(pool.workers[0], "/mnt/usb-share/1.mkv")  # the node reads it under its own mount path
        tracker = _tracker("/mnt/usb-share/2.mkv", "/data/3.mkv", limits=USB)

        worker, item = _claim(JobDispatcher(pool), tracker)

        assert (worker.node_id, item.canonical_path) == (None, "/data/3.mkv")

    @pytest.mark.parametrize("node_limits", [False, True], ids=["plain", "with node limits"])
    def test_an_eligible_file_behind_more_held_files_than_the_scan_limit_goes(self, node_limits):
        """A deep held folder at the queue's head must not hide a file elsewhere from a free worker."""
        pool = _pool((None, "local"), (None, "local"))
        _busy_with(pool.workers[0], "/mnt/usb-share/0.mkv")
        held = [f"/mnt/usb-share/{n}.mkv" for n in range(1, EXCLUDED_SCAN_LIMIT + 11)]
        tracker = _tracker(*held, "/data/after.mkv", limits=USB)
        if node_limits:
            tracker.excluded_nodes = {"/data/elsewhere.mkv": {"n9": "failed there"}}

        worker, item = _claim(JobDispatcher(pool), tracker)

        assert worker is pool.workers[1]
        assert item.canonical_path == "/data/after.mkv"
        assert [i.canonical_path for i in tracker.item_queue] == held

    @pytest.mark.parametrize("node_limits", [False, True], ids=["plain", "with node limits"])
    def test_no_queue_scan_while_no_worker_is_free(self, node_limits):
        pool = _pool((None, "local"))
        _busy_with(pool.workers[0], "/mnt/usb-share/0.mkv")
        tracker = _tracker(*[f"/mnt/usb-share/{n}.mkv" for n in range(1, EXCLUDED_SCAN_LIMIT * 3)], limits=USB)
        if node_limits:
            tracker.excluded_nodes = {"/data/elsewhere.mkv": {"n9": "failed there"}}

        with patch(f"{DISPATCHER}.is_held", wraps=is_held) as checked:
            assert _claim(JobDispatcher(pool), tracker) is None

        assert checked.call_count <= EXCLUDED_SCAN_LIMIT, "at most the usual head, never the whole queue"

    def test_an_all_held_queue_isnt_scanned_again_until_a_worker_or_the_queue_changes(self):
        """The scan past every held file reuses the GPU sweep's ``all_waiting`` skip, so a long held queue isn't walked
        on every pass."""
        pool = _pool((None, "local"), (None, "local"))
        _busy_with(pool.workers[0], "/mnt/usb-share/0.mkv")
        held = [f"/mnt/usb-share/{n}.mkv" for n in range(1, 200)]
        tracker = _tracker(*held, limits=USB)
        dispatcher = JobDispatcher(pool)

        with patch(f"{DISPATCHER}.is_held", wraps=is_held) as checked:
            assert _claim(dispatcher, tracker) is None
            assert checked.call_count == len(held)
            for _ in range(5):
                assert _claim(dispatcher, tracker) is None
            assert checked.call_count == len(held), "nothing changed, so the queue isn't walked again"

            tracker.item_queue.append(_items("/data/new.mkv")[0])
            worker, item = _claim(dispatcher, tracker)
            assert item.canonical_path == "/data/new.mkv"

            worker.is_busy = False
            pool.workers[0].is_busy = False
            pool.workers[0].current_task = None
            worker, item = _claim(dispatcher, tracker)
            assert item.canonical_path == held[0], "a freed slot lets the held files go"

    def test_a_raised_limit_or_a_pause_applies_at_once(self):
        """With no folder full any more, the claim never reaches the skip kept for an all-held queue."""
        pool = _pool((None, "local"), (None, "local"))
        _busy_with(pool.workers[0], "/mnt/usb-share/0.mkv")
        pool.workers[0].current_job_id = "job-a"
        tracker = _tracker("/mnt/usb-share/1.mkv", "/mnt/usb-share/2.mkv", limits=USB)
        dispatcher = JobDispatcher(pool)
        assert _claim(dispatcher, tracker) is None

        worker, item = _claim(dispatcher, tracker, frozen_jobs=frozenset({"job-a"}))
        assert item.canonical_path == "/mnt/usb-share/1.mkv"

        worker.is_busy = False
        assert _claim(dispatcher, tracker) is None, "job a resumed, so its file fills the folder again"
        SETTING["limits"] = (ReadLimit("/mnt/usb-share", 2),)
        worker, item = _claim(dispatcher, tracker)
        assert item.canonical_path == "/mnt/usb-share/2.mkv"

    def test_a_queue_change_that_keeps_its_length_is_seen_after_the_recheck_time(self):
        pool = _pool((None, "local"), (None, "local"))
        _busy_with(pool.workers[0], "/mnt/usb-share/0.mkv")
        tracker = _tracker("/mnt/usb-share/1.mkv", limits=USB)
        dispatcher = JobDispatcher(pool)
        assert _claim(dispatcher, tracker) is None

        tracker.item_queue.popleft()
        tracker.item_queue.append(_items("/data/new.mkv")[0])
        assert _claim(dispatcher, tracker) is None, "within the recheck time the last answer stands"
        tracker.all_waiting[False].at -= 1
        worker, item = _claim(dispatcher, tracker)

        assert item.canonical_path == "/data/new.mkv"

    def test_a_paused_jobs_file_frees_its_slot(self):
        """The limit counts files being read: a paused job's FFmpeg is stopped, so its file leaves the count."""
        pool = _pool((None, "local"), (None, "local"))
        _busy_with(pool.workers[0], "/mnt/usb-share/0.mkv")
        pool.workers[0].current_job_id = "paused-job"
        tracker = _tracker("/mnt/usb-share/1.mkv", "/data/2.mkv", limits=USB)

        worker, item = _claim(JobDispatcher(pool), tracker, frozen_jobs=frozenset({"paused-job"}))

        assert item.canonical_path == "/mnt/usb-share/1.mkv"

    def test_the_assign_pass_takes_paused_jobs_from_their_pause_check(self):
        """The frozen jobs reach the claim from the jobs' own pause checks whenever read limits are set."""
        dispatcher = JobDispatcher(_pool((None, "local"), (None, "local")))
        SETTING["limits"] = tuple(USB)
        paused = JobTracker(
            job_id="paused-job",
            items=[],
            config=_config(USB),
            registry=MagicMock(),
            callbacks={"pause_check": lambda: True},
        )
        running = JobTracker(
            job_id="running-job",
            items=[],
            config=_config(USB),
            registry=MagicMock(),
            callbacks={"pause_check": lambda: False},
        )
        dispatcher._trackers = {"paused-job": paused, "running-job": running}
        with patch.object(dispatcher, "_assign_tasks_locked") as locked:
            dispatcher._assign_tasks()

        assert locked.call_args.args[2] == frozenset({"paused-job"})

    def test_a_resumed_file_runs_on_past_the_limit_and_later_files_wait(self):
        """On resume the paused file carries on even if the folder is then over its limit; nothing else starts there
        until the count is back under it."""
        pool = _pool((None, "local"), (None, "local"), (None, "local"))
        _busy_with(pool.workers[0], "/mnt/usb-share/0.mkv")
        pool.workers[0].current_job_id = "resumed-job"
        _busy_with(pool.workers[1], "/mnt/usb-share/1.mkv")
        pool.workers[1].current_job_id = "other-job"
        tracker = _tracker("/mnt/usb-share/2.mkv", limits=USB)

        assert _claim(JobDispatcher(pool), tracker) is None
        assert pool.workers[0].is_busy and pool.workers[1].is_busy, "neither running file is stopped"

    def test_the_assign_pass_reads_the_current_setting(self):
        dispatcher = JobDispatcher(_pool((None, "local"), (None, "local")))
        SETTING["limits"] = tuple(USB)
        with patch.object(dispatcher, "_assign_tasks_locked"):
            dispatcher._assign_tasks()

        assert dispatcher._read_limits == tuple(USB)

    def test_the_worker_waits_when_every_queued_file_is_held(self):
        pool = _pool((None, "local"), (None, "local"))
        _busy_with(pool.workers[0], "/mnt/usb-share/1.mkv")
        tracker = _tracker("/mnt/usb-share/2.mkv", "/mnt/usb-share/3.mkv", limits=USB)

        assert _claim(JobDispatcher(pool), tracker) is None
        assert not pool.workers[1].is_busy, "the free worker isn't left claimed"
        assert len(tracker.item_queue) == 2

    def test_a_held_file_goes_once_the_slot_frees(self):
        pool = _pool((None, "local"), (None, "local"))
        _busy_with(pool.workers[0], "/mnt/usb-share/1.mkv")
        tracker = _tracker("/mnt/usb-share/2.mkv", limits=USB)
        dispatcher = JobDispatcher(pool)
        assert _claim(dispatcher, tracker) is None

        pool.workers[0].is_busy = False
        pool.workers[0].current_task = None
        worker, item = _claim(dispatcher, tracker)

        assert item.canonical_path == "/mnt/usb-share/2.mkv"

    def test_the_prefix_stops_at_a_folder_boundary(self):
        pool = _pool((None, "local"), (None, "local"))
        _busy_with(pool.workers[0], "/a/bc/1.mkv")
        tracker = _tracker("/a/b/2.mkv", limits=[ReadLimit("/a/b", 1)])

        worker, item = _claim(JobDispatcher(pool), tracker)

        assert item.canonical_path == "/a/b/2.mkv"

    @pytest.mark.parametrize("idle", [False, True], ids=["sweep", "idle"])
    def test_a_held_file_is_skipped_when_routing_rules_send_files_to_a_gpu(self, idle):
        """A job whose files a routing rule sends to a GPU takes the sweep (``requirements``), or with ``idle`` the
        rules' needs only; a held file is passed over on both."""
        pool = _pool((None, "local"), (None, "local"))
        _busy_with(pool.workers[0], "/mnt/usb-share/0.mkv")
        tracker = _tracker("/mnt/usb-share/1.mkv", "/data/2.mkv", limits=USB)
        tracker.requirements = {"/data/gpu.mkv": Requirement("AV1", needs=False)}

        worker, item = _claim(JobDispatcher(pool), tracker, idle=idle)

        assert (worker, item.canonical_path) == (pool.workers[1], "/data/2.mkv")
        assert [i.canonical_path for i in tracker.item_queue] == ["/mnt/usb-share/1.mkv"]

    @pytest.mark.parametrize("idle", [False, True], ids=["sweep", "idle"])
    def test_an_all_held_queue_with_routing_rules_leaves_the_worker_free(self, idle):
        pool = _pool((None, "local"), (None, "local"))
        _busy_with(pool.workers[0], "/mnt/usb-share/0.mkv")
        tracker = _tracker("/mnt/usb-share/1.mkv", "/mnt/usb-share/2.mkv", limits=USB)
        tracker.requirements = {"/data/gpu.mkv": Requirement("AV1", needs=False)}

        assert _claim(JobDispatcher(pool), tracker, idle=idle) is None
        assert not pool.workers[1].is_busy

    def test_a_held_file_is_skipped_on_the_node_limited_path_too(self):
        """A job with per-file node limits walks its queue file by file; a held file is passed over there as well."""
        pool = _pool(("a", "A"), ("b", "B"))
        _busy_with(pool.workers[0], "/mnt/usb-share/1.mkv")
        tracker = _tracker("/mnt/usb-share/2.mkv", "/data/3.mkv", limits=USB)
        tracker.excluded_nodes = {"/data/3.mkv": {"a": "can't see it"}}

        worker, item = _claim(JobDispatcher(pool), tracker)

        assert (worker.node_id, item.canonical_path) == ("b", "/data/3.mkv")


def _run_job(paths: list[str], process, limits: list[ReadLimit], workers: int = 3) -> JobTracker:
    pool = _pool(*[(None, "local")] * workers)
    dispatcher = JobDispatcher(pool)
    handlers = KindHandlers(check_fn=lambda item, *, cancel_check: None, process_fn=process, outcome_keys=KEYS)
    try:
        with (
            patch("media_preview_generator.processing.generator._notify_file_result"),
            patch("media_preview_generator.jobs.worker._notify_file_result"),
            patch("media_preview_generator.web.jobs.get_job_manager"),
        ):
            tracker = dispatcher.submit_items(
                "j1", _items(*paths), _config(limits), MagicMock(), kind="intro_credits", handlers=handlers
            )
            assert tracker.wait(timeout=20)
    finally:
        dispatcher.shutdown()
    return tracker


class TestWholeJob:
    def test_files_under_the_folder_run_one_at_a_time_and_all_finish_on_success_and_failure(self):
        lock = threading.Lock()
        running: list[str] = []
        peak = {"usb": 0}
        done: list[str] = []

        def process(item, **_kwargs):
            with lock:
                running.append(item.canonical_path)
                peak["usb"] = max(peak["usb"], sum(p.startswith("/mnt/usb-share/") for p in running))
            time.sleep(0.05)
            with lock:
                running.remove(item.canonical_path)
                done.append(item.canonical_path)
            if item.canonical_path.endswith("fail.mkv"):
                raise RuntimeError("decoder blew up")
            return ItemOutcome("markers_published", "ok")

        usb = [f"/mnt/usb-share/{name}.mkv" for name in ("1", "fail", "3", "4")]
        tracker = _run_job([*usb, "/data/a.mkv", "/data/b.mkv"], process, USB)

        assert peak["usb"] == 1
        assert sorted(done) == sorted([*usb, "/data/a.mkv", "/data/b.mkv"])
        assert tracker.failed == 1

    def test_no_limit_runs_files_under_the_folder_together(self):
        lock = threading.Lock()
        running: list[str] = []
        peak = {"n": 0}
        gate = threading.Barrier(3, timeout=5)

        def process(item, **_kwargs):
            with lock:
                running.append(item.canonical_path)
                peak["n"] = max(peak["n"], len(running))
            gate.wait()
            with lock:
                running.remove(item.canonical_path)
            return ItemOutcome("markers_published", "ok")

        _run_job([f"/mnt/usb-share/{n}.mkv" for n in range(3)], process, [])

        assert peak["n"] == 3

    def test_a_cancelled_job_frees_its_slot_for_another_job(self):
        pool = _pool((None, "local"), (None, "local"))
        dispatcher = JobDispatcher(pool)
        started = threading.Event()
        ran_b: list[str] = []

        def slow(item, *, cancel_check=None, **_kwargs):
            started.set()
            while not cancel_check():
                time.sleep(0.01)
            raise RuntimeError("cancelled")

        def quick(item, **_kwargs):
            ran_b.append(item.canonical_path)
            return ItemOutcome("markers_published", "ok")

        def handlers(fn):
            return KindHandlers(check_fn=lambda item, *, cancel_check: None, process_fn=fn, outcome_keys=KEYS)

        try:
            with (
                patch("media_preview_generator.processing.generator._notify_file_result"),
                patch("media_preview_generator.jobs.worker._notify_file_result"),
                patch("media_preview_generator.web.jobs.get_job_manager"),
            ):
                a = dispatcher.submit_items(
                    "a", _items("/mnt/usb-share/1.mkv"), _config(USB), MagicMock(),
                    kind="intro_credits", handlers=handlers(slow),
                )  # fmt: skip
                assert started.wait(timeout=10)
                b = dispatcher.submit_items(
                    "b", _items("/mnt/usb-share/2.mkv"), _config(USB), MagicMock(),
                    kind="intro_credits", handlers=handlers(quick),
                )  # fmt: skip
                time.sleep(0.5)
                assert ran_b == [], "the folder's one slot is taken by job a's file"
                dispatcher.cancel_job("a")
                assert b.wait(timeout=10)
                a.wait(timeout=10)
        finally:
            dispatcher.shutdown()

        assert ran_b == ["/mnt/usb-share/2.mkv"]
