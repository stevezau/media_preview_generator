# ruff: noqa: F811
"""File checks: decoding, the verdict, the stored results, the job's stages, the API and the node step."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from media_preview_generator.integrity import check as check_module
from media_preview_generator.integrity import decode, job, nvdec
from media_preview_generator.integrity.check import ERRORS, FEW_ERRORS, PLAYS, check_file, classify_video
from media_preview_generator.integrity.scan import DAMAGED, OK, READ_ERROR, SUSPECT, TRUNCATED, FileChanged, scan_file
from media_preview_generator.integrity.store import IntegrityStore
from media_preview_generator.job_kinds import CPU_ONLY_KINDS, JOB_KIND_INTEGRITY
from media_preview_generator.nodes import protocol, remote_ops
from media_preview_generator.nodes.executor import NodeTaskError
from media_preview_generator.nodes.server import ops
from media_preview_generator.processing.types import ProcessableItem
from media_preview_generator.web.routes import api_integrity
from media_preview_generator.web.scheduler import normalize_schedule_config
from tests.markers.conftest import api_headers, app, client  # noqa: F401 - fixtures


def _decoded(**over) -> dict:
    return {
        "errors": 0,
        "driver_errors": 0,
        "io_errors": 0,
        "first_error_s": None,
        "last_error_s": None,
        "lines": [],
        "last_line": "",
        "seconds": 2400.0,
        "returncode": 0,
        **over,
    }


def _detail(path, state=OK, **over) -> dict:
    info = os.stat(path)
    return {
        "state": state,
        "reason": "" if state == OK else "why",
        "size": info.st_size,
        "mtime_ns": info.st_mtime_ns,
        "duration": 2400.0,
        "runs": [],
        "errors": [],
        **over,
    }


@pytest.fixture
def video(tmp_path):
    path = tmp_path / "Film.mkv"
    path.write_bytes(os.urandom(4096))
    return str(path)


@pytest.fixture
def config_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path / "config"))
    (tmp_path / "config").mkdir()
    monkeypatch.setattr(job, "write_line", lambda *args, **kwargs: None)
    return tmp_path / "config"


# --- decoding ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "damage"),
    [
        ("[dec:h264 @ 0x1] [warning] corrupt decoded frame", True),
        ("[h264 @ 0x1] [error] error while decoding MB 1 2, bytestream 3", True),
        ("[hevc @ 0x1] [error] Could not find ref with POC 3", True),
        ("[matroska,webm @ 0x1] [warning] Could not find codec parameters for stream 4", False),
        ("[null @ 0x1] [error] Application provided invalid, non monotonically increasing dts to muxer", False),
        ("[nvdec] [error] damaged frame 12", True),
        ("[nvdec] [info] av1", False),
        ("[in#0 @ 0x56] [error] Referenced QT chapter track not found", False),
        ("[vacheck] the driver failed: 0x1", False),
        ("[null @ 0x1] [error] frame=  123", False),
        ("  File nvdec.py, line 3, in main", False),
        ("[hevc @ 0x1] [error] hardware accelerator failed to decode picture", True),
        ("[hevc @ 0x1] [warning] vt decoder cb: output image buffer is null: -17694, reconfig 0", False),
        ("[mpeg4 @ 0x1] [error] No support for codec mpeg4 profile 15.", False),
        ("[mpeg4 @ 0x1] [error] Failed setup for format vaapi: hwaccel initialisation returned error.", False),
        ("[truehd @ 0x1] [error] quant_step_size larger than huff_lsbs", False),
        ("[truehd @ 0x1] [error] substream 0 length mismatch", True),
        (
            "[dec:truehd @ 0x1] [error] Error submitting packet to decoder: Invalid data found when processing input",
            True,
        ),
    ],
)
def test_which_log_lines_mean_damage(line, damage):
    assert decode.is_damage(line) is damage


@pytest.mark.parametrize(
    ("line", "share"),
    [
        ("[in#0/matroska,webm @ 0x1] [error] Read error at pos. 3914329542 (0xe94fedc6)", True),
        ("[in#0 @ 0x1] [error] Error during demuxing: Input/output error", True),
        ("[in#0 @ 0x1] [error] Error during demuxing: Operation timed out", True),
        ("[hevc @ 0x1] [error] Could not find ref with POC 44495", False),
    ],
)
def test_a_share_that_fails_mid_read_is_told_apart(line, share):
    watch = decode._Watch(None)
    watch.read_errors(io.BytesIO(line.encode() + b"\n"))

    assert (watch.errors, watch.io_errors) == (1, int(share))


@pytest.mark.parametrize(("cores", "threads"), [(None, 2), (4, 2), (12, 4), (32, 8)])
def test_a_cpu_decode_leaves_cores_to_the_rest(monkeypatch, cores, threads):
    monkeypatch.setattr(decode.os, "cpu_count", lambda: cores)
    args = decode.command("ffmpeg", "/film.mkv")
    assert args[args.index("-threads") + 1] == str(threads)
    assert args.index("-threads") < args.index("-i")
    assert "-threads" not in decode.command("ffmpeg", "/film.mkv", ("-hwaccel", "vaapi"))


def test_a_cpu_decode_hides_no_repeated_line():
    args = decode.command("/ffmpeg", "/media/Film.mkv")

    assert args[0] == "/ffmpeg"
    assert args[args.index("-i") + 1] == "/media/Film.mkv"
    assert args[args.index("-v") + 1] == "repeat+level+warning"
    assert "-hwaccel" not in args


@pytest.mark.parametrize("hwaccel", [(), ("-hwaccel", "vaapi", "-hwaccel_output_format", "vaapi")])
def test_audio_goes_to_its_own_output_so_video_frames_never_wait_for_it(hwaccel):
    args = decode.command("ffmpeg", "/film.mkv", hwaccel)

    outputs = [i for i, arg in enumerate(args) if arg == "null"]
    assert len(outputs) == 2
    video, audio = args[args.index("-i") : outputs[0]], args[outputs[0] : outputs[1]]
    assert ("-map", "0:V:0?") == tuple(video[video.index("-map") : video.index("-map") + 2])
    assert "0:a?" not in video
    assert "0:a?" in audio
    assert args[-3:] == ["-f", "null", "-"]


def _fake_ffmpeg(monkeypatch, script: str) -> None:
    monkeypatch.setattr(decode, "command", lambda *args: [sys.executable, "-c", script])
    monkeypatch.setattr(decode, "niced", lambda args, *rest, **kwargs: args)
    monkeypatch.setattr(decode, "POLL_S", 0.02)


def test_decode_counts_the_errors_and_when_they_came(monkeypatch):
    _fake_ffmpeg(
        monkeypatch,
        "import sys,time\n"
        "print('out_time_us=61000000', flush=True); time.sleep(0.3)\n"
        "print('[h264 @ 0x1] [error] bad', file=sys.stderr, flush=True)\n"
        "print('[mkv @ 0x1] [warning] odd', file=sys.stderr, flush=True); time.sleep(0.3)\n"
        "print('out_time_us=125000000', flush=True)\n",
    )
    result = decode.decode_file("/ffmpeg", "/media/Film.mkv")

    assert (result["errors"], result["first_error_s"], result["last_error_s"]) == (1, 61.0, 61.0)
    assert (result["seconds"], result["returncode"]) == (125.0, 0)


def test_a_cancelled_decode_stops(monkeypatch):
    _fake_ffmpeg(monkeypatch, "import time; time.sleep(30)")

    with pytest.raises(decode.DecodeCancelled):
        decode.decode_file("/ffmpeg", "/media/Film.mkv", cancel_check=lambda: True)


@pytest.mark.parametrize(
    ("gpu", "device", "lib", "kind"),
    [
        ("NVIDIA", "cuda:1", False, "nvdec"),
        ("INTEL", "/dev/dri/renderD128", True, "vaapi"),
        ("INTEL", "/dev/dri/renderD128", False, None),
        ("AMD", "/dev/dri/renderD128", True, None),
        ("APPLE", "videotoolbox", False, "videotoolbox"),
        (None, None, True, None),
    ],
)
def test_which_gpus_can_check_a_file(tmp_path, monkeypatch, gpu, device, lib, kind):
    library = tmp_path / "vacheck.so"
    if lib:
        library.touch()
    monkeypatch.setattr(decode, "VACHECK", str(library))
    found = decode.gpu_command("/ffmpeg", "/m/Film.mkv", gpu, device)

    if kind is None:
        assert found is None
    elif kind == "nvdec":
        assert found[0][-3:] == ["/ffmpeg", "/m/Film.mkv", "1"]
        assert found[1] is None
    elif kind == "videotoolbox":
        assert found[0][found[0].index("-hwaccel") + 1] == "videotoolbox"
        assert found[0][found[0].index("-hwaccel_output_format") + 1] == "videotoolbox_vld"
        assert found[1] is None
    else:
        assert found[0][found[0].index("-hwaccel_device") + 1] == device
        # Frames that came back to memory would keep a CPU core busy copying them.
        assert found[0][found[0].index("-hwaccel_output_format") + 1] == "vaapi"
        assert found[1]["LD_PRELOAD"] == str(library)


def _runs(monkeypatch, *results) -> list[list[str]]:
    started: list[list[str]] = []
    left = list(results)
    monkeypatch.setattr(decode, "_run", lambda args, *rest: started.append(args) or dict(left.pop(0)))
    monkeypatch.setattr(decode, "gpu_command", lambda *args: (["gpu"], None) if args[2] else None)
    monkeypatch.setattr(decode, "_video_codec", lambda *args: "hevc")
    return started


@pytest.mark.parametrize(
    ("gpu", "codec", "device"),
    [
        ("INTEL", "hevc", "intel"),
        ("INTEL", "h264", "intel"),
        ("INTEL", "av1", "cpu"),
        ("INTEL", "", "cpu"),
        ("APPLE", "hevc", "apple"),
        ("APPLE", "av1", "cpu"),
        ("NVIDIA", "av1", "nvidia"),
    ],
)
def test_a_gpu_gets_only_the_codecs_it_checks(monkeypatch, gpu, codec, device):
    started = _runs(monkeypatch, _decoded())
    asked: list[str] = []
    monkeypatch.setattr(decode, "_video_codec", lambda ffmpeg, path: asked.append(path) or codec)

    result = decode.decode_file("/ffmpeg", "/m/Film.mkv", gpu=gpu, gpu_device_path="/dev/dri/renderD128")

    assert (result["device"], started[0] == ["gpu"]) == (device, device != "cpu")
    # The NVIDIA helper reads the codec itself, so the file isn't opened twice for it.
    assert asked == ([] if gpu == "NVIDIA" else ["/m/Film.mkv"])


def test_the_codec_comes_from_ffmpegs_listing(monkeypatch):
    listing = "  Stream #0:0(eng): Video: av1 (libdav1d) (Main), yuv420p10le, 3840x1600\n"
    calls: list[list[str]] = []

    def run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 1, None, listing.encode())

    monkeypatch.setattr(decode.subprocess, "run", run)

    assert decode._video_codec("/ffmpeg", "/m/Film.mkv") == "av1"
    assert calls == [["/ffmpeg", "-nostdin", "-hide_banner", "-i", "/m/Film.mkv"]]


def test_a_codec_ffmpeg_cant_read_is_none(monkeypatch):
    def run(args, **kwargs):
        raise subprocess.TimeoutExpired(args, 120)

    monkeypatch.setattr(decode.subprocess, "run", run)

    assert decode._video_codec("/ffmpeg", "/m/Film.mkv") == ""


def test_a_finished_gpu_decode_is_the_result(monkeypatch):
    started = _runs(monkeypatch, _decoded(errors=3))
    result = decode.decode_file("/ffmpeg", "/m/Film.mkv", gpu="NVIDIA", gpu_device_path="cuda:0")

    assert (result["errors"], result["device"], len(started)) == (3, "nvidia", 1)


@pytest.mark.parametrize(
    ("on_gpu", "by_driver", "on_cpu", "errors"),
    [(5, 5, 2, 5), (1, 1, 400, 400), (4, 0, 0, 0)],
    ids=["the driver saw more", "the CPU saw more", "the GPU only failed to start"],
)
def test_a_gpu_that_gives_up_leaves_the_file_to_the_cpu(monkeypatch, on_gpu, by_driver, on_cpu, errors):
    _runs(monkeypatch, _decoded(errors=on_gpu, driver_errors=by_driver, returncode=3), _decoded(errors=on_cpu))
    result = decode.decode_file("/ffmpeg", "/m/Film.mkv", gpu="INTEL", gpu_device_path="/dev/dri/renderD128")

    assert (result["errors"], result["returncode"], result["device"]) == (errors, 0, "cpu")


@pytest.mark.parametrize("seconds", [900.0, 0.0])
def test_frames_an_apple_gpu_refused_count_only_where_the_cpu_finds_damage(monkeypatch, seconds):
    gave_up = _decoded(errors=300, driver_errors=300, returncode=69, seconds=seconds)
    _runs(monkeypatch, gave_up, _decoded(), _decoded(driver_errors=300, returncode=69))

    result = decode.decode_file("/ffmpeg", "/m/Film.mkv", gpu="APPLE", gpu_device_path="videotoolbox")

    # Refusing a whole file it can't play says nothing; refusing some frames is a notice for hardware players.
    assert (result["errors"], "gpu_only" in result) == (0, bool(seconds))


@pytest.mark.parametrize("seen", [0, 7])
def test_a_gpu_that_hangs_leaves_the_file_to_the_cpu(monkeypatch, seen):
    def run(args, *rest):
        if args == ["gpu"]:
            raise decode.DecodeStalled("stopped", _decoded(errors=seen, driver_errors=seen))
        return _decoded()

    _runs(monkeypatch)
    monkeypatch.setattr(decode, "_run", run)

    result = decode.decode_file("/ffmpeg", "/m/Film.mkv", gpu="INTEL", gpu_device_path="/dev/dri/x")

    # The CPU found nothing, so what the GPU reported before it stopped were frames it decoded wrong.
    assert (result["device"], result["errors"], "gpu_only" in result) == ("cpu", 0, bool(seen))


def test_ffmpeg_stopped_with_the_container_is_not_blamed_on_the_file(monkeypatch):
    _runs(monkeypatch, _decoded(returncode=255))

    with pytest.raises(decode.DecodeError):
        decode.decode_file("/ffmpeg", "/m/Film.mkv")


def test_a_share_that_drops_for_a_moment_is_not_damage(monkeypatch, video):
    _runs(monkeypatch, _decoded(errors=1, io_errors=1), _decoded())

    assert decode.decode_file("/ffmpeg", video)["errors"] == 0


def test_a_share_that_stays_down_is_not_damage(monkeypatch, tmp_path):
    _runs(monkeypatch, _decoded(errors=1, io_errors=1))

    with pytest.raises(decode.DecodeError):
        decode.decode_file("/ffmpeg", str(tmp_path / "gone.mkv"))


def test_a_share_that_keeps_failing_mid_read_is_not_damage(monkeypatch, video):
    # The file opens and its ends read fine, but every decode loses the share part way through.
    _runs(monkeypatch, _decoded(errors=6, io_errors=1, seconds=12.0), _decoded(errors=6, io_errors=1, seconds=9.0))

    with pytest.raises(decode.DecodeError, match="share"):
        decode.decode_file("/ffmpeg", video)


def test_a_file_that_fails_at_the_same_place_twice_is_cut(monkeypatch, video):
    # A cut WMV or FLV: the read can't measure the container, and the demuxer calls the short read an I/O error.
    cut = _decoded(errors=2, io_errors=1, seconds=1250.0, returncode=1)
    _runs(monkeypatch, cut, dict(cut))

    result = decode.decode_file("/ffmpeg", video)

    assert (result["errors"], result["seconds"]) == (2, 1250.0)


def test_a_share_that_stays_down_stops_both_tries_at_the_same_place_and_is_not_damage(monkeypatch, video):
    down = _decoded(errors=1, io_errors=1, share_errors=1, seconds=0.0, returncode=1)
    _runs(monkeypatch, down, dict(down))

    with pytest.raises(decode.DecodeError, match="share"):
        decode.decode_file("/ffmpeg", video)


def test_a_share_line_is_counted_apart_from_a_bare_io_error():
    watch = decode._Watch(None)
    watch.read_errors(io.BytesIO(b"[in#0 @ 0x1] [error] Error during demuxing: Stale file handle\n"))
    watch.read_errors(io.BytesIO(b"[asf @ 0x1] [error] Error during demuxing: Input/output error\n"))

    assert (watch.io_errors, watch.share_errors) == (2, 1)


@pytest.mark.parametrize("gpu", ["APPLE", "INTEL"])
def test_what_a_gpu_reported_on_data_the_share_garbled_does_not_stand(monkeypatch, video, gpu):
    garbled = _decoded(errors=900, driver_errors=300, io_errors=1, lines=["[h264 @ 0x1] [error] mmco"])
    _runs(monkeypatch, garbled, _decoded())

    result = decode.decode_file("/ffmpeg", video, gpu=gpu, gpu_device_path="/dev/dri/renderD128")

    assert (result["errors"], result["driver_errors"], result["lines"], "gpu_only" in result) == (0, 0, [], False)


_GPU_LINES = ["[nvdec] [error] damaged frame 9"]


@pytest.mark.parametrize(
    ("on_gpu", "on_cpu", "errors", "lines", "gpu_only"),
    [
        (3, 0, 0, [], True),
        (3, 2, 3, _GPU_LINES, False),
        (3, 9, 9, [], False),
        # The GPU's FFmpeg saw 37 errors besides the driver's 3; the CPU sees the same 37 and nothing for the 3.
        (40, 37, 37, [], True),
        (40, 38, 40, _GPU_LINES, False),
    ],
    ids=["sound", "confirmed, GPU counted more", "confirmed, CPU counted more", "only the same", "one more"],
)
def test_what_a_gpu_driver_reports_is_decoded_again_on_the_cpu(monkeypatch, on_gpu, on_cpu, errors, lines, gpu_only):
    gpu = _decoded(errors=on_gpu, driver_errors=3, first_error_s=3255.0, last_error_s=3255.0, lines=_GPU_LINES)
    again = _decoded(driver_errors=3, last_error_s=120.0)
    started = _runs(monkeypatch, gpu, _decoded(errors=on_cpu, first_error_s=60.0, last_error_s=60.0), again)

    result = decode.decode_file("/ffmpeg", "/m/Film.mkv", gpu="NVIDIA", gpu_device_path="cuda:0")

    # Only a report the CPU doesn't confirm is decoded a third time, on the GPU again.
    runs = 3 if gpu_only else 2
    assert (result["errors"], result["lines"], result["device"], len(started)) == (errors, lines, "cpu", runs)
    if lines:
        assert (result["first_error_s"], result["last_error_s"]) == (3255.0, 3255.0)
    expected = {"frames": 3, "first_s": 3255.0, "last_s": 3255.0, "gpu": "nvidia"} if gpu_only else None
    assert result.get("gpu_only") == expected


_ONLY_GPU = _decoded(errors=3, driver_errors=3, first_error_s=3255.0, last_error_s=3262.0)


def test_a_gpu_report_is_checked_again_on_the_gpu_around_where_it_was(monkeypatch):
    started = _runs(monkeypatch, _ONLY_GPU, _decoded(), _decoded(driver_errors=3, last_error_s=125.0))

    result = decode.decode_file("/ffmpeg", "/m/Film.mkv", gpu="NVIDIA", gpu_device_path="cuda:0")

    # From two minutes before to five after: an error's time can be a minute late on a fast decode.
    assert started[2] == ["gpu", "3135", "427"]
    assert result["gpu_only"] == {"frames": 3, "first_s": 3255.0, "last_s": 3262.0, "gpu": "nvidia"}


def test_a_gpu_report_that_does_not_come_back_is_not_a_notice(monkeypatch):
    # Some drivers report a frame on one run and not on the next: noise of the driver, not of the file.
    _runs(monkeypatch, _ONLY_GPU, _decoded(), _decoded(seconds=67.0))

    result = decode.decode_file("/ffmpeg", "/m/Film.mkv", gpu="INTEL", gpu_device_path="/dev/dri/renderD128")

    assert (result["errors"], "gpu_only" in result) == (0, False)


@pytest.mark.parametrize(
    "again",
    [_decoded(returncode=1), _decoded(seconds=0.0), _decoded(io_errors=1), "stalled"],
    ids=["failed", "played nothing", "share", "stalled"],
)
def test_a_gpu_check_again_that_tells_nothing_keeps_the_notice(monkeypatch, again):
    def run(args, *rest):
        if again == "stalled" and len(started) == 3:
            raise decode.DecodeStalled("stopped", _decoded())
        return dict(left.pop(0))

    started = _runs(monkeypatch)
    left = [_ONLY_GPU, _decoded(), again]
    monkeypatch.setattr(decode, "_run", lambda args, *rest: started.append(args) or run(args, *rest))

    result = decode.decode_file("/ffmpeg", "/m/Film.mkv", gpu="NVIDIA", gpu_device_path="cuda:0")

    assert result["gpu_only"]["frames"] == 3


def test_a_report_near_the_start_is_checked_again_from_the_start(monkeypatch):
    early = _decoded(errors=1, driver_errors=1, first_error_s=12.0, last_error_s=12.0)
    started = _runs(monkeypatch, early, _decoded(), _decoded(driver_errors=1))

    decode.decode_file("/ffmpeg", "/m/Film.mkv", gpu="NVIDIA", gpu_device_path="cuda:0")

    assert started[2] == ["gpu", "0", "312"]


def test_reports_right_after_the_seek_are_not_the_frames_reported_before(monkeypatch):
    # A seek lands on a keyframe whose next frames may lack their references; the frames reported first are minutes on.
    _runs(monkeypatch, _ONLY_GPU, _decoded(), _decoded(driver_errors=2, first_error_s=1.0, last_error_s=4.0))

    result = decode.decode_file("/ffmpeg", "/m/Film.mkv", gpu="NVIDIA", gpu_device_path="cuda:0")

    assert "gpu_only" not in result


def test_a_gpu_that_hung_is_not_run_again(monkeypatch):
    def run(args, *rest):
        if args == ["gpu"]:
            raise decode.DecodeStalled("stopped", _ONLY_GPU)
        return _decoded()

    started = _runs(monkeypatch)
    monkeypatch.setattr(decode, "_run", lambda args, *rest: started.append(args) or run(args, *rest))

    result = decode.decode_file("/ffmpeg", "/m/Film.mkv", gpu="NVIDIA", gpu_device_path="cuda:0")

    assert (len(started), result["gpu_only"]["frames"]) == (2, 3)


def test_the_gpu_check_again_runs_like_the_first_without_moving_the_progress(monkeypatch):
    calls: list[tuple] = []
    left = [_ONLY_GPU, _decoded(), _decoded(driver_errors=3, last_error_s=125.0)]
    _runs(monkeypatch)
    monkeypatch.setattr(decode, "gpu_command", lambda *args: (["gpu"], {"LD_PRELOAD": "/vacheck.so"}))
    monkeypatch.setattr(decode, "_run", lambda *args: calls.append(args) or dict(left.pop(0)))
    cancel, progress, start = (lambda: False), (lambda s: None), (lambda pid: None)

    decode.decode_file(
        "/ffmpeg",
        "/m/Film.mkv",
        gpu="INTEL",
        gpu_device_path="/dev/dri/renderD128",
        cancel_check=cancel,
        on_progress=progress,
        nice_level=7,
        on_start=start,
    )

    args, env, path, _freeze, cancel_check, on_progress, nice_level, on_start = calls[2]
    assert (env, path, cancel_check, on_progress, nice_level, on_start) == (
        {"LD_PRELOAD": "/vacheck.so"},
        "/m/Film.mkv",
        cancel,
        None,
        7,
        start,
    )


def test_a_cancel_during_the_gpu_check_again_stops_the_check(monkeypatch):
    def run(args, *rest):
        if len(started) == 3:
            raise decode.DecodeCancelled("cancelled")
        return dict(left.pop(0))

    started = _runs(monkeypatch)
    left = [_ONLY_GPU, _decoded()]
    monkeypatch.setattr(decode, "_run", lambda args, *rest: started.append(args) or run(args, *rest))

    with pytest.raises(decode.DecodeCancelled):
        decode.decode_file("/ffmpeg", "/m/Film.mkv", gpu="NVIDIA", gpu_device_path="cuda:0")


def test_the_nvidia_helper_gets_its_window_as_its_last_two_arguments():
    found = decode.gpu_command("/ffmpeg", "/m/Film.mkv", "NVIDIA", "cuda:1")
    assert found is not None

    # The helper's own interpreter takes "-I", which is not FFmpeg's "-i".
    assert decode.windowed(found[0], 3135.0, 427.5)[-5:] == ["/ffmpeg", "/m/Film.mkv", "1", "3135", "427.5"]


def test_a_window_goes_before_the_input_of_an_ffmpeg_command():
    args = decode.windowed(decode.command("/ffmpeg", "/m/Film.mkv"), 3225.0, 67.0)

    at = args.index("-i")
    assert args[at - 4 : at + 2] == ["-ss", "3225", "-t", "67", "-i", "/m/Film.mkv"]


def test_the_nvidia_helper_reads_only_the_window_it_is_given():
    args = nvdec.split_command("/ffmpeg", "/m/Film.mkv", "hevc", ("3225", "67"))

    at = args.index("-i")
    assert args[at - 4 : at + 2] == ["-ss", "3225", "-t", "67", "-i", "/m/Film.mkv"]
    assert "-ss" not in nvdec.split_command("/ffmpeg", "/m/Film.mkv", "hevc")


def test_a_gpu_that_played_nothing_leaves_no_notice(monkeypatch):
    _runs(monkeypatch, _decoded(errors=3, driver_errors=3, seconds=0.0), _decoded())

    result = decode.decode_file("/ffmpeg", "/m/Film.mkv", gpu="NVIDIA", gpu_device_path="cuda:0")

    assert (result["errors"], "gpu_only" in result) == (0, False)


@pytest.mark.parametrize(
    "start", [_decoded(errors=6, io_errors=1), _decoded(errors=6, returncode=255)], ids=["share", "stopped"]
)
def test_a_start_decode_that_went_wrong_keeps_the_errors(monkeypatch, start):
    _runs(monkeypatch, _decoded(errors=6, first_error_s=0.0, last_error_s=0.0), start)

    assert decode.decode_file("/ffmpeg", "/m/Film.mkv")["errors"] == 6


def test_start_errors_on_the_cpu_leave_the_gpu_notice(monkeypatch):
    gpu = _decoded(errors=2, driver_errors=2, first_error_s=3255.0, last_error_s=3255.0)
    cpu = _decoded(errors=4, first_error_s=0.0, last_error_s=0.0)
    started = _runs(monkeypatch, gpu, cpu, _decoded(errors=4), _decoded(driver_errors=2, last_error_s=120.0))

    result = decode.decode_file("/ffmpeg", "/m/Film.mkv", gpu="NVIDIA", gpu_device_path="cuda:0")

    assert (result["errors"], result["gpu_only"]["frames"], len(started)) == (0, 2, 4)


def test_start_errors_on_the_gpu_are_checked_too(monkeypatch):
    started = _runs(monkeypatch, _decoded(errors=4, first_error_s=0.0, last_error_s=0.0), _decoded(errors=4))

    result = decode.decode_file("/ffmpeg", "/m/Film.mkv", gpu="NVIDIA", gpu_device_path="cuda:0")

    assert (result["errors"], result["device"], len(started)) == (0, "nvidia", 2)


@pytest.mark.parametrize(
    ("errors", "last", "in_start", "kept", "runs"),
    [
        (6, 0.0, 6, 0, 2),
        (6, 0.0, 2, 6, 2),
        (19, 2.9, 19, 0, 2),
        (20, 0.0, 20, 20, 1),
        (6, 3.0, 6, 6, 1),
    ],
    ids=["all at the start", "most later", "19 just in", "20 is too many", "too late"],
)
def test_errors_at_the_start_of_a_stream_are_confirmed_alone(monkeypatch, errors, last, in_start, kept, runs):
    # An error's time is only the last second FFmpeg reported, so "0:00" can be minutes in on a fast decode.
    started = _runs(
        monkeypatch, _decoded(errors=errors, first_error_s=0.0, last_error_s=last), _decoded(errors=in_start)
    )

    result = decode.decode_file("/ffmpeg", "/m/Film.mkv")

    assert (result["errors"], len(started)) == (kept, runs)
    if runs == 2:
        assert started[1][started[1].index("-t") + 1] == "3.0"
        assert started[1].index("-t") < started[1].index("-i")
    assert result.get("start_errors") == (errors if not kept else None)


def test_a_gpu_that_reports_no_time_leaves_the_file_to_the_cpu(monkeypatch):
    started = _runs(monkeypatch, _decoded(seconds=0.0), _decoded())

    result = decode.decode_file("/ffmpeg", "/m/Film.mkv", gpu="NVIDIA", gpu_device_path="cuda:0")

    assert (result["device"], result["seconds"], len(started)) == ("cpu", 2400.0, 2)


def test_a_share_that_ends_before_the_header_is_told_apart():
    watch = decode._Watch(None)
    watch.read_errors(io.BytesIO(b"[in#0 @ 0x1] [error] Error opening input: End of file\n"))

    assert (watch.errors, watch.io_errors) == (1, 1)


def test_the_gpu_helper_reports_its_time_on_stderr(monkeypatch):
    _fake_ffmpeg(monkeypatch, "import sys; print('out_time_us=90000000', file=sys.stderr)")

    result = decode.decode_file("/ffmpeg", "/media/Film.mkv")

    assert (result["seconds"], result["errors"]) == (90.0, 0)


def test_the_codec_is_the_first_real_video_track():
    listing = (
        "  Stream #0:0: Video: mjpeg (Baseline), yuvj420p, 600x900 (attached pic)\n"
        "  Stream #0:1(eng): Audio: aac\n"
        "  Stream #0:2[0x1](und): Video: hevc (Main 10), yuv420p10le\n"
    )

    assert nvdec.video_codec(listing) == "hevc"
    assert nvdec.video_codec("  Stream #0:0: Audio: aac\n") == ""


def test_a_decode_that_stops_advancing_is_not_blamed_on_the_file(monkeypatch):
    _fake_ffmpeg(monkeypatch, "import time; time.sleep(30)")
    monkeypatch.setattr(decode, "STALL_S", 0.1)

    with pytest.raises(decode.DecodeError):
        decode.decode_file("/ffmpeg", "/media/Film.mkv")


def test_a_missing_ffmpeg_is_a_decode_error(monkeypatch):
    monkeypatch.setattr(decode, "command", lambda *args: ["/no/such/ffmpeg"])
    monkeypatch.setattr(decode, "niced", lambda args, *rest, **kwargs: args)

    with pytest.raises(decode.DecodeError):
        decode.decode_file("/no/such/ffmpeg", "/media/Film.mkv")


# --- the verdict ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("decoded", "expected"),
    [
        (_decoded(), (PLAYS, "")),
        (_decoded(errors=1, first_error_s=61.0, last_error_s=61.0), (FEW_ERRORS, "1 decoding error near 1:01")),
        (
            _decoded(errors=1200, first_error_s=61.0, last_error_s=3700.0),
            (ERRORS, "1,200 decoding errors between 1:01 and 1:01:40"),
        ),
        (_decoded(returncode=1, seconds=600.0), (ERRORS, "playback stops at 10:00")),
        (_decoded(seconds=1200.0), (ERRORS, "a picture or sound track ends at 20:00 of 40:00")),
        (_decoded(seconds=2390.0), (PLAYS, "")),
        (_decoded(seconds=0.0), (ERRORS, "nothing in it could be played")),
        (
            _decoded(gpu_only={"frames": 1, "first_s": 3255.0, "last_s": 3255.0, "gpu": "nvidia"}),
            (
                FEW_ERRORS,
                "the NVIDIA GPU decodes 1 frame wrong near 54:15 that the CPU decodes without errors: the file's"
                " data is intact, and a transcode or player that uses that GPU may show a glitch there",
            ),
        ),
        (
            _decoded(gpu_only={"frames": 3, "first_s": 164.0, "last_s": 4510.0, "gpu": "intel"}),
            (
                FEW_ERRORS,
                "the Intel GPU decodes 3 frames wrong between 2:44 and 1:15:10 that the CPU decodes without errors:"
                " the file's data is intact, and a transcode or player that uses that GPU may show a glitch there",
            ),
        ),
        (
            # However many frames a GPU decodes wrong, the file itself is intact. A node on an older version sends no
            # GPU name.
            _decoded(gpu_only={"frames": 130, "first_s": 164.0, "last_s": 170.0}),
            (
                FEW_ERRORS,
                "a GPU decodes 130 frames wrong between 2:44 and 2:50 that the CPU decodes without errors: the"
                " file's data is intact, and a transcode or player that uses that GPU may show a glitch there",
            ),
        ),
        (
            _decoded(returncode=1, seconds=600.0, gpu_only={"frames": 1, "first_s": 3.0, "last_s": 3.0}),
            (ERRORS, "playback stops at 10:00"),
        ),
    ],
)
def test_classify_video(decoded, expected):
    assert classify_video(decoded, 2400.0) == expected


def test_an_unknown_length_is_not_a_short_video():
    assert classify_video(_decoded(seconds=30.0), 0.0) == (PLAYS, "")


# --- one visit --------------------------------------------------------------------------------------------------------


def test_a_file_is_read_and_decoded_at_the_same_time(video, monkeypatch):
    calls = []
    monkeypatch.setattr(
        check_module, "scan_file", lambda path, **kw: calls.append(("read", kw["keep_cached"])) or _detail(path)
    )

    def decode_file(ffmpeg, path, **kw):
        calls.append(("play", ffmpeg, path, kw["nice_level"], callable(kw["on_start"])))
        return _decoded()

    monkeypatch.setattr(check_module, "decode_file", decode_file)
    phases: list[str] = []
    result = check_file("/ffmpeg", video, phase_callback=phases.append)

    assert sorted(calls) == [("play", "/ffmpeg", video, 10, True), ("read", True)]
    assert phases[0] == check_module.PHASE_PLAY
    assert (result["detail"]["state"], result["video"]["state"]) == (OK, PLAYS)


def _decode_until_stopped(started: list):
    """A decode that runs until it is told to stop, as a long film's would."""

    def decode_file(ffmpeg, path, *, cancel_check, **kw):
        started.append(True)
        for _ in range(500):
            if cancel_check():
                raise decode.DecodeCancelled("stopped")
            time.sleep(0.01)
        pytest.fail("the decode was never stopped")

    return decode_file


@pytest.mark.parametrize(("state", "video_state"), [(DAMAGED, check_module.SKIPPED), (READ_ERROR, ERRORS)])
def test_damage_found_by_the_read_stops_the_decode(video, monkeypatch, state, video_state):
    started: list[bool] = []

    def scan_file(path, *, on_damage, **kw):
        while not started:
            time.sleep(0.01)
        on_damage()
        return _detail(path, state)

    monkeypatch.setattr(check_module, "scan_file", scan_file)
    monkeypatch.setattr(check_module, "decode_file", _decode_until_stopped(started))

    result = check_file("/ffmpeg", video)

    assert (result["detail"]["state"], result["video"]["state"]) == (state, video_state)


def test_a_failing_read_stops_the_decode_and_is_raised(video, monkeypatch):
    started: list[bool] = []

    def scan_file(path, **kw):
        while not started:
            time.sleep(0.01)
        raise FileChanged(path)

    monkeypatch.setattr(check_module, "scan_file", scan_file)
    monkeypatch.setattr(check_module, "decode_file", _decode_until_stopped(started))

    with pytest.raises(FileChanged):
        check_file("/ffmpeg", video)


def test_a_failing_decode_stops_the_read(video, monkeypatch):
    ticks: list[int] = []

    def scan_file(path, *, tick, **kw):
        for _ in range(500):
            ticks.append(1)
            tick(1, 2)
            time.sleep(0.01)

    def decode_file(*a, **kw):
        raise decode.DecodeError("no FFmpeg")

    monkeypatch.setattr(check_module, "scan_file", scan_file)
    monkeypatch.setattr(check_module, "decode_file", decode_file)

    with pytest.raises(decode.DecodeError):
        check_file("/ffmpeg", video)
    assert len(ticks) < 100


@pytest.mark.parametrize("cut", ["cut", "broken"])
def test_a_file_cut_by_its_own_header_is_only_read(video, monkeypatch, cut):
    monkeypatch.setattr(
        check_module, "_declared", lambda path: {"cut": cut == "cut", "broken": "why" if cut == "broken" else ""}
    )
    monkeypatch.setattr(check_module, "scan_file", lambda path, **kw: _detail(path, TRUNCATED))
    monkeypatch.setattr(check_module, "decode_file", lambda *a, **kw: pytest.fail("decoded"))
    phases: list[str] = []

    result = check_file("/ffmpeg", video, phase_callback=phases.append)

    assert phases == [check_module.PHASE_READ]
    assert result["video"]["state"] == check_module.SKIPPED


@pytest.mark.parametrize(
    ("state", "video_state"),
    [(DAMAGED, check_module.SKIPPED), (TRUNCATED, check_module.SKIPPED), (READ_ERROR, ERRORS), (SUSPECT, PLAYS)],
)
def test_a_file_read_earlier_is_decoded_only_when_its_data_is_whole(video, monkeypatch, state, video_state):
    monkeypatch.setattr(check_module, "scan_file", lambda *a, **kw: pytest.fail("read again"))
    monkeypatch.setattr(check_module, "decode_file", lambda *a, **kw: _decoded())

    assert check_file("/ffmpeg", video, detail=_detail(video, state))["video"]["state"] == video_state


def test_an_early_word_the_verdict_overrules_decodes_the_file_after(video, monkeypatch):
    started: list[bool] = []
    decodes: list[bool] = []

    def scan_file(path, *, on_damage, **kw):
        while not started:
            time.sleep(0.01)
        on_damage()
        return _detail(path, SUSPECT)

    first = _decode_until_stopped(started)

    def decode_file(*a, **kw):
        decodes.append(True)
        return first(*a, **kw) if len(decodes) == 1 else _decoded()

    monkeypatch.setattr(check_module, "scan_file", scan_file)
    monkeypatch.setattr(check_module, "decode_file", decode_file)

    assert check_file("/ffmpeg", video)["video"]["state"] == PLAYS
    assert len(decodes) == 2


class _Position:
    def __init__(self) -> None:
        self.at: int | None = None

    def __call__(self, session: int, path: str) -> int | None:
        return self.at


def _lock(read_at: int = 0, decode_at: int | None = None, size: int = 4 << 30):
    position = _Position()
    lock = check_module._Lockstep("/v.mkv", position)
    lock.SAMPLE_S = 0
    lock.started(1)
    lock.read_at, lock.size, position.at = read_at, size, decode_at
    return lock, position


MB = 1 << 20


@pytest.mark.parametrize(
    ("decode_at", "open_run", "held"),
    [
        (99 * MB, None, True),
        (50 * MB, None, False),
        (1000 * MB, None, True),
        (4000 * MB, None, False),
        (None, None, False),
        (60 * MB, 61 * MB, True),
        (50 * MB, 61 * MB, False),
    ],
    ids=["caught-up", "behind", "overtook", "reading-the-index-at-the-end", "unknown", "at-an-open-run", "before-it"],
)
def test_the_decode_waits_only_where_the_read_hasnt_judged_the_bytes(decode_at, open_run, held):
    lock, _ = _lock(100 * MB, decode_at)
    lock.zeros = SimpleNamespace(open_at=open_run)

    assert lock.decode_caught_up() is held
    lock.reading = False
    assert lock.decode_caught_up() is False


@pytest.mark.parametrize(
    ("decode_at", "damaged", "waits"),
    [(0, False, True), (600 * MB, False, False), (None, False, False), (0, True, False)],
    ids=["too-far-ahead", "close", "unknown", "damage-found"],
)
def test_the_read_waits_when_it_is_too_far_ahead(decode_at, damaged, waits):
    lock, _ = _lock(1024 * MB, decode_at)
    if damaged:
        lock.damaged.set()

    assert lock.read_too_far(1024 * MB) is waits
    lock.decoding = False
    assert lock.read_too_far(1024 * MB) is False


def test_the_read_never_waits_for_a_decode_held_at_an_open_run():
    lock, _ = _lock(2048 * MB, 100 * MB)
    lock.zeros = SimpleNamespace(open_at=101 * MB)  # a gap longer than the window

    assert lock.decode_caught_up() is True
    assert lock.read_too_far(2048 * MB) is False


@pytest.mark.skipif(not hasattr(os, "posix_fadvise"), reason="Linux only")
def test_only_what_both_passed_is_dropped_from_memory(monkeypatch):
    dropped: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "posix_fadvise", lambda fd, start, length, advice: dropped.append((start, length)))
    lock, position = _lock(600 * MB, 100 * MB)

    lock.drop_behind(3)  # 36 MB behind both: too little to bother
    position.at = 200 * MB
    lock.drop_behind(3)
    position.at = 4000 * MB  # reading the index at the end
    lock.drop_behind(3)
    lock.decoding, lock.read_at = False, 700 * MB
    lock.drop_behind(3)

    assert dropped == [(0, 136 * MB), (136 * MB, 564 * MB)]


def test_the_position_is_asked_at_most_every_sample(monkeypatch):
    lock, position = _lock(0, 5)
    lock.SAMPLE_S = 60
    assert lock.decode_at() == 5
    position.at = 7
    assert lock.decode_at() == 5
    lock.started(2)  # a new decode process: asked again
    assert lock.decode_at() == 7


def test_a_read_waiting_for_the_decode_still_stops_on_cancel(video, monkeypatch):
    cancel = {"now": False}
    waited: list[bool] = []
    monkeypatch.setattr(check_module, "decode_position", lambda session, path: 0)

    decoding = threading.Event()

    def scan_file(path, *, tick, **kw):
        decoding.wait(5)
        tick(1 << 40, 1 << 41)  # far past the window: waits for the decode until the cancel
        pytest.fail("the read was never stopped")

    def decode_file(ffmpeg, path, *, cancel_check, on_start, **kw):
        on_start(1)
        decoding.set()
        for _ in range(100):
            time.sleep(0.02)
            waited.append(True)
            if len(waited) == 20:
                cancel["now"] = True
            if cancel_check():
                raise decode.DecodeCancelled("stopped")
        pytest.fail("the decode was never stopped")

    monkeypatch.setattr(check_module, "scan_file", scan_file)
    monkeypatch.setattr(check_module, "decode_file", decode_file)

    with pytest.raises(decode.DecodeCancelled):
        check_file("/ffmpeg", video, cancel_check=lambda: cancel["now"])
    assert len(waited) == 20


@pytest.mark.skipif(not os.path.isdir("/proc"), reason="needs /proc")
def test_the_decode_position_is_where_its_processes_read(tmp_path):
    path = tmp_path / "Film.mkv"
    path.write_bytes(bytes(10000))
    code = "import sys,time; f=open(sys.argv[1],'rb',buffering=0); f.read(5000); print(1,flush=True); time.sleep(30)"
    proc = subprocess.Popen([sys.executable, "-c", code, str(path)], stdout=subprocess.PIPE, start_new_session=True)
    try:
        assert proc.stdout is not None
        proc.stdout.readline()
        assert check_module.decode_position(proc.pid, str(path)) == 5000
        assert check_module.decode_position(proc.pid + 999999, str(path)) is None
    finally:
        proc.kill()
        proc.wait()


@pytest.mark.parametrize(
    ("measured_ms", "state"),
    [(2_400_000, PLAYS), (7_200_000, ERRORS), (None, ERRORS)],
    ids=["subtitles", "cut", "unknown"],
)
def test_a_length_stretched_by_subtitles_is_not_a_cut(video, monkeypatch, measured_ms, state):
    monkeypatch.setattr(check_module, "decode_file", lambda *a, **kw: _decoded(seconds=2399.0))
    monkeypatch.setattr(check_module, "probe_media", lambda *a, **kw: SimpleNamespace(duration_ms=measured_ms))

    result = check_module.check_file("/ffmpeg", video, detail={**_detail(video), "duration": 7200.0})

    assert result["video"]["state"] == state


def test_cancelling_stops_the_read(video, monkeypatch):
    monkeypatch.setattr(check_module, "decode_file", lambda *a, **kw: pytest.fail("decoded"))

    with pytest.raises(decode.DecodeCancelled):
        check_file("/ffmpeg", video, cancel_check=lambda: True)


def test_the_read_reports_how_far_it_is(video):
    seen: list[tuple[int, int]] = []
    scan_file(video, tick=lambda done, size: seen.append((done, size)))

    assert seen[-1] == (4096, 4096)


# --- speed and time left ----------------------------------------------------------------------------------------------


def _pace():
    clock = SimpleNamespace(now=0.0)
    return job._Pace(lambda: clock.now), clock


def test_each_step_has_its_own_speed_and_time_left():
    pace, clock = _pace()
    pace.step(check_module.PHASE_READ)
    assert pace.at(0, 1e9) == ("0.0x", 0.0)
    clock.now = 4
    assert pace.at(400e6, 1e9) == ("100 MB/s", 6.0)
    pace.step(check_module.PHASE_PLAY)
    assert pace.at(0, 3600) == ("0.0x", 0.0)
    clock.now = 14
    assert pace.at(80, 3600) == ("8.0x", 440.0)


def test_the_speed_is_the_recent_one():
    pace, clock = _pace()
    for second in range(0, 61, 2):
        clock.now = second
        speed, _left = pace.at(second * 10 if second <= 30 else 300 + (second - 30) * 2, 3600)
    assert speed == "2.0x"


def test_a_pause_does_not_slow_the_speed():
    pace, clock = _pace()
    pace.at(0, 3600)
    clock.now = 5
    pace.at(50, 3600)
    clock.now = 605
    assert pace.at(50, 3600) == ("0.0x", 0.0)
    clock.now = 610
    assert pace.at(100, 3600) == ("10.0x", 350.0)


def test_the_worker_is_told_the_speed_and_time_left(video, config_dir, monkeypatch):
    clock = iter(range(0, 1000, 5))
    pace = job._Pace(lambda: float(next(clock)))
    monkeypatch.setattr(job, "_Pace", lambda: pace)
    phases: list[str] = []
    seen: list[tuple] = []

    def check(ffmpeg, path, *, phase_callback, on_progress, **kwargs):
        phase_callback(check_module.PHASE_PLAY)
        on_progress(0.0, 0.0, 2400.0)
        on_progress(5.0, 120.0, 2400.0)
        return {"detail": _detail(path), "video": {**_decoded(), "state": PLAYS, "reason": ""}}

    monkeypatch.setattr(job, "check_file", check)
    job.process_item(
        ProcessableItem(canonical_path=video, server_id="plex"),
        ctx=SimpleNamespace(ffmpeg="/ffmpeg", since=0.0, freeze_check=None),
        phase_callback=phases.append,
        progress_callback=lambda *args: seen.append(args),
    )
    assert phases == [check_module.PHASE_PLAY]
    assert seen[-1] == (5.0, 120.0, 2400.0, "24.0x", 95.0)


# --- the store --------------------------------------------------------------------------------------------------------


def test_the_store_keeps_both_results_apart(video, tmp_path):
    detail = _detail(video)
    with IntegrityStore(str(tmp_path / "i.db")) as store:
        store.save(video, detail)
        assert store.get(video, detail["size"], detail["mtime_ns"]) == (detail, None)
        store.save(video, detail, {"state": PLAYS, "reason": ""})
        assert store.get(video, detail["size"], detail["mtime_ns"]) == (detail, {"state": PLAYS, "reason": ""})
        assert store.get(video, detail["size"] + 1, detail["mtime_ns"]) == (None, None)


def test_the_page_filters_and_counts(video, tmp_path):
    rows = {
        "/m/ok.mkv": (OK, PLAYS),
        "/m/holes.mkv": (DAMAGED, None),
        "/m/glitch.mkv": (OK, FEW_ERRORS),
        "/m/broken 100%.mkv": (OK, ERRORS),
        "/m/maybe.mkv": (SUSPECT, None),
        "/m/both.mkv": (SUSPECT, ERRORS),
    }
    with IntegrityStore(str(tmp_path / "i.db")) as store:
        for path, (state, played) in rows.items():
            store.save(path, _detail(video, state), {"state": played, "reason": ""} if played else None)
        names = lambda show, q="": {row["path"] for row in store.page(show, q, 0, 100)[1]}  # noqa: E731
        assert names("problems") == {"/m/holes.mkv", "/m/broken 100%.mkv", "/m/both.mkv"}
        assert names("suspect") == {"/m/glitch.mkv", "/m/maybe.mkv"}
        assert names("all") == set(rows)
        assert names("all", "BROKEN 100%") == {"/m/broken 100%.mkv"}
        assert names("all", "_") == set()
        assert store.summary() == {"files": 6, "played": 4, "problems": 3, "suspect": 2}
        total, page = store.page("all", "", 4, 100)
        assert (total, len(page)) == (6, 2)


def _kept(tmp_path, *paths, forget) -> set[str]:
    detail = {"state": DAMAGED, "size": 1, "mtime_ns": 1}
    with IntegrityStore(str(tmp_path / "i.db")) as store:
        for path in paths:
            store.save(str(path), detail)
        store.forget_missing(str(forget))
        return {os.path.basename(row["path"]) for row in store.page("all", "", 0, 100)[1]}


def test_a_file_replaced_under_another_name_loses_its_result(tmp_path):
    season = tmp_path / "Show" / "Season 1"
    (season / "extras").mkdir(parents=True)
    (season / "new.mkv").write_bytes(b"x")
    other = tmp_path / "Show" / "Season 10" / "elsewhere.mkv"

    kept = _kept(
        tmp_path,
        season / "old.mkv",
        season / "new.mkv",
        season / "extras" / "deeper.mkv",
        other,
        forget=season / "new.mkv",
    )

    assert kept == {"new.mkv", "deeper.mkv", "elsewhere.mkv"}


@pytest.mark.parametrize(
    ("folder", "sibling", "kept"),
    [(True, True, True), (False, True, False), (False, False, True)],
    ids=["empty-folder", "folder-deleted", "share-not-mounted"],
)
def test_a_missing_file_keeps_its_result_when_the_share_may_be_down(tmp_path, folder, sibling, kept):
    movies = tmp_path / "movies"
    movies.mkdir()
    if folder:
        (movies / "Film").mkdir()
    if sibling:
        (movies / "Other").mkdir()
    film = movies / "Film" / "Film.mkv"

    assert _kept(tmp_path, film, forget=film) == ({"Film.mkv"} if kept else set())


def test_a_share_that_is_not_there_at_all_keeps_its_results(tmp_path):
    film = tmp_path / "nas" / "movies" / "Film" / "Film.mkv"

    assert _kept(tmp_path, film, forget=film) == {"Film.mkv"}


# --- the job's stages -------------------------------------------------------------------------------------------------


def _item(path: str) -> ProcessableItem:
    return ProcessableItem(canonical_path=path, server_id="", title="Film")


def _ctx(again: bool, created_at: str = "2100-01-01T00:00:00+00:00") -> job.IntegrityContext:
    return job._make_context(
        ffmpeg="/ffmpeg", freeze_check=None, redo_older=again, created_at=created_at, registry=None
    )


def _save(video: str, detail: dict, played: dict | None) -> None:
    with IntegrityStore(job.db_path()) as store:
        store.save(video, detail, played)


@pytest.mark.parametrize(
    ("state", "played", "again", "key"),
    [
        (OK, PLAYS, False, job.UP_TO_DATE),
        (DAMAGED, PLAYS, False, job.PROBLEMS),
        (TRUNCATED, ERRORS, False, job.PROBLEMS),
        (SUSPECT, PLAYS, False, job.SUSPECT_KEY),
        (OK, FEW_ERRORS, False, job.SUSPECT_KEY),
        (OK, None, False, None),
        (READ_ERROR, ERRORS, False, None),
        (OK, PLAYS, True, None),
    ],
)
def test_the_check_stage_settles_only_what_is_done(config_dir, video, state, played, again, key):
    _save(video, _detail(video, state), {"state": played, "reason": ""} if played else None)
    outcome = job.check_item(_item(video), ctx=_ctx(again))

    assert (outcome.outcome_key if outcome else None) == key


def test_checking_everything_again_keeps_what_this_job_already_checked(config_dir, video):
    _save(video, _detail(video), {"state": PLAYS, "reason": ""})

    outcome = job.check_item(_item(video), ctx=_ctx(True, created_at="2020-01-01T00:00:00+00:00"))

    assert outcome.outcome_key == job.UP_TO_DATE


def test_a_resumed_job_knows_when_it_was_created(monkeypatch):
    ran: list = []
    created = SimpleNamespace(created_at="2020-01-01T00:00:00+00:00")
    monkeypatch.setattr(job, "get_job_manager", lambda: SimpleNamespace(get_job=lambda job_id: created))
    monkeypatch.setattr(job, "run_kind_job", lambda job_id, spec: ran.append((job_id, spec)))

    job.INTEGRITY_KIND.run("j1")

    ((job_id, spec),) = ran
    ctx = spec.make_context(ffmpeg="/ffmpeg", freeze_check=None, redo_older=True, registry=None)
    assert (job_id, ctx.since) == ("j1", 1577836800.0)


def test_a_file_that_is_gone_is_settled_and_leaves_the_list(config_dir, video, tmp_path):
    gone = str(tmp_path / "gone.mkv")
    _save(gone, _detail(video, DAMAGED), None)
    outcome = job.check_item(_item(gone), ctx=job.IntegrityContext("/ffmpeg"))

    assert outcome.outcome_key == job.FILE_NOT_FOUND
    with IntegrityStore(job.db_path()) as store:
        assert store.summary()["files"] == 0


def test_a_checked_file_clears_the_one_it_replaced(config_dir, video, tmp_path, monkeypatch):
    _save(str(tmp_path / "old.mkv"), _detail(video, DAMAGED), None)
    result = {"detail": _detail(video), "video": {"state": PLAYS, "reason": ""}}
    monkeypatch.setattr(job, "check_file", lambda *args, **kwargs: result)
    job.process_item(_item(video), ctx=job.IntegrityContext("/ffmpeg"))

    with IntegrityStore(job.db_path()) as store:
        assert store.summary() == {"files": 1, "played": 1, "problems": 0, "suspect": 0}


def test_a_schedule_cannot_start_a_file_check():
    assert JOB_KIND_INTEGRITY not in normalize_schedule_config({"job_type": "recently_added"})["job_kinds"]
    with pytest.raises(ValueError, match="integrity"):
        normalize_schedule_config({"job_kinds": ["previews", "integrity"]})


@pytest.mark.parametrize("again", [False, True])
def test_the_worker_reuses_the_read_unless_told_to_check_again(config_dir, video, monkeypatch, again):
    earlier = _detail(video)
    _save(video, earlier, None)
    seen = {}

    def fake(ffmpeg, path, **kwargs):
        seen.update(kwargs, ffmpeg=ffmpeg, path=path)
        return {"detail": _detail(path), "video": {"state": PLAYS, "reason": ""}}

    monkeypatch.setattr(job, "check_file", fake)
    outcome = job.process_item(_item(video), ctx=_ctx(again))

    assert outcome.outcome_key == job.OK_KEY
    assert (seen["ffmpeg"], seen["path"]) == ("/ffmpeg", video)
    assert seen["detail"] == (None if again else earlier)
    assert job._saved(video)[1] == {"state": PLAYS, "reason": ""}


@pytest.mark.parametrize(
    ("error", "key"),
    [
        (FileChanged("x"), job.CHANGED),
        (decode.DecodeError("FFmpeg was killed"), job.FAILED),
        (OSError(5, "Input/output error"), job.FAILED),
    ],
)
def test_a_check_that_could_not_finish_saves_nothing(config_dir, video, monkeypatch, error, key):
    def fake(*args, **kwargs):
        raise error

    monkeypatch.setattr(job, "check_file", fake)
    outcome = job.process_item(_item(video), ctx=job.IntegrityContext("/ffmpeg"))

    assert outcome.outcome_key == key
    assert job._saved(video) == (None, None)


def test_a_file_replaced_while_it_was_decoded_saves_nothing(config_dir, video, monkeypatch):
    def fake(ffmpeg, path, **kwargs):
        detail = _detail(path)
        with open(path, "ab") as handle:
            handle.write(b"more")
        return {"detail": detail, "video": {"state": PLAYS, "reason": ""}}

    monkeypatch.setattr(job, "check_file", fake)

    assert job.process_item(_item(video), ctx=job.IntegrityContext("/ffmpeg")).outcome_key == job.CHANGED
    assert job._saved(video) == (None, None)


def test_a_node_that_rounds_the_files_time_still_counts(config_dir, video, monkeypatch):
    def fake(ffmpeg, path, **kwargs):
        detail = _detail(path)
        detail["mtime_ns"] -= 57
        return {"detail": detail, "video": {"state": PLAYS, "reason": ""}}

    monkeypatch.setattr(job, "check_file", fake)

    assert job.process_item(_item(video), ctx=job.IntegrityContext("/ffmpeg")).outcome_key == job.OK_KEY
    assert job._saved(video)[0] is not None


def test_the_kind_runs_on_gpu_workers():
    assert JOB_KIND_INTEGRITY not in CPU_ONLY_KINDS


@pytest.mark.parametrize(
    ("gpu", "earlier"), [(gpu, earlier) for gpu in ("INTEL", "NVIDIA", "APPLE", None) for earlier in (True, False)]
)
def test_the_workers_gpu_decodes_the_file(video, monkeypatch, gpu, earlier):
    seen = {}
    monkeypatch.setattr(check_module, "scan_file", lambda path, **kw: _detail(path))
    monkeypatch.setattr(check_module, "decode_file", lambda ffmpeg, path, **kw: seen.update(kw) or _decoded())
    check_file("/ffmpeg", video, detail=_detail(video) if earlier else None, gpu=gpu, gpu_device_path="x")

    assert (seen["gpu"], seen["gpu_device_path"]) == (gpu, "x")


# --- on a node --------------------------------------------------------------------------------------------------------


def test_the_node_gets_the_earlier_read_and_the_gpu(monkeypatch):
    sent = {}

    def fake(op, path, params, **kwargs):
        sent.update(kwargs, op=op, path=path, params=params)
        return {"detail": {"state": OK}, "video": {"state": PLAYS}}

    monkeypatch.setattr(remote_ops, "run_on_node", fake)
    result = remote_ops.integrity_check(
        "/ffmpeg", "/media/Film.mkv", detail={"state": OK}, gpu="NVIDIA", gpu_device_path="cuda:0"
    )

    assert result == {"detail": {"state": OK}, "video": {"state": PLAYS}}
    assert (sent["op"], sent["path"], sent["gpu"]) == (
        protocol.OP_INTEGRITY_CHECK,
        "/media/Film.mkv",
        ("NVIDIA", "cuda:0"),
    )
    assert sent["params"] == {"detail": {"state": OK}, "nice_level": 10}


@pytest.mark.parametrize(
    ("name", "cls"),
    [("DecodeError", decode.DecodeError), ("DecodeStalled", decode.DecodeError), ("FileChanged", FileChanged)],
)
def test_a_node_error_keeps_its_class(monkeypatch, name, cls):
    def fake(*args, **kwargs):
        raise NodeTaskError(protocol.KIND_FAILED, "why", error_type=name)

    monkeypatch.setattr(remote_ops, "run_on_node", fake)
    with pytest.raises(cls):
        remote_ops.integrity_check("/ffmpeg", "/media/Film.mkv")


def test_the_node_checks_with_its_own_ffmpeg(monkeypatch):
    seen = {}
    monkeypatch.setattr(ops, "_node_ffmpeg", lambda: "/node/ffmpeg")
    monkeypatch.setattr(
        check_module, "check_file", lambda ffmpeg, path, **kw: seen.update(kw, ffmpeg=ffmpeg, path=path) or {"ok": 1}
    )
    ctx = SimpleNamespace(
        gpu=("INTEL", "/dev/dri/renderD128"),
        cancel_check=lambda: False,
        pause_check=lambda: False,
        report=lambda *a, **kw: None,
    )

    assert ops.OPS[protocol.OP_INTEGRITY_CHECK](ctx, "/node/Film.mkv", {"detail": None, "nice_level": 5}) == {"ok": 1}
    assert (seen["gpu"], seen["gpu_device_path"]) == ("INTEL", "/dev/dri/renderD128")
    assert (seen["ffmpeg"], seen["path"], seen["detail"], seen["nice_level"]) == (
        "/node/ffmpeg",
        "/node/Film.mkv",
        None,
        5,
    )


# --- the API ----------------------------------------------------------------------------------------------------------


def test_the_results_show_the_file_and_the_video_apart(client, video, tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    _save("/m/Film.mkv", _detail(video), {"state": ERRORS, "reason": "30 decoding errors near 1:01"})
    _save("/m/Read only.mkv", _detail(video), None)
    body = client.get("/api/integrity/files?show=all", headers=api_headers()).get_json()

    rows = {row["name"]: row for row in body["files"]}
    assert (body["total"], body["summary"]["played"]) == (2, 1)
    assert rows["Film.mkv"]["file"]["label"] == "Complete"
    assert rows["Film.mkv"]["video"] == {
        "state": ERRORS,
        "label": "Errors",
        "reason": "30 decoding errors near 1:01",
    }
    assert rows["Read only.mkv"]["video"]["label"] == "Not checked yet"


@pytest.mark.parametrize("workers", [0, 2])
def test_the_page_is_told_whether_a_worker_can_check(client, tmp_path, monkeypatch, workers):
    asked: list[str] = []
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(api_integrity, "future_job_capacity", lambda settings, kind: asked.append(kind) or workers)

    body = client.get("/api/integrity/files", headers=api_headers()).get_json()

    assert (body["has_workers"], asked) == (bool(workers), [JOB_KIND_INTEGRITY])


@pytest.mark.parametrize("query", ["show=nope", "offset=-1", "limit=x", "q=" + "a" * 201])
def test_a_bad_query_is_a_400(client, query):
    assert client.get(f"/api/integrity/files?{query}", headers=api_headers()).status_code == 400


@pytest.mark.parametrize(("sent", "again"), [({}, False), ({"again": True}, True)])
def test_starting_a_check(client, monkeypatch, sent, again):
    calls: list[dict] = []
    fake = SimpleNamespace(to_dict=lambda: {"id": "x"})
    monkeypatch.setattr(job, "create_integrity_job", lambda **kw: calls.append(kw) or fake)
    resp = client.post("/api/integrity/jobs", json=sent, headers=api_headers())

    assert resp.status_code == 201, resp.get_json()
    assert calls[0]["library_name"] == "File check: all libraries"
    assert (calls[0]["sort_by"], calls[0]["redo_older"], calls[0]["priority"]) == ("newest", again, 3)


def test_the_page_renders(client):
    with client.session_transaction() as session:
        session["authenticated"] = True
    resp = client.get("/file-check")

    assert resp.status_code == 200
    assert b'id="fcRows"' in resp.data
