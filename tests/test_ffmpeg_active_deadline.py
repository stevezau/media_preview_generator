"""Chapter attempts stay bounded even while a damaged demuxer prints errors."""

from __future__ import annotations

import signal
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from media_preview_generator.processing import chapters, ffmpeg_exits, ffmpeg_output, ffmpeg_runner

# What a capped run can keep: the tail, the verdict lines besides it, and each of the runner's four marker lines.
_MOST_KEPT_LINES = ffmpeg_runner._CAPPED_KEPT_LINES + ffmpeg_runner._CAPPED_STICKY_LINES + 4
_CHAPTER_LIMITS = dict(
    stderr_limit_bytes=chapters._SEEK_STDERR_LIMIT_BYTES,
    line_limit_chars=chapters._SEEK_LINE_LIMIT_CHARS,
    save_stopped_run_log=True,
)
_PREVIEW_LIMITS = dict(stderr_limit_bytes=None, line_limit_chars=None, save_stopped_run_log=False)
_FROZEN_STATUS = "frame=   10 fps=0.0 q=4.0 size=N/A time=00:01:40.00 bitrate=N/A speed={speed}x\r"


def _assert_bounded(stderr):
    assert len(stderr) <= _MOST_KEPT_LINES
    assert max(map(len, stderr)) <= chapters._SEEK_LINE_LIMIT_CHARS


@pytest.fixture
def managed_process(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=0.0)
    state = SimpleNamespace(
        polls=0,
        paused=False,
        signals=[],
        killed_at=None,
        finished_after=80,
        stderr=None,
        output=lambda: "[matroska,webm] Invalid data found when processing input\n",
        save_log=ffmpeg_output.save_ffmpeg_failure_log,
    )
    process = MagicMock(pid=4242, returncode=None)

    def poll():
        if process.returncode is not None:
            return process.returncode
        state.polls += 1
        clock.now += 0.25
        state.stderr.write(state.output())
        state.stderr.flush()
        if state.polls >= state.finished_after:
            process.returncode = 0
        return process.returncode

    def kill():
        state.killed_at = clock.now
        process.returncode = -9

    def terminate():
        process.returncode = -15

    def send_signal(value):
        state.signals.append(value)
        state.paused = value == signal.SIGSTOP

    def popen(_args, **kwargs):
        state.stderr = kwargs["stderr"]
        return process

    def sleep(seconds):
        clock.now += 10.0 if state.paused else seconds

    process.poll.side_effect = poll
    process.kill.side_effect = kill
    process.terminate.side_effect = terminate
    process.send_signal.side_effect = send_signal
    process.wait.side_effect = lambda **_kwargs: process.returncode
    monkeypatch.setattr(ffmpeg_runner.subprocess, "Popen", popen)
    monkeypatch.setattr(
        ffmpeg_runner,
        "time",
        SimpleNamespace(time=lambda: clock.now, monotonic=lambda: clock.now, time_ns=lambda: 1, sleep=sleep),
    )
    monkeypatch.setattr(ffmpeg_runner, "save_ffmpeg_failure_log", lambda *_args, **_kwargs: None)
    # The fake PID may belong to a real process on this machine.
    monkeypatch.setattr(ffmpeg_runner, "_bytes_read", lambda _pid: None)
    config = SimpleNamespace(
        ffmpeg_path="ffmpeg", ffmpeg_threads=1, thumbnail_quality=4, log_level="INFO", thumbnail_interval=10
    )
    kwargs = dict(
        video_file="/synthetic/damaged.mkv",
        output_folder=str(tmp_path),
        gpu=None,
        gpu_device_path=None,
        config=config,
        progress_callback=None,
        ffmpeg_threads_override=1,
        cancel_check=None,
        pause_check=None,
        path_kind="sdr",
        libplacebo_vf=None,
        base_scale="scale=w=1280:h=-2",
        fps_filter="null",
        hdr10_zscale_chain="",
        frame_args=chapters.ChapterFrameArgs(4000, str(tmp_path / "frame.jpg")),
        **_CHAPTER_LIMITS,
    )
    return clock, state, process, kwargs


def test_noisy_demuxer_is_killed_and_reaped_at_total_active_deadline(managed_process):
    clock, state, process, kwargs = managed_process
    run = ffmpeg_runner.create_ffmpeg_runner(**kwargs, active_timeout_s=2.0)

    code, _elapsed, _speed, stderr = run(use_skip=False)

    assert code == -9
    assert ffmpeg_runner.ACTIVE_TIMEOUT_LINE in stderr
    assert ffmpeg_exits.STALL_WATCHDOG_LINE not in stderr
    assert any("Invalid data" in line for line in stderr)
    assert 2 <= state.killed_at < 3
    assert clock.now < 3
    process.kill.assert_called_once_with()
    process.wait.assert_called_once_with(timeout=5)


def test_long_pause_does_not_consume_active_attempt_budget(managed_process):
    clock, state, process, kwargs = managed_process
    kwargs["pause_check"] = lambda: 2 <= state.polls <= 4
    run = ffmpeg_runner.create_ffmpeg_runner(**kwargs, active_timeout_s=2.0)

    code, _elapsed, _speed, stderr = run(use_skip=False)

    assert code == -9 and ffmpeg_runner.ACTIVE_TIMEOUT_LINE in stderr
    assert state.signals == [signal.SIGSTOP, signal.SIGCONT]
    assert 32 <= clock.now < 34
    assert not state.paused
    process.kill.assert_called_once_with()
    process.wait.assert_called_once_with(timeout=5)


def test_cancellation_preempts_active_deadline_and_reaps_process(managed_process):
    _clock, state, process, kwargs = managed_process
    kwargs["cancel_check"] = lambda: state.polls >= 2
    run = ffmpeg_runner.create_ffmpeg_runner(**kwargs, active_timeout_s=2.0)

    with pytest.raises(ffmpeg_exits.CancellationError):
        run(use_skip=False)

    process.terminate.assert_called_once_with()
    process.wait.assert_called_once_with(timeout=5)
    process.kill.assert_not_called()


def test_success_before_deadline_keeps_normal_result(managed_process):
    _clock, state, process, kwargs = managed_process
    state.finished_after = 3
    run = ffmpeg_runner.create_ffmpeg_runner(**kwargs, active_timeout_s=2.0)

    code, _elapsed, _speed, stderr = run(use_skip=False)

    assert code == 0
    assert ffmpeg_runner.ACTIVE_TIMEOUT_LINE not in stderr
    process.kill.assert_not_called()


def test_callers_without_a_budget_have_no_total_deadline(managed_process):
    clock, _state, process, kwargs = managed_process
    run = ffmpeg_runner.create_ffmpeg_runner(**kwargs)

    code, _elapsed, _speed, stderr = run(use_skip=False)

    assert code == 0 and clock.now > 20
    assert ffmpeg_runner.ACTIVE_TIMEOUT_LINE not in stderr
    process.kill.assert_not_called()


@pytest.mark.parametrize("cancel", [False, True])
def test_uninterruptible_process_returns_explicit_failure_and_defers_reaping(managed_process, monkeypatch, cancel):
    _clock, state, process, kwargs = managed_process
    process.kill.side_effect = None
    process.terminate.side_effect = None
    process.wait.side_effect = subprocess.TimeoutExpired("ffmpeg", 5)
    thread = MagicMock()
    factory = MagicMock(return_value=thread)
    monkeypatch.setattr(ffmpeg_runner, "threading", SimpleNamespace(get_ident=lambda: 1, Thread=factory))
    if cancel:
        kwargs["cancel_check"] = lambda: state.polls >= 2
    run = ffmpeg_runner.create_ffmpeg_runner(**kwargs, active_timeout_s=2.0)

    if cancel:
        with pytest.raises(ffmpeg_exits.CancellationError):
            run(use_skip=False)
        assert [call.kwargs for call in process.wait.call_args_list] == [{"timeout": 5}, {"timeout": 5}]
    else:
        code, _elapsed, _speed, stderr = run(use_skip=False)
        assert code == -signal.SIGKILL
        assert ffmpeg_runner.ACTIVE_TIMEOUT_LINE in stderr
        assert ffmpeg_runner.PROCESS_EXIT_PENDING_LINE in stderr
        process.wait.assert_called_once_with(timeout=5)

    assert process.returncode is None
    factory.assert_called_once_with(target=process.wait, name="ffmpeg-reap-4242", daemon=True)
    thread.start.assert_called_once_with()


def test_chapter_diagnostic_flood_terminates_with_bounded_reads_and_reaping(managed_process, monkeypatch):
    _clock, state, process, kwargs = managed_process
    state.output = lambda: "x" * (chapters._SEEK_STDERR_LIMIT_BYTES + 1)
    sizes = []
    real_open = open

    def tracked_open(path, mode="r", **options):
        handle = real_open(path, mode, **options)
        if mode != "r":
            return handle

        def read(size=-1):
            sizes.append(size)
            assert 0 < size <= ffmpeg_runner._CAPPED_READ_BYTES
            return handle.read(size)

        return SimpleNamespace(read=read, tell=handle.tell, seek=handle.seek, close=handle.close)

    monkeypatch.setattr(ffmpeg_runner, "open", tracked_open, raising=False)
    run = ffmpeg_runner.create_ffmpeg_runner(**kwargs, active_timeout_s=30.0)

    code, _elapsed, _speed, stderr = run(use_skip=False)

    assert code == -9 and ffmpeg_runner.DIAGNOSTIC_LIMIT_LINE in stderr
    assert sizes
    _assert_bounded(stderr)
    process.kill.assert_called_once_with()
    process.wait.assert_called_once_with(timeout=5)


def test_chapter_diagnostic_tail_preserves_earlier_fatal_corruption(managed_process):
    _clock, state, _process, kwargs = managed_process
    fatal = "[matroska,webm] 0x00 at pos 100 invalid as first byte of an EBML number"
    state.output = lambda: (fatal + "\n" if state.polls == 1 else "") + "noise\n" * 600
    state.finished_after = 3
    run = ffmpeg_runner.create_ffmpeg_runner(**kwargs, active_timeout_s=30.0)

    code, _elapsed, _speed, stderr = run(use_skip=False)

    assert code == 0 and fatal in stderr
    _assert_bounded(stderr)
    from media_preview_generator.processing.chapters import ChapterSourceCorruptionError, _check_fatal_extraction

    with pytest.raises(ChapterSourceCorruptionError):
        _check_fatal_extraction(code, stderr, 4000)


def test_controller_stop_saves_bounded_hevc_diagnostics_before_temporary_log_is_removed(managed_process, monkeypatch):
    _clock, state, _process, kwargs = managed_process
    signature = [
        "[hevc @ 0x123] VPS 0 does not exist",
        "[hevc @ 0x123] SPS 0 does not exist.",
        "[hevc @ 0x456] PPS id out of range: 0",
        "[hevc @ 0x456] Skipping invalid undecodable NALU: 20",
    ]
    state.output = lambda: ("\n".join(signature) + "\n" if state.polls == 1 else "") + "noise\n" * 600
    save = MagicMock()
    monkeypatch.setattr(ffmpeg_runner, "save_ffmpeg_failure_log", save)
    run = ffmpeg_runner.create_ffmpeg_runner(**kwargs, active_timeout_s=2.0)

    code, _elapsed, _speed, stderr = run(use_skip=False)

    assert code == -9
    assert all(line in stderr for line in signature)
    assert ffmpeg_runner.ACTIVE_TIMEOUT_LINE in stderr
    _assert_bounded(stderr)
    save.assert_called_once_with(kwargs["video_file"], code, stderr)


def test_pending_process_exit_still_saves_honest_bounded_failure_log(managed_process, monkeypatch, tmp_path):
    _clock, state, process, kwargs = managed_process
    process.kill.side_effect = lambda: None
    process.wait.side_effect = subprocess.TimeoutExpired("ffmpeg", 5)
    monkeypatch.setattr(ffmpeg_runner, "threading", SimpleNamespace(get_ident=lambda: 1, Thread=MagicMock()))
    monkeypatch.setattr(ffmpeg_runner, "save_ffmpeg_failure_log", state.save_log)
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    run = ffmpeg_runner.create_ffmpeg_runner(**kwargs, active_timeout_s=2.0)

    code, _elapsed, _speed, stderr = run(use_skip=False)

    assert code == -signal.SIGKILL and process.returncode is None
    (saved,) = (tmp_path / "logs" / "ffmpeg_failures").glob("*.log")
    text = saved.read_text()
    assert "exit_code: None" in text and "exit_diagnosis: process_exit_pending" in text
    assert ffmpeg_runner.PROCESS_EXIT_PENDING_LINE in text
    assert ffmpeg_runner.ACTIVE_TIMEOUT_LINE in text
    assert saved.stat().st_size < 65536


def test_success_with_large_unread_diagnostics_is_not_accepted(managed_process):
    _clock, state, process, kwargs = managed_process
    state.output = lambda: "unexamined output\n" * 100000
    state.finished_after = 1
    run = ffmpeg_runner.create_ffmpeg_runner(**kwargs, active_timeout_s=30.0)

    code, _elapsed, _speed, stderr = run(use_skip=False)

    assert code == 0 and ffmpeg_runner.DIAGNOSTIC_LIMIT_LINE in stderr
    _assert_bounded(stderr)
    process.kill.assert_not_called()
    from media_preview_generator.processing.chapters import ChapterExtractionStalledError, _check_fatal_extraction

    with pytest.raises(ChapterExtractionStalledError):
        _check_fatal_extraction(code, stderr, 4000)


@pytest.mark.parametrize(
    "chapter_start_ms,stderr,quiet",
    [
        (4000, "[vf#0:0] No filtered frames for output stream, trying to initialize anyway.\n", True),
        (4000, "File ended prematurely\nNo filtered frames for output stream\n", False),
        (4000, "[mjpeg] Error while opening encoder\n", False),
        (None, "[vf#0:0] No filtered frames for output stream, trying to initialize anyway.\n", False),
    ],
)
def test_chapter_seek_past_last_frame_is_not_reported_as_a_crash(
    managed_process, monkeypatch, loguru_caplog, chapter_start_ms, stderr, quiet
):
    _clock, state, process, kwargs = managed_process
    output = kwargs["frame_args"].output
    kwargs["frame_args"] = None if chapter_start_ms is None else chapters.ChapterFrameArgs(chapter_start_ms, output)
    state.output = lambda: ""
    saved = []
    monkeypatch.setattr(ffmpeg_runner, "save_ffmpeg_failure_log", lambda *args, **_kw: saved.append(args))
    first_poll = process.poll.side_effect

    def poll():
        if state.polls == 0:
            state.stderr.write(stderr)
            state.stderr.flush()
            state.finished_after = 1
        code = first_poll()
        if code == 0:
            process.returncode = 234
        return process.returncode

    process.poll.side_effect = poll
    run = ffmpeg_runner.create_ffmpeg_runner(**kwargs)

    code, _elapsed, _speed, _stderr = run(use_skip=False)

    assert code == 234
    said = [r for r in loguru_caplog.records if "FFmpeg failed while extracting frames" in r.getMessage()]
    if quiet:
        assert not said and not saved
        assert any("No video frame at 4.000s" in r.getMessage() for r in loguru_caplog.records)
    else:
        assert said and saved


@pytest.fixture
def short_stall(managed_process, monkeypatch):
    """A preview run (no chapter limits) with a 5 s stall limit on the fake clock."""
    clock, state, process, kwargs = managed_process
    monkeypatch.setattr(ffmpeg_runner, "FFMPEG_STALL_TIMEOUT_SEC", 5)
    kwargs.update(_PREVIEW_LIMITS, frame_args=None)
    state.finished_after = 100  # 25 s of polls: several stall limits
    return clock, state, process, kwargs


def test_status_lines_that_stand_still_are_no_progress(short_stall):
    """A hung read leaves FFmpeg printing the same frame= and time= twice a second."""
    clock, state, process, kwargs = short_stall
    state.output = lambda: _FROZEN_STATUS.format(speed=1 / state.polls)

    code, _elapsed, _speed, stderr = ffmpeg_runner.create_ffmpeg_runner(**kwargs)(use_skip=False)

    assert code == -9 and ffmpeg_exits.STALL_WATCHDOG_LINE in stderr
    assert 5 < clock.now < 7
    process.kill.assert_called_once_with()


@pytest.mark.parametrize(
    "line",
    [
        "frame={n:5d} fps=1 time=00:00:10.00 speed=1x\r",
        "frame=    0 fps=0 time=00:00:{n:02d}.00 speed=1x\r",
    ],
    ids=["frame-advances", "time-advances"],
)
def test_status_lines_that_advance_are_progress(short_stall, line):
    _clock, state, process, kwargs = short_stall
    state.output = lambda: line.format(n=state.polls % 60)

    code, _elapsed, _speed, _stderr = ffmpeg_runner.create_ffmpeg_runner(**kwargs)(use_skip=False)

    assert code == 0
    process.kill.assert_not_called()


@pytest.mark.parametrize(("per_poll", "stalls"), [(1024 * 1024, False), (1000, True)], ids=["video", "trickle"])
def test_bytes_read_are_progress_between_two_thumbnails(short_stall, monkeypatch, per_poll, stalls):
    _clock, state, process, kwargs = short_stall
    state.output = lambda: _FROZEN_STATUS.format(speed=1)
    monkeypatch.setattr(ffmpeg_runner, "_bytes_read", lambda pid: state.polls * per_poll)

    code, _elapsed, _speed, _stderr = ffmpeg_runner.create_ffmpeg_runner(**kwargs)(use_skip=False)

    assert (code, process.kill.called) == ((-9, True) if stalls else (0, False))


def test_bytes_read_comes_from_proc_and_is_unknown_without_it(monkeypatch):
    with monkeypatch.context() as proc:
        proc.setattr(ffmpeg_runner.Path, "read_bytes", lambda self: b"rchar: 4096\nwchar: 7\n")
        assert ffmpeg_runner._bytes_read(1) == 4096
    assert ffmpeg_runner._bytes_read(-1) is None


@pytest.mark.parametrize("cancel", [False, True], ids=["stall", "cancel"])
def test_a_preview_run_never_waits_without_limit_for_a_process_that_cannot_exit(short_stall, monkeypatch, cancel):
    _clock, state, process, kwargs = short_stall
    state.output = lambda: ""
    process.kill.side_effect = None
    process.terminate.side_effect = None
    process.wait.side_effect = subprocess.TimeoutExpired("ffmpeg", 5)
    factory = MagicMock()
    monkeypatch.setattr(ffmpeg_runner, "threading", SimpleNamespace(get_ident=lambda: 1, Thread=factory))
    if cancel:
        kwargs["cancel_check"] = lambda: state.polls >= 2
    run = ffmpeg_runner.create_ffmpeg_runner(**kwargs)

    if cancel:
        with pytest.raises(ffmpeg_exits.CancellationError):
            run(use_skip=False)
    else:
        code, _elapsed, _speed, stderr = run(use_skip=False)
        assert code == -signal.SIGKILL and ffmpeg_runner.PROCESS_EXIT_PENDING_LINE in stderr
    assert all(call.kwargs == {"timeout": 5} for call in process.wait.call_args_list)
    factory.assert_called_once_with(target=process.wait, name="ffmpeg-reap-4242", daemon=True)


def test_a_gpu_that_cannot_decode_does_not_wait_without_limit_either(short_stall, monkeypatch):
    _clock, state, process, kwargs = short_stall
    kwargs.update(gpu="NVIDIA", gpu_device_path="cuda:0")
    state.output = lambda: f"[av1 @ 0x1] {ffmpeg_exits.GPU_CANT_DECODE_VERDICT} AV1 decoding.\n"
    process.kill.side_effect = None
    process.terminate.side_effect = None
    process.wait.side_effect = subprocess.TimeoutExpired("ffmpeg", 5)
    monkeypatch.setattr(ffmpeg_runner, "threading", SimpleNamespace(get_ident=lambda: 1, Thread=MagicMock()))

    code, _elapsed, _speed, stderr = ffmpeg_runner.create_ffmpeg_runner(**kwargs)(use_skip=False)

    assert code == -signal.SIGKILL
    assert stderr[-1] == ffmpeg_exits.GPU_CANT_DECODE_LINE
    assert ffmpeg_runner.PROCESS_EXIT_PENDING_LINE in stderr
    assert all(call.kwargs == {"timeout": 5} for call in process.wait.call_args_list)


def test_ffmpeg_gets_no_stdin(managed_process, monkeypatch):
    _clock, state, process, kwargs = managed_process
    state.finished_after = 1
    seen = {}

    def popen(_args, **options):
        seen.update(options)
        state.stderr = options["stderr"]
        return process

    monkeypatch.setattr(ffmpeg_runner.subprocess, "Popen", popen)

    ffmpeg_runner.create_ffmpeg_runner(**kwargs)(use_skip=False)

    assert seen["stdin"] == subprocess.DEVNULL


@pytest.mark.parametrize(("gpu", "device"), [(None, None), ("NVIDIA", "cuda:0")], ids=["cpu", "gpu"])
def test_a_stall_warning_says_what_happened_and_leaves_the_outcome_to_the_caller(
    short_stall, loguru_caplog, gpu, device
):
    _clock, state, _process, kwargs = short_stall
    kwargs.update(gpu=gpu, gpu_device_path=device)
    state.output = lambda: ""

    ffmpeg_runner.create_ffmpeg_runner(**kwargs)(use_skip=False)

    (said,) = [r.getMessage() for r in loguru_caplog.records if "stopped making progress" in r.getMessage()]
    assert "was stopped" in said and "disk or network share" in said
    assert "marked failed" not in said
    assert ("turn hardware acceleration off" in said) is (gpu is not None)


def test_a_refused_write_names_the_folder_the_caller_describes(managed_process, loguru_caplog):
    _clock, state, process, kwargs = managed_process
    kwargs["output_folder_info"] = ffmpeg_runner.OutputFolder(
        "the Plex config folder", lost="This chapter has no new image."
    )
    state.finished_after = 1
    state.output = lambda: "[out#0/image2 @ 0x1] Task finished with error code: -28 (No space left on device)\n"
    first_poll = process.poll.side_effect

    def poll():
        if first_poll() == 0:
            process.returncode = 228
        return process.returncode

    process.poll.side_effect = poll

    ffmpeg_runner.create_ffmpeg_runner(**kwargs)(use_skip=False)

    (said,) = [r.getMessage() for r in loguru_caplog.records if "couldn't write thumbnails" in r.getMessage()]
    assert "to the Plex config folder " in said and "This chapter has no new image. Free up space there." in said
    assert "temp folder" not in said
