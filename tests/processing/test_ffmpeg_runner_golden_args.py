"""Preview ffmpeg command lines are byte for byte what they were before the hwaccel arguments moved to hwaccel.py.

The exceptions are the on-purpose changes listed below.

The golden file was written from the runner at 7f86d3d, before the move. It covers the runs ``generator.py`` makes:
SDR and HDR10 on every device with keyframe skip on and off, each device's own Dolby Vision Profile 5 chain, thread
caps, the DEBUG log level and the retries on top (the DV-safe retry, ``path_kind_override="sdr"``, and the software
libplacebo retry, ``vf_override``). The GPU, device path and thread overrides get one cell per call site.

NVIDIA's tonemap_cuda Dolby Vision Profile 5 path came later: its cells (first run, DV-safe retry, and the libplacebo
retry after it fails) were added to the fixture without changing any older entry.

Apple's tonemap_videotoolbox Dolby Vision Profile 5 cell came later too, added the same way. Apple has no other
Profile 5 path.

Then the runs that decode more than keyframes gained ``-skip_frame:v noref``, except Dolby Vision Profile 5's: 46
entries took those two arguments and nothing else.

``no_vaapi_dv5`` in a key is ``dv5_software_decode``, which only the software libplacebo retry sets.
"""

from __future__ import annotations

import functools
import itertools
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.processing import ffmpeg_runner
from media_preview_generator.processing.chapters import ChapterFrameArgs
from media_preview_generator.processing.filter_chain import (
    DV5_PATH_APPLE_VIDEOTOOLBOX,
    DV5_PATH_INTEL_OPENCL,
    DV5_PATH_LIBPLACEBO,
    DV5_PATH_NVIDIA_CUDA,
    DV5_PATH_VAAPI_VULKAN,
    FRAMES_IN_ORDER_FILTER,
)

GOLDEN = Path(__file__).parents[1] / "fixtures" / "ffmpeg_runner_golden_args.json"
DEVICES = (
    (None, None),
    ("NVIDIA", "cuda:0"),
    ("NVIDIA", "cuda:1"),
    ("NVIDIA", "cuda:"),
    ("NVIDIA", None),
    ("INTEL", "/dev/dri/renderD128"),
    ("INTEL", None),
    ("AMD", "/dev/dri/renderD129"),
    ("APPLE", None),
    ("OTHER", "/dev/dri/renderD130"),
)
DV_SAFE_RETRY_DEVICES = (
    (None, None),
    ("NVIDIA", "cuda:0"),
    ("NVIDIA", "cuda:1"),
    ("INTEL", "/dev/dri/renderD128"),
    ("AMD", "/dev/dri/renderD128"),
    ("OTHER", "/dev/dri/renderD130"),
)
# What generator.py passes as vf_override on the software libplacebo retry: build_dv5_vf(DV5_PATH_LIBPLACEBO) with
# the default hable tonemap, a 10 s frame interval and the production base scale.
SW_LIBPLACEBO_VF = (
    "fps=fps=0.1:round=up:start_time=0,hwupload,libplacebo=tonemapping=hable:format=yuv420p:contrast=1.3:saturation=1.3,"
    "hwdownload,format=yuv420p,scale=w=320:h=240:force_original_aspect_ratio=decrease"
)

NVIDIA_DEVICES = (("NVIDIA", "cuda:0"), ("NVIDIA", "cuda:1"), ("NVIDIA", "cuda:"), ("NVIDIA", None))
# generator.py's libplacebo retry after a failed tonemap_cuda run: the NVIDIA libplacebo first run's call, with the
# chain passed in because the runner's own pre-built chain is the tonemap_cuda one.
NVIDIA_LIBPLACEBO_RETRY: dict = dict(
    init_vulkan=True, use_skip=False, kind_override=DV5_PATH_LIBPLACEBO, vf_override=SW_LIBPLACEBO_VF
)


def _case(gpu: str | None, device: str | None, kind: str, **changes: object) -> dict:
    case = dict(
        gpu=gpu, device=device, kind=kind, init_vulkan=False, use_skip=True, no_dv5=False, threads=2,
        log_level="INFO", threads_override=None, kind_override=None,
        vf_override=None, low_delay=False,
    )  # fmt: skip
    assert changes.keys() <= case.keys(), changes
    case.update(changes)
    return case


def _profile_5_kind(gpu: str | None, device: str | None) -> str:
    """The Profile 5 chain generator.py picks for a device when FFmpeg has no tonemap_cuda (Apple and CUDA apart)."""
    if gpu is None or gpu == "NVIDIA" or device is None:
        return DV5_PATH_LIBPLACEBO
    return DV5_PATH_INTEL_OPENCL if gpu == "INTEL" else DV5_PATH_VAAPI_VULKAN


def _cases() -> dict[str, dict]:
    cases: dict[str, dict] = {}
    runs = [
        (gpu, device, kind, False, use_skip)
        for (gpu, device), kind, use_skip in itertools.product(DEVICES, ("sdr", "hdr10_zscale"), (False, True))
    ]
    # Profile 5 runs never skip frames. Apple's only chain is the VideoToolbox cell below.
    runs += [(gpu, device, _profile_5_kind(gpu, device), True, False) for gpu, device in DEVICES if gpu != "APPLE"]
    for gpu, device, kind, init_vulkan, use_skip in runs:
        cases[f"{gpu}|{device}|{kind}|vulkan={init_vulkan}|skip={use_skip}|no_vaapi_dv5=False"] = _case(
            gpu, device, kind, init_vulkan=init_vulkan, use_skip=use_skip
        )
    for gpu, device in DEVICES:
        for threads, level in ((0, "INFO"), (2, "DEBUG")):
            cases[f"{gpu}|{device}|sdr|threads={threads}|{level}"] = _case(
                gpu, device, "sdr", threads=threads, log_level=level
            )
    # generator.py's DV-safe retry: run(use_skip=False, path_kind_override="sdr") after an HDR10 or DV5 first run.
    for (gpu, device), kind in itertools.product(
        DV_SAFE_RETRY_DEVICES, ("hdr10_zscale", DV5_PATH_LIBPLACEBO, DV5_PATH_VAAPI_VULKAN, DV5_PATH_INTEL_OPENCL)
    ):
        cases[f"{gpu}|{device}|{kind}|dv_safe_retry"] = _case(gpu, device, kind, use_skip=False, kind_override="sdr")
    # generator.py's software libplacebo retry after a VAAPI DV5 failure. Intel's OpenCL trigger collapses to the same
    # argv: dv5_software_decode turns off all hardware decode, and vf_override replaces the vendor filter chain.
    cases[f"AMD|/dev/dri/renderD129|{DV5_PATH_VAAPI_VULKAN}|sw_libplacebo_retry"] = _case(
        "AMD", "/dev/dri/renderD129", DV5_PATH_VAAPI_VULKAN, init_vulkan=True, use_skip=False, no_dv5=True,
        vf_override=SW_LIBPLACEBO_VF,
    )  # fmt: skip
    cases["NVIDIA|cuda:0|sdr|ffmpeg_threads_override=4"] = _case("NVIDIA", "cuda:0", "sdr", threads_override=4)
    # NVIDIA's tonemap_cuda DV5 path. generator.py runs it as run(use_skip=False, init_vulkan=True); the DV-safe retry
    # is the same call as for the other kinds, and the libplacebo retry after it fails is NVIDIA_LIBPLACEBO_RETRY.
    for gpu, device in NVIDIA_DEVICES:
        cases[f"{gpu}|{device}|{DV5_PATH_NVIDIA_CUDA}|vulkan=True|skip=False"] = _case(
            gpu, device, DV5_PATH_NVIDIA_CUDA, init_vulkan=True, use_skip=False
        )
    # Apple's tonemap_videotoolbox DV5 path, run the same way.
    cases[f"APPLE|None|{DV5_PATH_APPLE_VIDEOTOOLBOX}|vulkan=True|skip=False"] = _case(
        "APPLE", None, DV5_PATH_APPLE_VIDEOTOOLBOX, init_vulkan=True, use_skip=False
    )
    for gpu, device in NVIDIA_DEVICES[:2]:
        cases[f"{gpu}|{device}|{DV5_PATH_NVIDIA_CUDA}|dv_safe_retry"] = _case(
            gpu, device, DV5_PATH_NVIDIA_CUDA, use_skip=False, kind_override="sdr"
        )
        cases[f"{gpu}|{device}|{DV5_PATH_NVIDIA_CUDA}|libplacebo_retry"] = _case(
            gpu, device, DV5_PATH_NVIDIA_CUDA, **NVIDIA_LIBPLACEBO_RETRY
        )
    return cases


CASES = _cases()


def _argv(
    case: dict, *, quality: int = 4, frame_args: ChapterFrameArgs | None = None, packet_filter: str | None = None
) -> dict:
    config = SimpleNamespace(
        ffmpeg_path="/usr/bin/ffmpeg",
        thumbnail_quality=quality,
        log_level=case["log_level"],
        ffmpeg_threads=case["threads"],
    )
    runner = ffmpeg_runner.create_ffmpeg_runner(
        video_file="/media/Movie (2020)/Movie.mkv",
        output_folder="/tmp/golden-out",
        gpu=case["gpu"],
        gpu_device_path=case["device"],
        config=config,
        progress_callback=None,
        ffmpeg_threads_override=case["threads_override"],
        cancel_check=None,
        pause_check=None,
        path_kind=case["kind"],
        libplacebo_vf="LIBPLACEBO_VF",
        base_scale="scale=w=320:h=240:force_original_aspect_ratio=decrease",
        fps_filter="fps=fps=0.1:round=up:start_time=0",
        hdr10_zscale_chain="ZSCALE_CHAIN",
        keyframes_low_delay=case["low_delay"],
        frame_args=frame_args,
    )
    proc = MagicMock(returncode=0, pid=4242)
    proc.poll.return_value = 0
    with (
        patch.object(ffmpeg_runner.subprocess, "Popen", return_value=proc) as popen,
        patch.object(ffmpeg_runner.time, "sleep"),
        patch(
            "media_preview_generator.gpu.vulkan_probe.get_vulkan_env_overrides",
            return_value={"VK_DRIVER_FILES": "/icd.json"},
        ),
    ):
        runner(
            use_skip=case["use_skip"],
            vf_override=case["vf_override"],
            init_vulkan=case["init_vulkan"],
            dv5_software_decode=case["no_dv5"],
            path_kind_override=case["kind_override"],
            packet_filter=packet_filter,
        )
    env = popen.call_args.kwargs["env"]
    return {
        "args": list(popen.call_args.args[0]),
        "vk_driver_files": None if env is None else env.get("VK_DRIVER_FILES"),
    }


@functools.lru_cache(maxsize=1)
def _golden() -> dict:
    return json.loads(GOLDEN.read_text())


def test_golden_file_covers_every_case() -> None:
    assert sorted(_golden()) == sorted(CASES)


@pytest.mark.parametrize("case_id", sorted(CASES))
def test_preview_argv_is_unchanged(case_id: str) -> None:
    assert _argv(CASES[case_id]) == _golden()[case_id]


def test_the_thumbnail_quality_setting_is_the_jpeg_quality_ffmpeg_gets() -> None:
    case_id = next(iter(sorted(CASES)))
    expected = list(_golden()[case_id]["args"])
    expected[expected.index("-q:v") + 1] = "7"

    assert _argv(CASES[case_id], quality=7)["args"] == expected


@pytest.mark.parametrize("device", ["cuda:0", "cuda:1"])
def test_libplacebo_retry_after_tonemap_cuda_is_the_libplacebo_first_run(device: str) -> None:
    """The retry runs what NVIDIA ran before tonemap_cuda existed: same argv, only the chain is passed in."""
    retry = _argv(_case("NVIDIA", device, DV5_PATH_NVIDIA_CUDA, **NVIDIA_LIBPLACEBO_RETRY))
    first_run = _golden()[f"NVIDIA|{device}|{DV5_PATH_LIBPLACEBO}|vulkan=True|skip=False|no_vaapi_dv5=False"]
    vf_at = first_run["args"].index("-vf") + 1
    assert first_run["args"][vf_at] == "LIBPLACEBO_VF"
    assert retry["args"][vf_at] == SW_LIBPLACEBO_VF
    assert (
        retry["args"][:vf_at] + retry["args"][vf_at + 1 :] == first_run["args"][:vf_at] + first_run["args"][vf_at + 1 :]
    )
    assert retry["vk_driver_files"] == first_run["vk_driver_files"] == "/icd.json"


def test_apple_videotoolbox_dv5_keeps_frames_on_the_gpu_and_opens_no_vulkan() -> None:
    run = _argv(CASES[f"APPLE|None|{DV5_PATH_APPLE_VIDEOTOOLBOX}|vulkan=True|skip=False"])
    args = run["args"]
    assert args[args.index("-hwaccel") + 1 : args.index("-hwaccel") + 4] == [
        "videotoolbox",
        "-hwaccel_output_format",
        "videotoolbox_vld",
    ]
    assert args.index("-hwaccel") < args.index("-i")
    assert "-init_hw_device" not in args
    assert "-filter_hw_device" not in args
    assert "-skip_frame:v" not in args
    assert args[args.index("-threads:v") + 1] == "1"
    assert run["vk_driver_files"] is None


@pytest.mark.parametrize(("gpu", "device"), DEVICES)
@pytest.mark.parametrize("use_skip", [True, False])
def test_low_delay_rides_only_on_keyframe_only_runs(gpu: str | None, device: str | None, use_skip: bool) -> None:
    """``keyframes_low_delay`` adds ``-flags:v +low_delay`` right after ``-skip_frame:v nokey`` and nowhere else.

    A full decode keeps the decoder's reorder delay, which B-frames need; the rest of the argv is the golden one.
    """
    golden = _golden()[f"{gpu}|{device}|sdr|vulkan=False|skip={use_skip}|no_vaapi_dv5=False"]["args"]
    args = _argv(_case(gpu, device, "sdr", use_skip=use_skip, low_delay=True))["args"]
    if not use_skip:
        assert args == golden
        return
    at = args.index("-skip_frame:v")
    assert args[at : at + 4] == ["-skip_frame:v", "nokey", "-flags:v", "+low_delay"]
    assert at < args.index("-i")
    assert args[: at + 2] + args[at + 4 :] == golden


@pytest.mark.parametrize(("gpu", "device"), DEVICES)
@pytest.mark.parametrize("kind", ["sdr", "hdr10_zscale"])
def test_a_packet_filter_changes_only_what_reaches_the_decoder(gpu: str | None, device: str | None, kind: str) -> None:
    """The filter goes in front of the input, and the frames are put in order before ``fps`` picks from them."""
    golden = _golden()[f"{gpu}|{device}|{kind}|vulkan=False|skip=False|no_vaapi_dv5=False"]["args"]
    args = _argv(_case(gpu, device, kind, use_skip=False), packet_filter="PACKETS")["args"]

    at = args.index("-bsf:V:0")
    assert args[at : at + 3] == ["-bsf:V:0", "PACKETS", "-i"]
    del args[at : at + 2]
    vf = args.index("-vf") + 1
    assert args[vf] == f"{FRAMES_IN_ORDER_FILTER},{golden[vf]}"
    args[vf] = golden[vf]
    assert args == golden


def test_a_chapter_image_is_made_from_every_frame(tmp_path: Path) -> None:
    """It shows the frame at the chapter's own time, which can be one the preview runs skip."""
    frame = ChapterFrameArgs(1500, str(tmp_path / "chapter1.jpg"))

    assert "-skip_frame:v" not in _argv(_case(None, None, "sdr", use_skip=False), frame_args=frame)["args"]


def test_low_delay_is_left_off_when_no_keyframe_only_run_happens() -> None:
    """Dolby Vision profile 5 runs never skip frames, so the flag has nothing to ride on."""
    case = _case("NVIDIA", "cuda:0", DV5_PATH_LIBPLACEBO, init_vulkan=True, use_skip=True, low_delay=True)
    assert "-flags:v" not in _argv(case)["args"]


@pytest.mark.parametrize(
    ("gpu", "device"),
    [("INTEL", "/dev/dri/renderD128"), ("AMD", "/dev/dri/renderD129")],
)
def test_dv5_software_decode_adds_no_hardware_decode_on_the_retry_vendors(gpu: str, device: str | None) -> None:
    """The software retry of either vendor that makes it ends up with no ``-hwaccel``."""
    case = _case(gpu, device, DV5_PATH_LIBPLACEBO, init_vulkan=True, use_skip=False, no_dv5=True)
    args = _argv(case)["args"]
    assert "-hwaccel" not in args
    assert args[args.index("-threads:v") + 1] == "0"


def write_golden_file() -> None:
    """Rewrite the golden file from the runner this interpreter imports. Not part of the test suite.

    Run ``python -m tests.processing.test_ffmpeg_runner_golden_args`` from the root of a checkout whose runner is known
    good, and check ``ffmpeg_runner.__file__`` in the output is that checkout. Then diff the new fixture by eye against
    the previous one before staging it: every changed entry is a changed production ffmpeg command line.
    """
    GOLDEN.parent.mkdir(parents=True, exist_ok=True)
    GOLDEN.write_text(json.dumps({case_id: _argv(case) for case_id, case in sorted(CASES.items())}, indent=1) + "\n")
    print(f"wrote {len(CASES)} cases to {GOLDEN} from {ffmpeg_runner.__file__}")


if __name__ == "__main__":
    write_golden_file()
