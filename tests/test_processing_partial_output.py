"""Which frames from an FFmpeg run that didn't exit cleanly become the preview.

A run can stop part-way and leave frames on disk. The rule, per run and per tier:

* interrupted, i.e. stopped from outside wherever it was: a SIGTERM, SIGINT, SIGHUP or SIGKILL (raw, as FFmpeg's own
  255 after one, or a shell's 129/130/143/137), the stall watchdog, or an I/O error (exit 251) whose stderr shows no GPU
  error. On any tier the frames are discarded and nothing is published. A GPU run hands the file to the CPU; a CPU
  run fails, so the job retries it later;
* ended on the file: a non-zero exit of its own, a crash (SIGSEGV, SIGABRT, SIGBUS, SIGFPE or SIGILL, raw or as a
  shell's 128+n: the same file crashes the same way on every scan), or exit 251 with a GPU, hardware accelerator or
  OpenCL error in its stderr. With at least ``PUBLISH_MIN_FRAME_RATIO`` of the expected frames (runtime / thumbnail
  interval) it is published with a warning on any tier, so decoders that only error at EOF keep their GPU offload
  instead of paying a second full decode on the CPU. With fewer, a GPU run hands the file to the CPU and a CPU run
  publishes the short preview with a warning (a truncated file fails the same way on every scan);
* the folder refused a write: full, over its quota, read-only or not writable by this user (ENOSPC exit 228, EROFS
  exit 226, the error's text on an output line, or the folder refusing a new file itself). On any tier and device the
  frames are deleted and ``WorkingFolderError`` ends the file at once: whatever the run wrote stops where the folder
  filled up, and the next tier or the CPU writes to the same folder;
* exit 0: published.

The Dolby Vision ladder (hardware DV5 -> software libplacebo -> DV-safe chain -> CPU) follows the same table:
the software-libplacebo and DV-safe tiers are for runs that ended on the file having written nothing (a filter chain
the GPU or file can't take), so an interrupted run, or one whose frames were discarded, goes straight to the CPU (GPU)
or fails (CPU).

Only the FFmpeg boundary is mocked; counting, cleanup, renaming and the cascade run for real against ``tmp_path``.
"""

import contextlib
import errno
import itertools
import os
import shutil
import signal
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.nodes.temp_problem import TempProblem
from media_preview_generator.processing.ffmpeg_runner import STALL_WATCHDOG_LINE, create_ffmpeg_runner
from media_preview_generator.processing.generator import (
    FFMPEG_STALL_TIMEOUT_SEC,
    CancellationError,
    FfmpegStartError,
    WorkingFolderError,
    _diagnose_ffmpeg_exit_code,
    _folder_write_errno,
    _was_interrupted,
    gpu_fallback_announcement,
)
from tests.helpers.ffmpeg_runs import (
    AT_RATIO,
    BELOW_RATIO,
    CANT_OPEN_FRAME_STDERR,
    EXPECTED,
    FFMPEG_SIGNALLED,
    FOLDER_FULL,
    FOLDER_FULL_STDERR,
    FOLDER_NOT_PERMITTED_STDERR,
    FOLDER_PERMISSION_DENIED_STDERR,
    FOLDER_READ_ONLY,
    FOLDER_READ_ONLY_STDERR,
    HWACCEL_LINE,
    IO_ERROR,
    MESA_SHADER_CACHE_LINE,
    NEARLY_ALL,
    NOT_PERMITTED,
    OLD_FFMPEG_FULL_LINE,
    OPENCL_DEBUG_CHATTER,
    OPENCL_LINE,
    OVER_QUOTA_LINE,
    PERMISSION_DENIED,
    RAW_SIGABRT,
    RAW_SIGINT,
    RAW_SIGSEGV,
    SELF_EXIT,
    SHELL_SIGABRT,
    SHELL_SIGBUS,
    SHELL_SIGKILL,
    SHELL_SIGSEGV,
    STALL_KILLED,
    VIDEO_PERMISSION_DENIED_STDERR,
    Outcome,
    _job_logged,
    _make_movie,
    _tier,
    _warned,
    _write_frames,
    assert_failed,
    assert_handed_to_cpu,
    assert_published,
    assert_published_with_warning,
    assert_refused,
)
from tests.helpers.skips import needs_ffmpeg, posix_not_root


class TestInterruptedOrEndedOnTheFile:
    """Every exit code the rule branches on, one cell each: stopped from outside, or ended on the file."""

    @pytest.mark.parametrize(
        "rc",
        [
            -signal.SIGHUP,
            -signal.SIGINT,
            -signal.SIGKILL,
            -signal.SIGTERM,
            FFMPEG_SIGNALLED,
            128 + signal.SIGHUP,
            128 + signal.SIGINT,
            128 + signal.SIGKILL,
            128 + signal.SIGTERM,
        ],
        ids=["raw-sighup", "raw-sigint", "raw-sigkill", "raw-sigterm", "ffmpeg-255", "129", "130", "137", "143"],
    )
    def test_a_signal_from_outside_interrupts(self, rc):
        assert _was_interrupted(rc, []) is True

    @pytest.mark.parametrize(
        "sig", [signal.SIGSEGV, signal.SIGABRT, signal.SIGBUS, signal.SIGFPE, signal.SIGILL], ids=lambda s: s.name
    )
    @pytest.mark.parametrize("form", ["raw", "shell"])
    def test_a_crash_ends_on_the_file(self, sig, form):
        rc = -sig if form == "raw" else 128 + sig
        assert _was_interrupted(rc, []) is False

    def test_the_stall_watchdog_interrupts(self):
        assert _was_interrupted(STALL_KILLED, ["frame=10", STALL_WATCHDOG_LINE]) is True

    @pytest.mark.parametrize(
        ("stderr", "interrupted"),
        [
            ([], True),
            (["Error writing trailer: Input/output error"], True),
            (OPENCL_DEBUG_CHATTER, True),
            ([HWACCEL_LINE], False),
            ([OPENCL_LINE], False),
        ],
        ids=["no-stderr", "plain-io", "plain-io-with-opencl-debug-chatter", "gpu-error", "opencl-error"],
    )
    def test_exit_251_interrupts_only_without_a_gpu_error(self, stderr, interrupted):
        assert _was_interrupted(IO_ERROR, stderr) is interrupted

    @pytest.mark.parametrize("rc", [0, SELF_EXIT, 234, 69])
    def test_an_exit_of_its_own_ends_on_the_file(self, rc):
        assert _was_interrupted(rc, []) is False


# (id, rc, frames written, verdict on GPU, verdict on CPU[, stderr]). "publish-warn" = published with a WARNING line.
OUTCOMES = [
    ("exit-0", 0, EXPECTED, "publish", "publish"),
    # Interrupted: stopped from outside wherever it was. TestInterruptedOrEndedOnTheFile lists every signal code.
    ("stall-kill", STALL_KILLED, NEARLY_ALL, "cpu", "fail"),
    ("sigterm", FFMPEG_SIGNALLED, NEARLY_ALL, "cpu", "fail"),
    ("sigterm-complete", FFMPEG_SIGNALLED, EXPECTED, "cpu", "fail"),
    ("shell-sigkill-137", SHELL_SIGKILL, NEARLY_ALL, "cpu", "fail"),
    ("io-error-251", IO_ERROR, NEARLY_ALL, "cpu", "fail"),
    ("io-error-251-complete", IO_ERROR, EXPECTED, "cpu", "fail"),
    ("io-error-251-opencl-debug-chatter", IO_ERROR, NEARLY_ALL, "cpu", "fail", *OPENCL_DEBUG_CHATTER),
    # Ended on the file: a self exit, a crash, or exit 251 from a GPU error.
    ("self-exit-99pct", SELF_EXIT, NEARLY_ALL, "publish-warn", "publish-warn"),
    ("self-exit-exactly-95pct", SELF_EXIT, AT_RATIO, "publish-warn", "publish-warn"),
    ("self-exit-94pct", SELF_EXIT, BELOW_RATIO, "cpu", "publish-warn"),
    ("self-exit-40pct", SELF_EXIT, 40, "cpu", "publish-warn"),
    ("crash-raw-sigsegv-99pct", RAW_SIGSEGV, NEARLY_ALL, "publish-warn", "publish-warn"),
    ("crash-shell-sigsegv-99pct", SHELL_SIGSEGV, NEARLY_ALL, "publish-warn", "publish-warn"),
    ("crash-raw-sigabrt-exactly-95pct", RAW_SIGABRT, AT_RATIO, "publish-warn", "publish-warn"),
    ("crash-raw-sigsegv-94pct", RAW_SIGSEGV, BELOW_RATIO, "cpu", "publish-warn"),
    ("crash-shell-sigbus-40pct", SHELL_SIGBUS, 40, "cpu", "publish-warn"),
    ("io-error-251-gpu-error-99pct", IO_ERROR, NEARLY_ALL, "publish-warn", "publish-warn", HWACCEL_LINE),
    ("io-error-251-opencl-error-99pct", IO_ERROR, NEARLY_ALL, "publish-warn", "publish-warn", OPENCL_LINE),
    ("io-error-251-gpu-error-exactly-95pct", IO_ERROR, AT_RATIO, "publish-warn", "publish-warn", HWACCEL_LINE),
    ("io-error-251-gpu-error-94pct", IO_ERROR, BELOW_RATIO, "cpu", "publish-warn", HWACCEL_LINE),
    # The folder refused a write: never published, on any device, however many frames it holds.
    ("folder-full-228", FOLDER_FULL, 2, "refused", "refused", *FOLDER_FULL_STDERR),
    ("folder-full-228-99pct", FOLDER_FULL, NEARLY_ALL, "refused", "refused", *FOLDER_FULL_STDERR),
    ("folder-full-228-stderr-cut-off", FOLDER_FULL, 40, "refused", "refused"),
    ("folder-full-old-ffmpeg-exit-1", SELF_EXIT, 40, "refused", "refused", OLD_FFMPEG_FULL_LINE),
    ("folder-read-only-226", FOLDER_READ_ONLY, 0, "refused", "refused", *FOLDER_READ_ONLY_STDERR),
    ("folder-over-quota-134", SHELL_SIGABRT, 40, "refused", "refused", OVER_QUOTA_LINE),
    ("crash-shell-sigabrt-134-99pct", SHELL_SIGABRT, NEARLY_ALL, "publish-warn", "publish-warn"),
    ("mesa-read-only-cache-99pct", SELF_EXIT, NEARLY_ALL, "publish-warn", "publish-warn", MESA_SHADER_CACHE_LINE),
]


def _attempt(row: tuple) -> tuple:
    """A row's one FFmpeg run: (rc, frames[, stderr])."""
    return (row[1], row[2], *row[5:])


def _check(outcome: Outcome, verdict: str, rc: int, n_frames: int) -> None:
    if verdict == "publish":
        assert_published(outcome, n_frames)
        assert not _warned(outcome, "publishing them"), outcome.warnings
    elif verdict == "publish-warn":
        assert_published_with_warning(outcome, rc, n_frames)
    elif verdict == "cpu":
        assert_handed_to_cpu(outcome)
    elif verdict == "refused":
        assert_refused(outcome)
    else:
        assert_failed(outcome, rc)


class TestPublishOrDiscardMatrix:
    @pytest.mark.parametrize(
        ("attempt", "verdict"),
        [pytest.param(_attempt(row), row[3], id=row[0]) for row in OUTCOMES],
    )
    def test_gpu_run(self, ffmpeg_run, attempt, verdict):
        rc, n_frames = attempt[:2]
        outcome = ffmpeg_run([attempt], gpu="NVIDIA")

        _check(outcome, verdict, rc, n_frames)
        assert len(outcome.calls) == 1, "the verdict comes from the one GPU run; nothing is re-decoded on the GPU"
        if verdict == "cpu" and rc != 0:
            assert f"exit code {rc}" in str(outcome.result)

    @pytest.mark.parametrize(
        ("attempt", "verdict"),
        [pytest.param(_attempt(row), row[4], id=row[0]) for row in OUTCOMES],
    )
    def test_cpu_run(self, ffmpeg_run, attempt, verdict):
        rc, n_frames = attempt[:2]
        outcome = ffmpeg_run([attempt])

        _check(outcome, verdict, rc, n_frames)
        assert len(outcome.calls) == 1

    def test_gpu_self_exit_is_discarded_when_the_runtime_is_unknown(self, ffmpeg_run):
        """No duration means no expected count to measure against: the GPU run can't show it's complete."""
        outcome = ffmpeg_run([(SELF_EXIT, NEARLY_ALL)], gpu="NVIDIA", duration_s=None)

        assert_handed_to_cpu(outcome)
        assert _warned(outcome, f"exited with code {SELF_EXIT}", "discarding"), outcome.warnings

    def test_cpu_self_exit_is_published_short_when_the_runtime_is_unknown(self, ffmpeg_run):
        outcome = ffmpeg_run([(SELF_EXIT, 40)], duration_s=None)

        assert_published_with_warning(outcome, SELF_EXIT, 40)
        assert _warned(outcome, "may be short"), outcome.warnings

    @pytest.mark.parametrize(("gpu", "verdict"), [("NVIDIA", "cpu"), (None, "fail")], ids=["gpu", "cpu"])
    def test_io_error_with_no_frames(self, ffmpeg_run, gpu, verdict):
        """An I/O error says nothing about the GPU decoder either way; the CPU still gets its turn."""
        outcome = ffmpeg_run([(IO_ERROR, 0)], gpu=gpu)

        _check(outcome, verdict, IO_ERROR, 0)

    @pytest.mark.parametrize(
        ("attempt", "kind"),
        [
            ((IO_ERROR, BELOW_RATIO, HWACCEL_LINE), "hwaccel"),
            ((IO_ERROR, 0, HWACCEL_LINE), "hwaccel"),
            ((IO_ERROR, 0, OPENCL_LINE), "hwaccel"),
            ((IO_ERROR, BELOW_RATIO), "io_error"),
            ((IO_ERROR, 0), "io_error"),
        ],
        ids=["gpu-error-94pct", "gpu-error-no-frames", "opencl-error-no-frames", "plain-94pct", "plain-no-frames"],
    )
    def test_exit_251_hands_off_as_a_gpu_error_only_when_its_stderr_shows_one(self, ffmpeg_run, attempt, kind):
        outcome = ffmpeg_run([attempt], gpu="NVIDIA")

        assert_handed_to_cpu(outcome)
        assert outcome.result.kind == kind

    def test_discarded_run_logs_why(self, ffmpeg_run):
        outcome = ffmpeg_run([(STALL_KILLED, NEARLY_ALL)])

        assert _warned(outcome, f"exit code {STALL_KILLED}", f"{NEARLY_ALL} thumbnails", "discarding"), outcome.warnings

    def test_short_preview_does_not_also_claim_scrubbing_is_out_of_sync(self, ffmpeg_run):
        """The short-preview warning already explains it; the drift backstop's "unexpected, please report" doesn't
        apply."""
        outcome = ffmpeg_run([(SELF_EXIT, 40)])

        assert_published(outcome, 40)
        assert not _warned(outcome, "out of sync"), outcome.warnings


class TestAFolderThatRefusesTheThumbnails:
    """The working folder (a node's temp folder) fills up, runs out of quota or turns read-only mid-run."""

    @pytest.mark.parametrize(
        ("attempt", "code"),
        [
            ((FOLDER_FULL, 2, *FOLDER_FULL_STDERR), errno.ENOSPC),
            ((FOLDER_FULL, 2), errno.ENOSPC),
            ((FOLDER_READ_ONLY, 0, *FOLDER_READ_ONLY_STDERR), errno.EROFS),
            ((SHELL_SIGABRT, 40, OVER_QUOTA_LINE), errno.EDQUOT),
        ],
        ids=["full", "full-stderr-cut-off", "read-only", "over-quota"],
    )
    def test_the_error_names_the_folder_and_why(self, ffmpeg_run, tmp_path, attempt, code):
        # A node reads errno + filename to tell its temp folder's problem from the file's (nodes/server/tasks.py).
        outcome = ffmpeg_run([attempt], gpu="NVIDIA")

        assert_refused(outcome)
        assert (outcome.result.errno, outcome.result.filename) == (code, str(tmp_path / "frames"))
        assert _diagnose_ffmpeg_exit_code(attempt[0], list(attempt[2:])) == "folder_write_error"

    @pytest.mark.parametrize(
        ("attempt", "code"),
        [
            ((PERMISSION_DENIED, 0, *FOLDER_PERMISSION_DENIED_STDERR), errno.EACCES),
            ((NOT_PERMITTED, 0, *FOLDER_NOT_PERMITTED_STDERR), errno.EPERM),
        ],
        ids=["no-permission", "not-permitted"],
    )
    def test_a_permission_error_on_the_output_is_the_folders_when_the_folder_refuses_a_new_file(
        self, ffmpeg_run, tmp_path, attempt, code
    ):
        with self._refusing_new_files(tmp_path / "frames", code):
            outcome = ffmpeg_run([attempt], gpu="NVIDIA")

        assert_refused(outcome)
        assert (outcome.result.errno, outcome.result.filename) == (code, str(tmp_path / "frames"))

    def test_operation_not_permitted_on_the_output_of_a_folder_that_takes_files_is_not_the_folders(self, ffmpeg_run):
        # AVERROR(EPERM) is -1, FFmpeg's catch-all: an encoder's bare failure prints it on a [vost#] line.
        failed = "[vost#0:0/mjpeg @ 0x5c8427bd0700] Task finished with error code: -1 (Operation not permitted)"
        outcome = ffmpeg_run([(NOT_PERMITTED, 0, failed, "Conversion failed!")] * 4, gpu="NVIDIA")

        assert not isinstance(outcome.result, WorkingFolderError), outcome.result
        assert _diagnose_ffmpeg_exit_code(NOT_PERMITTED, [failed]) != "folder_write_error"

    @pytest.mark.parametrize("gpu", ["NVIDIA", None], ids=["gpu", "cpu"])
    def test_a_keyframe_pass_that_fills_the_folder_is_not_retried_with_full_decode(self, ffmpeg_run, gpu):
        outcome = ffmpeg_run([(FOLDER_FULL, 12, *FOLDER_FULL_STDERR), (0, EXPECTED)], gpu=gpu, keyframe_gap=1.0)

        assert_refused(outcome)
        assert [c["use_skip"] for c in outcome.calls] == [True]

    @staticmethod
    def _refusing_new_files(folder: Path, code: int):
        """The folder refuses any new file with ``code``, as a full btrfs, ZFS or XFS one does."""
        real_open = os.open

        def refusing_open(path, *args, **kwargs):
            if Path(path).parent == folder:
                raise OSError(code, os.strerror(code), path)
            return real_open(path, *args, **kwargs)

        return patch.object(os, "open", refusing_open)

    @pytest.mark.parametrize(
        "code",
        [errno.ENOSPC, errno.EROFS, errno.EACCES, errno.EPERM],
        ids=["full", "read-only", "no-permission", "not-permitted"],
    )
    def test_a_frame_file_ffmpeg_could_not_create_is_the_folders_when_it_takes_no_new_file(
        self, ffmpeg_run, tmp_path, code
    ):
        with self._refusing_new_files(tmp_path / "frames", code):
            outcome = ffmpeg_run([(IO_ERROR, 0, *CANT_OPEN_FRAME_STDERR)], gpu="NVIDIA")

        assert_refused(outcome)
        assert outcome.result.errno == code

    def test_a_frame_file_ffmpeg_could_not_create_in_a_folder_that_takes_files_is_a_plain_io_error(
        self, ffmpeg_run, tmp_path
    ):
        outcome = ffmpeg_run([(IO_ERROR, 0, *CANT_OPEN_FRAME_STDERR)], gpu="NVIDIA")

        assert_handed_to_cpu(outcome)
        assert outcome.result.kind == "io_error"
        assert os.listdir(tmp_path / "frames") == [], "the check leaves no file behind"

    @needs_ffmpeg
    @posix_not_root
    def test_real_ffmpeg_that_could_not_create_a_frame_file_in_a_full_folder_ends_on_the_folder(
        self, ffmpeg_run, tmp_path, mock_config
    ):
        """Real FFmpeg, runner and cascade. A folder without write permission makes FFmpeg's image2 muxer fail to
        create its first frame file, exactly as a full btrfs folder does; the check then finds the folder full."""
        from media_preview_generator.processing.ffmpeg_runner import create_ffmpeg_runner

        ffmpeg = shutil.which("ffmpeg")
        _make_movie(ffmpeg, tmp_path / "movie.mkv")
        mock_config.ffmpeg_path = ffmpeg
        frames = tmp_path / "frames"
        frames.mkdir()
        frames.chmod(0o555)
        try:
            with self._refusing_new_files(frames, errno.ENOSPC):
                outcome = ffmpeg_run([], gpu=None, duration_s=20, runner_factory=create_ffmpeg_runner)
        finally:
            frames.chmod(0o755)

        assert isinstance(outcome.result, WorkingFolderError), outcome.result
        assert (outcome.result.errno, outcome.result.filename) == (errno.ENOSPC, str(frames))
        refused = [line for line in outcome.warnings if "couldn't write thumbnails" in line]
        assert len(refused) == 1 and "No space left on device (exit code 251)" in refused[0], outcome.warnings
        # Nor is it put down to the video's disk as well.
        assert not any("hit an I/O error" in line for line in outcome.warnings), outcome.warnings

    @needs_ffmpeg
    @posix_not_root
    def test_real_ffmpeg_into_a_folder_this_user_may_not_write_ends_on_the_folder(
        self, ffmpeg_run, tmp_path, mock_config
    ):
        """Real FFmpeg, runner and cascade, a folder left by another user (PUID/PGID): stock 8.0.1 says only "Could not
        open file" (the check asks the folder), the app image's 8.1.2 says "Permission denied" itself."""
        from media_preview_generator.processing.ffmpeg_runner import create_ffmpeg_runner

        ffmpeg = shutil.which("ffmpeg")
        _make_movie(ffmpeg, tmp_path / "movie.mkv")
        mock_config.ffmpeg_path = ffmpeg
        frames = tmp_path / "frames"
        frames.mkdir()
        frames.chmod(0o555)
        try:
            outcome = ffmpeg_run([], gpu=None, duration_s=20, runner_factory=create_ffmpeg_runner)
        finally:
            frames.chmod(0o755)

        assert isinstance(outcome.result, WorkingFolderError), outcome.result
        assert (outcome.result.errno, outcome.result.filename) == (errno.EACCES, str(frames))
        refused = [line for line in outcome.warnings if "couldn't write thumbnails" in line]
        assert len(refused) == 1 and "Permission denied (exit code" in refused[0], outcome.warnings
        assert "check PUID and PGID" in refused[0] and "Free up space" not in refused[0], refused[0]

    @needs_ffmpeg
    @posix_not_root
    def test_real_ffmpeg_on_a_video_this_user_may_not_read_is_not_the_folders(self, ffmpeg_run, tmp_path, mock_config):
        from media_preview_generator.processing.ffmpeg_runner import create_ffmpeg_runner

        ffmpeg = shutil.which("ffmpeg")
        movie = tmp_path / "movie.mkv"
        _make_movie(ffmpeg, movie)
        mock_config.ffmpeg_path = ffmpeg
        movie.chmod(0)
        try:
            outcome = ffmpeg_run([], gpu=None, duration_s=20, runner_factory=create_ffmpeg_runner)
        finally:
            movie.chmod(0o644)

        assert_failed(outcome, PERMISSION_DENIED)
        assert not any("couldn't write thumbnails" in line for line in outcome.warnings), outcome.warnings

    def test_a_video_this_user_may_not_read_is_the_files_failure(self, ffmpeg_run):
        outcome = ffmpeg_run([(PERMISSION_DENIED, 0, *VIDEO_PERMISSION_DENIED_STDERR)] * 4, gpu=None)

        assert_failed(outcome, PERMISSION_DENIED)
        assert _folder_write_errno(PERMISSION_DENIED, VIDEO_PERMISSION_DENIED_STDERR) is None
        assert _diagnose_ffmpeg_exit_code(PERMISSION_DENIED, VIDEO_PERMISSION_DENIED_STDERR) != "folder_write_error"

    def test_the_errors_text_is_read_as_ffmpeg_words_it_whatever_the_os_calls_the_errno(self, monkeypatch):
        # Windows has no EDQUOT: Python's is WSAEDQUOT, which os.strerror calls "Unknown error".
        real_strerror = os.strerror
        monkeypatch.setattr(
            os, "strerror", lambda code: "Unknown error" if code == errno.EDQUOT else real_strerror(code)
        )
        unknown = "[out#0/image2 @ 0x5edfed1ba180] Task finished with error code: -1313558101 (Unknown error)"

        assert _folder_write_errno(SELF_EXIT, [unknown]) is None
        assert _folder_write_errno(SELF_EXIT, [OVER_QUOTA_LINE]) == errno.EDQUOT
        # macOS words it the BSD way.
        assert _folder_write_errno(SELF_EXIT, [OVER_QUOTA_LINE.replace("Disk", "Disc")]) == errno.EDQUOT


class TestStallWatchdogThroughTheRealRunner:
    """The stall cell end to end: the real runner's watchdog kills FFmpeg after it wrote nearly every frame."""

    @pytest.mark.parametrize(("gpu", "verdict"), [("NVIDIA", "cpu"), (None, "fail")], ids=["gpu", "cpu"])
    def test_stall_kill_after_nearly_all_frames_is_discarded(self, ffmpeg_run, tmp_path, gpu, verdict):
        from media_preview_generator.processing.ffmpeg_runner import create_ffmpeg_runner

        out = str(tmp_path / "frames")
        procs: list[MagicMock] = []

        def popen(args, **_kwargs):
            assert args[-1] == f"{out}/img-%06d.jpg"
            _write_frames(out, NEARLY_ALL)
            proc = MagicMock(pid=4242, returncode=STALL_KILLED)
            proc.poll.return_value = None  # never exits on its own: only the watchdog ends it
            procs.append(proc)
            return proc

        # Every clock read is one stall timeout later than the last, so the first check trips the watchdog.
        fake_time = MagicMock(time_ns=time.time_ns)
        fake_time.monotonic.side_effect = (i * (FFMPEG_STALL_TIMEOUT_SEC + 1) for i in itertools.count())
        with (
            patch("media_preview_generator.processing.ffmpeg_runner.subprocess.Popen", side_effect=popen),
            patch("media_preview_generator.processing.ffmpeg_runner.time", fake_time),
        ):
            outcome = ffmpeg_run([], gpu=gpu, runner_factory=create_ffmpeg_runner)

        _check(outcome, verdict, STALL_KILLED, 0)
        assert len(procs) == 1
        procs[0].kill.assert_called_once_with()
        if gpu:
            # The hand-off names the stall (the runner says so in the stderr it returns), not a codec or a signal.
            assert outcome.result.kind == "stall"


class TestTheRunnersFailureLines:
    """The real runner's WARNING for a failed FFmpeg names the cause the exit code and stderr point at: exit 251 names
    both places an I/O error can come from (and no disk when the stderr shows the GPU failed); only a SIGKILL is put
    down to the out-of-memory killer; a crash signal is FFmpeg crashing on the file."""

    @staticmethod
    def _run_real(run, tmp_path, rc: int, stderr: str = "", gpu: str | None = "NVIDIA") -> Outcome:
        from media_preview_generator.processing.ffmpeg_runner import create_ffmpeg_runner

        def popen(args, **kwargs):
            if stderr:
                kwargs["stderr"].write(stderr + "\n")
                kwargs["stderr"].flush()
            proc = MagicMock(pid=4242, returncode=rc)
            proc.poll.return_value = rc
            return proc

        with patch("media_preview_generator.processing.ffmpeg_runner.subprocess.Popen", side_effect=popen):
            return run([], gpu=gpu, runner_factory=create_ffmpeg_runner)

    def test_a_plain_251_names_the_videos_disk_and_the_working_folder(self, ffmpeg_run, tmp_path):
        outcome = self._run_real(ffmpeg_run, tmp_path, IO_ERROR)

        assert _warned(outcome, "I/O error", "disk or network share", "working folder"), outcome.warnings
        assert outcome.result.kind == "io_error"

    @pytest.mark.parametrize(
        ("rc", "stderr", "said"),
        [
            (FOLDER_FULL, "\n".join(FOLDER_FULL_STDERR), "Free up space there"),
            (FOLDER_READ_ONLY, "\n".join(FOLDER_READ_ONLY_STDERR), "Make it writable"),
            (SHELL_SIGABRT, OVER_QUOTA_LINE, "Free up space there"),
            (
                PERMISSION_DENIED,
                "\n".join(FOLDER_PERMISSION_DENIED_STDERR),
                "Let the app's user write to it (in Docker, check PUID and PGID), or mount a bigger, writable disk",
            ),
        ],
        ids=["full", "read-only", "over-quota", "no-permission"],
    )
    def test_a_refused_write_names_the_folder_not_a_crash_or_the_gpu(
        self, ffmpeg_run, tmp_path, mock_config, rc, stderr, said
    ):
        outcome = self._run_real(ffmpeg_run, tmp_path, rc, stderr)

        assert isinstance(outcome.result, WorkingFolderError)
        refused = [line for line in outcome.warnings if "couldn't write thumbnails" in line]
        assert len(refused) == 1 and str(tmp_path / "frames") in refused[0] and said in refused[0], outcome.warnings
        assert f"mount a bigger, writable disk at {mock_config.tmp_folder}." in refused[0], refused
        assert not any(
            "crashed" in line or "hardware acceleration" in line or "GPU" in line for line in outcome.warnings
        ), outcome.warnings

    @pytest.mark.parametrize("node", [True, False], ids=["node", "app"])
    @pytest.mark.parametrize(
        ("rc", "stderr", "refuses_files", "temp_root_refuses", "handed_back"),
        [
            (FOLDER_FULL, FOLDER_FULL_STDERR, None, False, True),
            (SHELL_SIGABRT, [OVER_QUOTA_LINE], None, False, True),
            (FOLDER_READ_ONLY, FOLDER_READ_ONLY_STDERR, None, False, True),
            (PERMISSION_DENIED, FOLDER_PERMISSION_DENIED_STDERR, errno.EACCES, True, True),
            (PERMISSION_DENIED, FOLDER_PERMISSION_DENIED_STDERR, errno.EACCES, False, False),
            (NOT_PERMITTED, FOLDER_NOT_PERMITTED_STDERR, errno.EPERM, True, True),
            (NOT_PERMITTED, FOLDER_NOT_PERMITTED_STDERR, errno.EPERM, False, False),
        ],
        ids=[
            "full",
            "over-quota",
            "read-only",
            "no-permission-temp-folder-refuses",
            "no-permission-temp-folder-takes-folders",
            "not-permitted-temp-folder-refuses",
            "not-permitted-temp-folder-takes-folders",
        ],
    )
    def test_a_refused_write_on_a_node_is_one_warning_only_for_a_file_it_hands_back(
        self, ffmpeg_run, tmp_path, monkeypatch, rc, stderr, refuses_files, temp_root_refuses, handed_back, node
    ):
        """Lab: a node whose temp folder filled up logged an ERROR and five stderr WARNING lines for a file it only
        handed back to the queue, so a job that completed with every preview made read as having a failed file. A
        permission error the node fails the file for (its temp folder still takes new folders: nodes/server/tasks.py)
        keeps the ERROR and stderr lines that say why."""
        if node:
            monkeypatch.setenv("MODE", "node")
            # A node's thumbnails go to its task's folder inside its temp folder.
            monkeypatch.setenv("NODE_TEMP_DIR", str(tmp_path))
            # Its setpriv lookup would run through the stand-in Popen.
            monkeypatch.setattr(
                "media_preview_generator.processing.ffmpeg_runner.dies_with_caller", lambda args: (args, None)
            )
        else:
            monkeypatch.delenv("MODE", raising=False)
        if temp_root_refuses:
            monkeypatch.setattr(
                "media_preview_generator.nodes.server.tasks.probe_temp_folder",
                lambda temp_root: TempProblem(
                    f"The node can't write to its temp folder {temp_root} (Permission denied)", "permission"
                ),
            )

        with (
            TestAFolderThatRefusesTheThumbnails._refusing_new_files(tmp_path / "frames", refuses_files)
            if refuses_files
            else contextlib.nullcontext()
        ):
            outcome = self._run_real(ffmpeg_run, tmp_path, rc, "\n".join(stderr))

        assert isinstance(outcome.result, WorkingFolderError)
        said = [line.split("|", 1)[0] for line in outcome.warnings if "couldn't write thumbnails" in line]
        stderr_dumps = [line for line in outcome.job_log if "stderr lines" in line]
        if node and handed_back:
            # No line of FFmpeg's stderr at all: the one warning names the reason itself.
            assert not any("@ 0x" in line for line in outcome.job_log), outcome.job_log
            assert (said, stderr_dumps) == (["WARNING"], []), outcome.warnings
            assert not any(line.startswith("ERROR|") for line in outcome.warnings), outcome.warnings
        else:
            assert (said, len(stderr_dumps)) == (["ERROR"], 1), outcome.warnings

    def test_a_251_with_a_gpu_error_blames_neither(self, ffmpeg_run, tmp_path):
        outcome = self._run_real(ffmpeg_run, tmp_path, IO_ERROR, HWACCEL_LINE)

        assert not any("working folder" in line for line in outcome.warnings), outcome.warnings
        assert outcome.result.kind == "hwaccel"

    @pytest.mark.parametrize("rc", [-signal.SIGKILL, 128 + signal.SIGKILL], ids=["raw-sigkill", "137"])
    def test_a_sigkill_is_put_down_to_the_out_of_memory_killer(self, ffmpeg_run, tmp_path, rc):
        outcome = self._run_real(ffmpeg_run, tmp_path, rc, gpu=None)

        assert _job_logged(outcome, "SIGKILL", "out of memory"), outcome.job_log
        assert not any("crashed" in line for line in outcome.job_log), outcome.job_log

    @pytest.mark.parametrize(
        "rc",
        [-signal.SIGSEGV, -signal.SIGABRT, -signal.SIGBUS, -signal.SIGFPE, -signal.SIGILL, 128 + signal.SIGSEGV],
        ids=["raw-sigsegv", "raw-sigabrt", "raw-sigbus", "raw-sigfpe", "raw-sigill", "139"],
    )
    def test_a_crash_signal_is_ffmpeg_crashing_on_the_file(self, ffmpeg_run, tmp_path, rc):
        outcome = self._run_real(ffmpeg_run, tmp_path, rc, gpu=None)

        assert _job_logged(outcome, "FFmpeg crashed on", "movie.mkv"), outcome.job_log
        assert not any("memory" in line.lower() for line in outcome.job_log), outcome.job_log

    @pytest.mark.parametrize(
        "rc",
        [-signal.SIGTERM, -signal.SIGINT, -signal.SIGHUP, 128 + signal.SIGTERM, 128 + signal.SIGHUP],
        ids=["raw-sigterm", "raw-sigint", "raw-sighup", "143", "129"],
    )
    def test_another_signal_says_it_was_stopped_from_outside(self, ffmpeg_run, tmp_path, rc):
        outcome = self._run_real(ffmpeg_run, tmp_path, rc, gpu=None)

        assert _job_logged(outcome, "FFmpeg was stopped by"), outcome.job_log
        assert not any("memory" in line.lower() or "crashed" in line for line in outcome.job_log), outcome.job_log


# The Dolby Vision Profile 5 ladder. (id, gpu, attempts, verdict, tiers run).
DV_LADDER = [
    # CPU worker: libplacebo -> DV-safe; the DV-safe run is the final CPU tier.
    ("cpu/primary/stall-kill", None, [(STALL_KILLED, NEARLY_ALL)], "fail", ["primary"]),
    ("cpu/primary/io-error", None, [(IO_ERROR, NEARLY_ALL)], "fail", ["primary"]),
    # Killed or cut off before its first frame: no filter-chain tier runs (DV-safe would publish wrong colours).
    ("cpu/primary/stall-kill-no-frames", None, [(STALL_KILLED, 0), (0, EXPECTED)], "fail", ["primary"]),
    ("cpu/primary/io-error-no-frames", None, [(IO_ERROR, 0), (0, EXPECTED)], "fail", ["primary"]),
    ("cpu/primary/sigterm-no-frames", None, [(FFMPEG_SIGNALLED, 0), (0, EXPECTED)], "fail", ["primary"]),
    ("cpu/primary/raw-sigint-no-frames", None, [(RAW_SIGINT, 0), (0, EXPECTED)], "fail", ["primary"]),
    # A crash ended on the file: with nothing written, the DV-safe chain is still its last resort.
    ("cpu/primary/crash-no-frames", None, [(RAW_SIGSEGV, 0), (0, EXPECTED)], "publish", ["primary", "dv-safe"]),
    ("cpu/primary/shell-crash-no-frames", None, [(SHELL_SIGSEGV, 0), (0, EXPECTED)], "publish", ["primary", "dv-safe"]),
    ("cpu/primary/crash-99pct", None, [(RAW_SIGSEGV, NEARLY_ALL)], "publish-warn", ["primary"]),
    ("cpu/primary/crash-94pct", None, [(RAW_SIGSEGV, BELOW_RATIO)], "publish-warn", ["primary"]),
    ("cpu/primary/self-exit-99pct", None, [(SELF_EXIT, NEARLY_ALL)], "publish-warn", ["primary"]),
    ("cpu/primary/self-exit-95pct", None, [(SELF_EXIT, AT_RATIO)], "publish-warn", ["primary"]),
    ("cpu/primary/self-exit-94pct", None, [(SELF_EXIT, BELOW_RATIO)], "publish-warn", ["primary"]),
    ("cpu/dv-safe/exit-0", None, [(SELF_EXIT, 0), (0, EXPECTED)], "publish", ["primary", "dv-safe"]),
    ("cpu/dv-safe/stall-kill", None, [(SELF_EXIT, 0), (STALL_KILLED, NEARLY_ALL)], "fail", ["primary", "dv-safe"]),
    ("cpu/dv-safe/io-error", None, [(SELF_EXIT, 0), (IO_ERROR, NEARLY_ALL)], "fail", ["primary", "dv-safe"]),
    ("cpu/dv-safe/self-exit-99pct", None, [(SELF_EXIT, 0), (SELF_EXIT, NEARLY_ALL)], "publish-warn", None),
    ("cpu/dv-safe/self-exit-40pct", None, [(SELF_EXIT, 0), (SELF_EXIT, 40)], "publish-warn", ["primary", "dv-safe"]),
    ("cpu/dv-safe/raw-sigint", None, [(SELF_EXIT, 0), (RAW_SIGINT, NEARLY_ALL)], "fail", ["primary", "dv-safe"]),
    ("cpu/dv-safe/crash-40pct", None, [(SELF_EXIT, 0), (RAW_SIGSEGV, 40)], "publish-warn", ["primary", "dv-safe"]),
    # NVIDIA: CUDA decode + libplacebo -> DV-safe -> CPU.
    ("nvidia/primary/stall-kill", "NVIDIA", [(STALL_KILLED, NEARLY_ALL)], "cpu", ["primary"]),
    ("nvidia/primary/io-error", "NVIDIA", [(IO_ERROR, NEARLY_ALL)], "cpu", ["primary"]),
    ("nvidia/primary/stall-kill-no-frames", "NVIDIA", [(STALL_KILLED, 0), (0, EXPECTED)], "cpu", ["primary"]),
    ("nvidia/primary/io-error-no-frames", "NVIDIA", [(IO_ERROR, 0), (0, EXPECTED)], "cpu", ["primary"]),
    ("nvidia/primary/self-exit-99pct", "NVIDIA", [(SELF_EXIT, NEARLY_ALL)], "publish-warn", ["primary"]),
    ("nvidia/primary/self-exit-95pct", "NVIDIA", [(SELF_EXIT, AT_RATIO)], "publish-warn", ["primary"]),
    ("nvidia/primary/self-exit-94pct", "NVIDIA", [(SELF_EXIT, BELOW_RATIO)], "cpu", ["primary"]),
    ("nvidia/primary/raw-sigint-no-frames", "NVIDIA", [(RAW_SIGINT, 0), (0, EXPECTED)], "cpu", ["primary"]),
    ("nvidia/primary/crash-no-frames", "NVIDIA", [(RAW_SIGSEGV, 0), (0, EXPECTED)], "publish", ["primary", "dv-safe"]),
    ("nvidia/primary/crash-99pct", "NVIDIA", [(RAW_SIGSEGV, NEARLY_ALL)], "publish-warn", ["primary"]),
    ("nvidia/primary/crash-94pct", "NVIDIA", [(RAW_SIGSEGV, BELOW_RATIO)], "cpu", ["primary"]),
    ("nvidia/dv-safe/exit-0", "NVIDIA", [(SELF_EXIT, 0), (0, EXPECTED)], "publish", ["primary", "dv-safe"]),
    ("nvidia/dv-safe/stall-kill", "NVIDIA", [(SELF_EXIT, 0), (STALL_KILLED, NEARLY_ALL)], "cpu", None),
    ("nvidia/dv-safe/io-error", "NVIDIA", [(SELF_EXIT, 0), (IO_ERROR, NEARLY_ALL)], "cpu", None),
    ("nvidia/dv-safe/self-exit-99pct", "NVIDIA", [(SELF_EXIT, 0), (SELF_EXIT, NEARLY_ALL)], "publish-warn", None),
    ("nvidia/dv-safe/self-exit-94pct", "NVIDIA", [(SELF_EXIT, 0), (SELF_EXIT, BELOW_RATIO)], "cpu", None),
    ("nvidia/dv-safe/raw-sigint", "NVIDIA", [(SELF_EXIT, 0), (RAW_SIGINT, NEARLY_ALL)], "cpu", None),
    ("nvidia/dv-safe/crash-99pct", "NVIDIA", [(SELF_EXIT, 0), (RAW_SIGSEGV, NEARLY_ALL)], "publish-warn", None),
    ("nvidia/dv-safe/crash-94pct", "NVIDIA", [(SELF_EXIT, 0), (RAW_SIGSEGV, BELOW_RATIO)], "cpu", None),
]
# AMD (VAAPI -> Vulkan) and Intel (VAAPI -> OpenCL) add a software-libplacebo tier after the hardware one.
for _vendor in ("AMD", "INTEL"):
    _v = _vendor.lower()
    DV_LADDER += [
        (f"{_v}/primary/stall-kill", _vendor, [(STALL_KILLED, NEARLY_ALL)], "cpu", ["primary"]),
        (f"{_v}/primary/io-error", _vendor, [(IO_ERROR, NEARLY_ALL)], "cpu", ["primary"]),
        (f"{_v}/primary/stall-kill-no-frames", _vendor, [(STALL_KILLED, 0), (0, EXPECTED)], "cpu", ["primary"]),
        (f"{_v}/primary/io-error-no-frames", _vendor, [(IO_ERROR, 0), (0, EXPECTED)], "cpu", ["primary"]),
        # Exit 251 with the GPU's own error in stderr is a hardware failure, not a disk: the software tier runs.
        (
            f"{_v}/primary/io-error-gpu-error-no-frames",
            _vendor,
            [(IO_ERROR, 0, HWACCEL_LINE), (0, EXPECTED)],
            "publish",
            ["primary", "sw-libplacebo"],
        ),
        (
            f"{_v}/primary/io-error-opencl-error-no-frames",
            _vendor,
            [(IO_ERROR, 0, OPENCL_LINE), (0, EXPECTED)],
            "publish",
            ["primary", "sw-libplacebo"],
        ),
        (
            f"{_v}/primary/io-error-gpu-error-99pct",
            _vendor,
            [(IO_ERROR, NEARLY_ALL, HWACCEL_LINE)],
            "publish-warn",
            None,
        ),
        (f"{_v}/primary/crash-no-frames", _vendor, [(RAW_SIGSEGV, 0), (0, EXPECTED)], "publish", None),
        (f"{_v}/primary/self-exit-99pct", _vendor, [(SELF_EXIT, NEARLY_ALL)], "publish-warn", ["primary"]),
        (f"{_v}/primary/self-exit-95pct", _vendor, [(SELF_EXIT, AT_RATIO)], "publish-warn", ["primary"]),
        (f"{_v}/primary/self-exit-94pct", _vendor, [(SELF_EXIT, BELOW_RATIO)], "cpu", ["primary"]),
        (f"{_v}/sw-libplacebo/exit-0", _vendor, [(SELF_EXIT, 0), (0, EXPECTED)], "publish", None),
        (f"{_v}/sw-libplacebo/stall-kill", _vendor, [(SELF_EXIT, 0), (STALL_KILLED, NEARLY_ALL)], "cpu", None),
        (f"{_v}/sw-libplacebo/io-error", _vendor, [(SELF_EXIT, 0), (IO_ERROR, NEARLY_ALL)], "cpu", None),
        (
            f"{_v}/sw-libplacebo/self-exit-99pct",
            _vendor,
            [(SELF_EXIT, 0), (SELF_EXIT, NEARLY_ALL)],
            "publish-warn",
            None,
        ),
        (f"{_v}/sw-libplacebo/self-exit-94pct", _vendor, [(SELF_EXIT, 0), (SELF_EXIT, BELOW_RATIO)], "cpu", None),
        (
            f"{_v}/dv-safe/self-exit-99pct",
            _vendor,
            [(SELF_EXIT, 0), (SELF_EXIT, 0), (SELF_EXIT, NEARLY_ALL)],
            "publish-warn",
            ["primary", "sw-libplacebo", "dv-safe"],
        ),
        (
            f"{_v}/dv-safe/stall-kill",
            _vendor,
            [(SELF_EXIT, 0), (SELF_EXIT, 0), (STALL_KILLED, NEARLY_ALL)],
            "cpu",
            ["primary", "sw-libplacebo", "dv-safe"],
        ),
    ]


def _default_tiers(gpu: str | None, attempts: list[tuple]) -> list[str]:
    ladder = ["primary", "sw-libplacebo", "dv-safe"] if gpu in ("AMD", "INTEL") else ["primary", "dv-safe"]
    return ladder[: len(attempts)]


class TestDolbyVisionLadder:
    """Filter-chain tiers retry runs that exited on their own having written nothing. A run that was killed (a signal,
    FFmpeg's 255 after one, the stall watchdog) or cut off by an I/O error skips them whatever it wrote, and so does a
    run whose frames were discarded: a stalled disk never becomes a full-length wrong-colour DV-safe preview, and a
    GPU run goes straight to the CPU."""

    @pytest.mark.parametrize(
        ("gpu", "attempts", "verdict", "tiers"),
        [pytest.param(gpu, a, v, t, id=i) for i, gpu, a, v, t in DV_LADDER],
    )
    def test_ladder(self, ffmpeg_run, gpu, attempts, verdict, tiers):
        outcome = ffmpeg_run(attempts, gpu=gpu, dv5=True)

        rc, n_frames = attempts[len(outcome.calls) - 1][:2]  # the last run that happened
        _check(outcome, verdict, rc, n_frames)
        assert outcome.tiers == (tiers or _default_tiers(gpu, attempts))
        for call in outcome.calls:
            assert call["use_skip"] is False, "DV5 RPU side-data can't survive keyframe-only decode"
            if _tier(call) == "sw-libplacebo":
                assert call["init_vulkan"] is True
                assert "libplacebo" in call["vf_override"]


class TestFallbackNamesItsCause:
    """A GPU run handed to the CPU says why in words the user can act on; a stall or an I/O error is never a codec,
    and nothing a disk did is answered with "remux the file"."""

    @pytest.mark.parametrize(
        ("attempts", "kind", "said"),
        [
            ([(SELF_EXIT, 0, "No decoder for codec hevc")], "codec", "codec"),
            ([(SELF_EXIT, BELOW_RATIO)], "stopped_part_way", "stopped part-way"),
            ([(IO_ERROR, 40)], "io_error", "I/O error"),
            ([(STALL_KILLED, 40, STALL_WATCHDOG_LINE)], "stall", "stopped making progress"),
            ([(-11, 40)], "signal", "signal"),
        ],
        ids=["codec", "stopped-part-way", "io-error", "stall", "signal"],
    )
    def test_the_gpu_hand_off_carries_its_cause(self, ffmpeg_run, attempts, kind, said):
        outcome = ffmpeg_run(attempts, gpu="NVIDIA")
        assert_handed_to_cpu(outcome)
        assert outcome.result.kind == kind
        assert said in str(outcome.result)
        assert not any("remux" in line for line in outcome.warnings)

    @pytest.mark.parametrize(
        ("rc", "stderr", "said"),
        [(STALL_KILLED, STALL_WATCHDOG_LINE, "stopped making progress"), (IO_ERROR, None, "I/O error")],
        ids=["stall", "io-error"],
    )
    def test_a_dv_safe_cpu_run_a_disk_stopped_never_says_remux(self, ffmpeg_run, rc, stderr, said):
        final = (rc, NEARLY_ALL, stderr) if stderr else (rc, NEARLY_ALL)
        outcome = ffmpeg_run([(SELF_EXIT, 0, "Error parsing Dolby Vision RPU"), final], dv5=True)
        assert_failed(outcome, rc)
        assert not any("remux" in line for line in outcome.warnings), outcome.warnings
        assert any(said in line for line in outcome.warnings), outcome.warnings

    @pytest.mark.parametrize(
        ("final", "kind"),
        [
            ((SELF_EXIT, 0), "hwaccel"),
            ((IO_ERROR, 0), "io_error"),
            ((STALL_KILLED, 0, STALL_WATCHDOG_LINE), "stall"),
            ((RAW_SIGSEGV, 0), "signal"),
            ((SELF_EXIT, 0, "No decoder for codec hevc"), "codec"),
        ],
        ids=["filter-chain", "io-error", "stall", "signal", "codec"],
    )
    def test_a_failed_dv_safe_gpu_run_hands_off_with_its_real_cause(self, ffmpeg_run, final, kind):
        outcome = ffmpeg_run([(SELF_EXIT, 0, "Error parsing Dolby Vision RPU"), final], gpu="NVIDIA", dv5=True)

        assert_handed_to_cpu(outcome)
        assert outcome.tiers == ["primary", "dv-safe"]
        assert outcome.result.kind == kind

    def test_a_failed_dv_safe_gpu_run_is_announced_as_the_gpus_decoder_or_filters(self, ffmpeg_run):
        outcome = ffmpeg_run([(SELF_EXIT, 0, "Error parsing Dolby Vision RPU"), (SELF_EXIT, 0)], gpu="NVIDIA", dv5=True)

        announced = gpu_fallback_announcement(outcome.result.kind, "movie.mkv")
        assert "decoder or filters" in announced and "movie.mkv" in announced
        assert "codec" not in announced


class TestUnchangedPaths:
    def test_a_cancel_mid_run_passes_through_after_one_run(self, ffmpeg_run):
        """The dispatcher's half, that nothing is published, is in test_processing_frame_cache.py."""
        runs: list[str] = []

        def factory(**_kwargs):
            def _run(use_skip=False, init_vulkan=False, **kwargs):
                runs.append("run")
                raise CancellationError("Processing cancelled")

            return _run

        with patch("media_preview_generator.processing.generator.record_failure") as record_failure:
            with pytest.raises(CancellationError):
                ffmpeg_run([], runner_factory=factory, keyframe_gap=1.0)

        assert runs == ["run"]
        record_failure.assert_not_called()

    @pytest.mark.parametrize("gpu", ["NVIDIA", None], ids=["gpu", "cpu"])
    def test_skip_frame_retry_still_runs_and_its_complete_result_is_published(self, ffmpeg_run, gpu):
        """A fast keyframe-only pass that fails is retried with full decode on the same worker, as before."""
        outcome = ffmpeg_run([(SELF_EXIT, 12), (0, EXPECTED)], gpu=gpu, keyframe_gap=1.0)

        assert_published(outcome, EXPECTED)
        assert [c["use_skip"] for c in outcome.calls] == [True, False]
        assert _warned(outcome, "Retrying with a full decode"), outcome.warnings

    @pytest.mark.parametrize("gpu", ["NVIDIA", None], ids=["gpu", "cpu"])
    def test_a_stalled_fast_pass_is_not_rerun_with_a_full_decode(self, ffmpeg_run, gpu):
        """The mount is stuck: a rerun would wait out another full stall timeout."""
        outcome = ffmpeg_run([(STALL_KILLED, 0, STALL_WATCHDOG_LINE), (0, EXPECTED)], gpu=gpu, keyframe_gap=1.0)

        assert [c["use_skip"] for c in outcome.calls] == [True]
        if gpu:
            assert_handed_to_cpu(outcome)
        else:
            assert_failed(outcome, STALL_KILLED)

    def test_a_gpu_error_only_the_first_run_printed_still_hands_off(self, ffmpeg_run):
        outcome = ffmpeg_run([(SELF_EXIT, 0, HWACCEL_LINE), (SELF_EXIT, 0)], gpu="NVIDIA", dv5=True)

        assert outcome.tiers == ["primary", "dv-safe"]
        assert_handed_to_cpu(outcome)
        assert outcome.result.kind == "hwaccel"

    def test_gpu_partial_failure_with_unrecognised_error_hands_off_to_cpu(self, ffmpeg_run):
        """Below the ratio the CPU gets its turn even when the error isn't a known GPU one."""
        outcome = ffmpeg_run([(SELF_EXIT, 40, "Error reinitializing filters!")], gpu="NVIDIA")

        assert_handed_to_cpu(outcome)
        assert "GPU run stopped part-way" in str(outcome.result)


@pytest.mark.parametrize("gpu", [None, "NVIDIA"])
@pytest.mark.parametrize("code", [126, 127])
def test_an_ffmpeg_setpriv_could_not_start_is_reported_as_that_and_tried_once(ffmpeg_run, mock_config, gpu, code):
    mock_config.ffmpeg_path = "/opt/ffmpeg"
    starts = []

    def popen(args, **kwargs):
        starts.append(args)
        kwargs["stderr"].write("setpriv: failed to execute /opt/ffmpeg: No such file or directory\n")
        kwargs["stderr"].flush()
        return MagicMock(returncode=code, pid=1, **{"poll.return_value": code})

    with patch("media_preview_generator.processing.ffmpeg_runner.subprocess.Popen", popen):
        with pytest.raises(FfmpegStartError, match="Couldn't start FFmpeg: /opt/ffmpeg: No such file or directory"):
            ffmpeg_run([], gpu=gpu, runner_factory=create_ffmpeg_runner)

    assert len(starts) == 1
