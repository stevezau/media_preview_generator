"""FFmpeg not answering during GPU detection leaves the GPUs unknown: it is tried again and never kept as "no GPU"."""

from __future__ import annotations

import subprocess
import threading

import pytest
from loguru import logger

from media_preview_generator import upgrade
from media_preview_generator.gpu import detect
from media_preview_generator.gpu.detect import detect_all_gpus as real_detect_all_gpus
from media_preview_generator.gpu.ffmpeg_capabilities import FFmpegNoAnswerError
from media_preview_generator.nodes.server import info
from media_preview_generator.web.routes import _helpers
from media_preview_generator.web.settings_manager import SettingsManager

SILENT = FFmpegNoAnswerError("didn't answer within 30 seconds")
FOUND = [("INTEL", "/dev/dri/renderD128", {"name": "Iris Xe", "status": "ok"})]
UNFINISHED = (
    "The GPU check didn't finish: FFmpeg didn't answer within 30 seconds. This app tries again by itself and uses the "
    "CPU until then."
)


@pytest.fixture
def log():
    lines: list[tuple[str, str]] = []
    sink = logger.add(lambda m: lines.append((m.record["level"].name, m.record["message"])), level="DEBUG")
    yield lines
    logger.remove(sink)


class Detection:
    """``detect_all_gpus`` giving one queued answer per call (the last one repeating), with the retry thread and the
    worker pool's refresh counted, not run."""

    def __init__(self, monkeypatch):
        self.answers: list = [FOUND]
        self.calls = 0
        self.retry_threads = 0
        self.pool_refreshed = threading.Event()
        monkeypatch.setattr(detect, "detect_all_gpus", self._detect)
        monkeypatch.setattr(_helpers, "_start_gpu_retries", self._count_thread)
        monkeypatch.setattr(_helpers, "_add_late_gpu_workers", self.pool_refreshed.set)

    def _detect(self):
        self.calls += 1
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def _count_thread(self):
        self.retry_threads += 1


@pytest.fixture
def detection(monkeypatch):
    monkeypatch.setattr(_helpers, "_gpu_no_answer", "")
    monkeypatch.setattr(_helpers, "_gpu_retry_running", False)
    monkeypatch.setattr(_helpers, "_gpu_last_found", [])
    _helpers.clear_gpu_cache()
    yield Detection(monkeypatch)
    _helpers.clear_gpu_cache()


@pytest.mark.parametrize("system", ["Linux", "Windows", "Darwin"])
@pytest.mark.parametrize(
    "answer",
    [subprocess.TimeoutExpired("ffmpeg", 30), subprocess.CompletedProcess("ffmpeg", 1, "", "no libfoo.so")],
    ids=["timeout", "exit_1"],
)
def test_detection_raises_when_ffmpeg_does_not_list_its_accelerators(monkeypatch, system, answer):
    def run(cmd, **kwargs):
        if "-hwaccels" in cmd and isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(detect.platform, "system", lambda: system)
    monkeypatch.setattr(detect, "_log_system_info", lambda: None)
    monkeypatch.setattr(detect, "is_windows", lambda: system == "Windows")
    monkeypatch.setattr(detect, "is_macos", lambda: system == "Darwin")
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(FFmpegNoAnswerError):
        real_detect_all_gpus()


def test_one_detection_asks_for_the_accelerators_once(monkeypatch):
    asked = []

    def run(cmd, **kwargs):
        if "-hwaccels" in cmd:
            asked.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "Hardware acceleration methods:\nvaapi\n", "")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(detect.platform, "system", lambda: "Linux")
    for times in (1, 2):  # the next detection asks again
        real_detect_all_gpus()
        assert len(asked) == times


class TestTheAppsCache:
    def test_no_answer_is_no_gpu_for_now_and_one_retry_thread(self, detection, log):
        detection.answers = [SILENT]
        assert _helpers._ensure_gpu_cache() == []
        assert _helpers._ensure_gpu_cache() == []
        assert _helpers.gpu_check_unfinished() == UNFINISHED
        assert _helpers.rescan_gpu_cache() == []
        assert (detection.calls, detection.retry_threads) == (2, 1)
        assert [level for level, message in log if message == UNFINISHED] == ["WARNING", "DEBUG"]

    def test_retries_wait_longer_each_time_until_the_gpus_are_found(self, detection):
        detection.answers = [SILENT, SILENT, SILENT, SILENT, SILENT, FOUND]
        _helpers._ensure_gpu_cache()
        waits: list[float] = []
        _helpers._retry_unanswered_detection(sleep=waits.append)
        assert waits == [60, 300, 900, 900, 900]
        assert [gpu["device"] for gpu in _helpers._ensure_gpu_cache()] == ["/dev/dri/renderD128"]
        assert _helpers.gpu_check_unfinished() == ""
        assert detection.pool_refreshed.is_set()
        assert _helpers._gpu_retry_running is False

    def test_a_late_answer_of_no_gpus_is_kept_and_leaves_the_pool_alone(self, detection):
        detection.answers = [SILENT, []]
        _helpers._ensure_gpu_cache()
        _helpers._retry_unanswered_detection(sleep=lambda s: None)
        assert _helpers._ensure_gpu_cache() == []
        assert _helpers.gpu_check_unfinished() == ""
        assert not detection.pool_refreshed.is_set()

    def test_a_rescan_that_finds_the_gpus_ends_the_retries_and_refreshes_the_pool(self, detection):
        detection.answers = [SILENT, FOUND]
        _helpers._ensure_gpu_cache()
        assert len(_helpers.rescan_gpu_cache()) == 1
        assert detection.pool_refreshed.wait(5)
        _helpers._retry_unanswered_detection(sleep=lambda s: None)
        assert detection.calls == 2

        detection.answers = [SILENT]  # a later silence gets a thread of its own
        _helpers.rescan_gpu_cache()
        assert detection.retry_threads == 2

    @pytest.mark.parametrize("second", [SILENT, RuntimeError("boom")], ids=["silent", "other_error"])
    def test_rescans_without_an_answer_keep_the_gpus_found_before(self, detection, second):
        detection.answers = [FOUND, SILENT, second, []]
        before = _helpers._ensure_gpu_cache()
        assert _helpers.rescan_gpu_cache() == before != []
        assert _helpers.rescan_gpu_cache() == before
        assert _helpers._ensure_gpu_cache() == before
        assert "keeps the GPUs it found before until then" in _helpers.gpu_check_unfinished()
        assert not detection.pool_refreshed.wait(0.2)  # nothing new was found
        _helpers._retry_unanswered_detection(sleep=lambda s: None)
        assert _helpers._ensure_gpu_cache() == []  # an answer of "none" is believed

    @pytest.mark.parametrize(
        ("later", "refreshed"),
        [
            ([("INTEL", "/dev/dri/renderD128", {"status": "failed"})], False),
            ([("INTEL", "/dev/dri/renderD128", {"status": "failed"}), ("NVIDIA", "cuda:0", {})], False),
            ([("NVIDIA", "cuda:0", {})], False),
            ([*FOUND, ("NVIDIA", "cuda:0", {})], True),
        ],
        ids=["it_failed", "it_failed_beside_a_new_one", "it_is_gone", "one_more"],
    )
    def test_a_retry_never_takes_workers_from_the_running_pool(self, detection, later, refreshed):
        # A busy GPU can fail its decode test; refreshing the pool then would drop a running job's GPU workers.
        detection.answers = [FOUND, SILENT, later]
        _helpers._ensure_gpu_cache()
        _helpers.rescan_gpu_cache()
        _helpers._retry_unanswered_detection(sleep=lambda s: None)
        assert detection.calls == 3
        assert detection.pool_refreshed.wait(5 if refreshed else 0.2) is refreshed

    def test_others_read_the_old_list_while_a_rescan_runs(self, detection, monkeypatch):
        before = _helpers._ensure_gpu_cache()
        seen = []
        monkeypatch.setattr(detect, "detect_all_gpus", lambda: seen.append(_helpers._ensure_gpu_cache()) or [])
        assert _helpers.rescan_gpu_cache() == []
        assert seen == [before]

    def test_an_ordinary_first_detection_leaves_the_pool_alone(self, detection):
        assert len(_helpers._ensure_gpu_cache()) == 1
        assert not detection.pool_refreshed.wait(0.2)
        assert detection.retry_threads == 0


class TestSettingsUpgrades:
    """Each runs once and saves its result, so it asks twice and tells the user what was lost."""

    @pytest.fixture
    def settings(self, tmp_path):
        return SettingsManager(config_dir=str(tmp_path))

    def test_old_gpu_count_survives_one_silence(self, detection, settings):
        settings.set("gpu_threads", 4)
        detection.answers = [SILENT, FOUND]
        upgrade._migrate_to_v2(settings)
        assert [(g["device"], g["workers"]) for g in settings.get("gpu_config")] == [("/dev/dri/renderD128", 4)]

    def test_old_gpu_count_that_could_not_be_moved_is_on_the_upgrade_card(self, detection, settings):
        settings.set("gpu_threads", 4)
        detection.answers = [SILENT]
        upgrade._migrate_schema(settings)
        assert upgrade._OLD_GPU_SETTINGS_LOST in settings.get("_pending_migration_notice")["notes"]

    @pytest.mark.parametrize("silences", [1, 2], ids=["found_on_the_second_try", "never_found"])
    def test_a_gpu_count_from_the_environment_is_kept_or_on_the_upgrade_card(
        self, detection, settings, monkeypatch, silences
    ):
        monkeypatch.setenv("GPU_THREADS", "4")
        detection.answers = [SILENT] * silences + [FOUND] * (2 - silences)
        upgrade.run_migrations(settings)
        assert [g["workers"] for g in settings.get("gpu_config")] == [4] * (2 - silences)
        notes = settings.get("_pending_migration_notice")["notes"]
        assert (upgrade._OLD_GPU_SETTINGS_LOST in notes) is (silences == 2)

    def test_a_worker_group_is_made_after_one_silence_but_not_for_a_failed_gpu(self, detection, settings):
        settings.apply_changes(updates={"_schema_version": 20, "setup_complete": True, "cpu_threads": 1})
        detection.answers = [SILENT, [*FOUND, ("NVIDIA", "cuda:0", {"status": "failed"})]]
        upgrade._migrate_schema(settings)
        members = [member for group in settings.worker_groups for member in group["members"]]
        assert [m["device"] for m in members if m["resource"] == "gpu"] == ["/dev/dri/renderD128"]

    def test_a_gpu_left_without_a_worker_group_is_on_the_upgrade_card(self, detection, settings):
        settings.apply_changes(updates={"_schema_version": 20, "setup_complete": True, "cpu_threads": 1})
        detection.answers = [SILENT]
        upgrade._migrate_schema(settings)
        assert upgrade._NO_GROUP_FOR_GPU in settings.get("_pending_migration_notice")["notes"]


def test_a_node_keeps_its_gpus_and_says_why_the_check_did_not_finish(tmp_path, log):
    answers = [SILENT, FOUND, SILENT, SILENT, FOUND]

    def detect_next():
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    worker = info.WorkerInfo(temp_root=str(tmp_path), detect=detect_next)
    assert worker.rescan() == []  # no list yet: the app reads the error as a check still to come
    assert worker.gpu_error == "FFmpeg didn't answer within 30 seconds"
    assert len(worker.rescan()) == 1
    assert worker.gpu_error is None
    for _ in range(2):
        assert len(worker.rescan(quiet=True)) == 1
        assert worker.gpu_error == "FFmpeg didn't answer within 30 seconds"
    worker.rescan(quiet=True)
    assert worker.gpu_error is None
    assert [level for level, message in log if "keeps its last GPU list" in message] == ["WARNING", "WARNING", "DEBUG"]
