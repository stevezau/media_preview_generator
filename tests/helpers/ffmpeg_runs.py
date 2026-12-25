"""The preview run harness: ``generate_images`` for real, with FFmpeg's boundary replaced, and what to assert after."""

import errno
import os
import signal
import subprocess
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import MagicMock, patch

from loguru import logger

from media_preview_generator.logging_config import _app_sink_filter
from media_preview_generator.processing import CodecNotSupportedError
from media_preview_generator.processing.ffmpeg_runner import create_ffmpeg_runner
from media_preview_generator.processing.generator import (
    PUBLISH_MIN_FRAME_RATIO,
    WorkingFolderError,
    clear_failures,
    failure_scope,
    generate_images,
    get_failures,
)
from media_preview_generator.processing.hwaccel import hwaccel_decode_args

INTERVAL_S = 10
DURATION_S = 1000
EXPECTED = DURATION_S // INTERVAL_S  # 100 thumbnails for a complete run
AT_RATIO = int(EXPECTED * PUBLISH_MIN_FRAME_RATIO)  # 95: exactly on the boundary
BELOW_RATIO = AT_RATIO - 1
NEARLY_ALL = EXPECTED - 1
STALL_KILLED = -9  # the stall watchdog's proc.kill()
FFMPEG_SIGNALLED = 255  # what FFmpeg itself exits with after a SIGTERM or SIGINT it handled
RAW_SIGTERM = -15  # a SIGTERM FFmpeg didn't handle, as Popen reports it
SHELL_SIGKILL = 137  # 128 + 9, as a wrapper shell reports it
IO_ERROR = 251  # AVERROR(EIO)
SELF_EXIT = 1
RAW_SIGINT = -signal.SIGINT
RAW_SIGSEGV = -signal.SIGSEGV  # a crash, as Popen reports it
RAW_SIGABRT = -signal.SIGABRT
SHELL_SIGSEGV = 128 + signal.SIGSEGV
SHELL_SIGBUS = 128 + signal.SIGBUS
# Exit 251 is also what a GPU decoder or an OpenCL filter's failure ends in; its stderr tells them from a disk.
HWACCEL_LINE = "[hevc @ 0x55a5] Failed to transfer data to output frame: -5."
OPENCL_LINE = "[Parsed_tonemap_opencl_2 @ 0x55a5] Failed to enqueue kernel: -5."
# What FFmpeg prints about OpenCL at -loglevel debug (the app's DEBUG log level) on a run that works: none of it is an
# error, so a plain I/O error next to it is still the disk's or the working folder's.
OPENCL_DEBUG_CHATTER = [
    "[OpenCL @ 0x5617a0] 1 OpenCL platforms found.",
    '[OpenCL @ 0x5617a0] 1 OpenCL devices found on platform "Intel(R) OpenCL Graphics".',
    "[OpenCL @ 0x5617a0] 0.0: Intel(R) OpenCL Graphics / Intel(R) Arc(TM) A380 Graphics",
    "[OpenCL @ 0x5617a0] QSV to OpenCL mapping not usable.",
    "[OpenCL @ 0x5617a0] Maximum supported image size 16384x16384.",
    "[OpenCL @ 0x5617a0] Format nv12 supported.",
    "Filter 'Parsed_tonemap_opencl_2' formats:",
    "  out[0] 'default': opencl",
    "[tonemap_opencl @ 0x7f3a10] Filter input: opencl, 3840x2160 (0).",
    "[in#0/matroska @ 0x5617a0] Error during demuxing: Input/output error",
]
# The folder the thumbnails go to refused a write. Real FFmpeg 8.1 lines (jellyfin-ffmpeg, a full tmpfs and a read-only
# mount); FFmpeg exits with AVERROR(errno) & 0xff.
FOLDER_FULL = 256 - errno.ENOSPC  # 228
FOLDER_READ_ONLY = 256 - errno.EROFS  # 226
SHELL_SIGABRT = 128 + signal.SIGABRT  # 134: what EDQUOT exits with too
FOLDER_FULL_STDERR = [
    "[vost#0:0/mjpeg @ 0x5edfed19cbc0] Error submitting a packet to the muxer: No space left on device",
    "[out#0/image2 @ 0x5edfed1ba180] Error muxing a packet",
    "[out#0/image2 @ 0x5edfed1ba180] Task finished with error code: -28 (No space left on device)",
    "[out#0/image2 @ 0x5edfed1ba180] Terminating thread with return code -28 (No space left on device)",
    "frame=   22 fps=2.2 q=2.0 Lsize=N/A time=00:03:40.00 bitrate=N/A speed=21.7x elapsed=0:00:10.14",
    "Conversion failed!",
]
FOLDER_READ_ONLY_STDERR = [
    "[image2 @ 0x619ec303d300] Could not open file : /work/frames/img-000001.jpg",
    "[vost#0:0/mjpeg @ 0x619ec3037bc0] Error submitting a packet to the muxer: Read-only file system",
    "[out#0/image2 @ 0x619ec3055180] Task finished with error code: -30 (Read-only file system)",
    "Conversion failed!",
]
# Stock FFmpeg 8.0.1 (Ubuntu) whose image2 muxer can't create a frame file: AVERROR(EIO) whatever the real error, so
# exit 251 and no errno text. A full btrfs, ZFS or XFS folder refuses the file itself this way, as does a read-only one.
CANT_OPEN_FRAME_STDERR = [
    "[image2 @ 0x5bd024a95f80] Could not open file : /work/frames/img-000001.jpg",
    "[vost#0:0/mjpeg @ 0x5bd024a96380] Error submitting a packet to the muxer: Input/output error",
    "[out#0/image2 @ 0x5bd024a95e80] Error muxing a packet",
    "[out#0/image2 @ 0x5bd024a95e80] Task finished with error code: -5 (Input/output error)",
    "[out#0/image2 @ 0x5bd024a95e80] Terminating thread with return code -5 (Input/output error)",
    "Conversion failed!",
]
OVER_QUOTA_LINE = (
    f"[out#0/image2 @ 0x5edfed1ba180] Task finished with error code: -{errno.EDQUOT} (Disk quota exceeded)"
)
OLD_FFMPEG_FULL_LINE = "av_interleaved_write_frame(): No space left on device"
# The app image's FFmpeg 8.1.2, run as a user that may not write the folder (chmod 555): exit AVERROR(EACCES) & 0xff and
# the errno's text on the output lines. A video that user may not read exits 243 too, saying so only about the input.
PERMISSION_DENIED = 256 - errno.EACCES  # 243
NOT_PERMITTED = 256 - errno.EPERM  # 255, also FFmpeg's own exit after a SIGTERM it handled
FOLDER_PERMISSION_DENIED_STDERR = [
    "[image2 @ 0x5c8427bd0480] Could not open file : /work/frames/img-000001.jpg",
    "[vost#0:0/mjpeg @ 0x5c8427bd0700] Error submitting a packet to the muxer: Permission denied",
    "[out#0/image2 @ 0x5c8427b9ae40] Error muxing a packet",
    "[out#0/image2 @ 0x5c8427b9ae40] Task finished with error code: -13 (Permission denied)",
    "[out#0/image2 @ 0x5c8427b9ae40] Terminating thread with return code -13 (Permission denied)",
    "Conversion failed!",
]
FOLDER_NOT_PERMITTED_STDERR = [
    line.replace("Permission denied", "Operation not permitted").replace("-13", "-1")
    for line in FOLDER_PERMISSION_DENIED_STDERR
]
VIDEO_PERMISSION_DENIED_STDERR = [
    "[in#0 @ 0x5f186b621c40] Error opening input: Permission denied",
    "Error opening input file /media/movie.mkv.",
    "Error opening input files: Permission denied",
]
# Mesa on a read-only root: about its shader cache, not the thumbnails; the run goes on fine.
MESA_SHADER_CACHE_LINE = "Failed to create //.cache for shader cache (Read-only file system)---disabling."
DEVICE_FOR = {None: None, "NVIDIA": "cuda:0", "AMD": "/dev/dri/renderD128", "INTEL": "/dev/dri/renderD128"}


@dataclass
class Outcome:
    result: object
    calls: list
    frames_left: list[str]
    failures: list[dict]
    warnings: list[str] = field(default_factory=list)
    # "LEVEL|message" for what the job's own log gets (INFO and up) and what app.log gets at the default INFO level.
    job_log: list[str] = field(default_factory=list)
    app_log: list[str] = field(default_factory=list)

    @property
    def tiers(self) -> list[str]:
        return [_tier(c) for c in self.calls]


def _tier(call: dict) -> str:
    if call.get("path_kind_override") == "sdr":
        return "dv-safe"
    if call.get("dv5_software_decode"):
        return "sw-libplacebo"
    return "primary"


def _write_frames(output_folder: str, n_frames: int) -> None:
    for i in range(1, n_frames + 1):
        with open(os.path.join(output_folder, f"img-{i:06d}.jpg"), "wb") as fh:
            fh.write(b"\xff\xd8\xff\xdb" + str(i).encode())


def _make_movie(ffmpeg: str, path: Path) -> None:
    """A real 20-second video for the tests that run real FFmpeg."""
    made = subprocess.run(
        [ffmpeg, "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=d=20:s=64x36:r=5"]
        + ["-c:v", "mpeg4", str(path)],
        capture_output=True,
        timeout=60,
    )
    assert made.returncode == 0, made.stderr


def _ffmpeg_script(attempts: list[tuple], output_folder: str, calls: list):
    """``create_ffmpeg_runner`` stand-in: attempt N writes ``attempts[N][1]`` distinct frames, exits ``[0]``
    and prints the optional ``[2]`` as stderr."""

    def factory(*, gpu=None, gpu_device_path=None, last_command=None, **_kwargs):
        def _run(use_skip=False, init_vulkan=False, **kwargs):
            rc, n_frames, *stderr = attempts[len(calls)]
            calls.append({"use_skip": use_skip, "init_vulkan": init_vulkan, **kwargs})
            if last_command is not None:
                # The decoder the real runner asks for: the worker's GPU's, none on the software Dolby Vision tier.
                software = kwargs.get("dv5_software_decode", False)
                decode = () if software else hwaccel_decode_args(gpu, gpu_device_path, keep_on_gpu=True).args
                last_command[:] = ["ffmpeg", *decode]
            _write_frames(output_folder, n_frames)
            return rc, 1.0, "10x", list(stderr)

        return _run

    return factory


def make_ffmpeg_run(mock_config, tmp_path):
    """The ``ffmpeg_run`` fixture: previews one file for real, with only the FFmpeg boundary replaced."""
    mock_config.plex_bif_frame_interval = INTERVAL_S

    def _generate(
        attempts,
        *,
        gpu=None,
        keyframe_gap=None,
        dv5=False,
        duration_s=DURATION_S,
        runner_factory=None,
        track_fields=None,
    ):
        calls: list = []
        out = str(tmp_path / "frames")
        os.makedirs(out, exist_ok=True)
        # Dolby Vision Profile 5 declares no PQ/HLG transfer, so it takes the libplacebo path (hardware Vulkan).
        track = MagicMock(
            hdr_format="Dolby Vision" if dv5 else None,
            transfer_characteristics=None,
            duration=duration_s * 1000 if duration_s else None,
            **(track_fields or {}),
        )
        warnings: list[str] = []
        job_log: list[str] = []
        app_log: list[str] = []
        sinks = [
            logger.add(lambda m: warnings.append(str(m)), level="WARNING", format="{level}|{message}"),
            logger.add(lambda m: job_log.append(str(m)), level="INFO", format="{level}|{message}"),
            logger.add(
                lambda m: app_log.append(str(m)),
                level="INFO",
                format="{level}|{message}",
                filter=_app_sink_filter("INFO", console=False),
            ),
        ]
        job_id = f"partial-output-{uuid.uuid4()}"
        try:
            with (
                failure_scope(job_id),
                patch("media_preview_generator.processing.generator.MediaInfo") as mock_mediainfo,
                patch(
                    "media_preview_generator.processing.generator._probe_max_keyframe_gap", return_value=keyframe_gap
                ),
                patch("media_preview_generator.processing.generator.display_turn", return_value=None),
                patch(
                    "media_preview_generator.gpu.vulkan_probe.get_vulkan_device_info",
                    return_value=MagicMock(device="Real GPU", is_software=False),
                ),
                patch(
                    "media_preview_generator.processing.ffmpeg_runner.create_ffmpeg_runner",
                    runner_factory or _ffmpeg_script(attempts, out, calls),
                ),
            ):
                mock_mediainfo.parse.return_value = MagicMock(video_tracks=[track])
                try:
                    result = generate_images(str(tmp_path / "movie.mkv"), out, gpu, DEVICE_FOR[gpu], mock_config)
                except (CodecNotSupportedError, WorkingFolderError) as exc:
                    result = exc
                failures = get_failures()
                clear_failures()
        finally:
            for sink in sinks:
                logger.remove(sink)
        frames_left = sorted(p for p in os.listdir(out) if p.endswith(".jpg"))
        return Outcome(result, calls, frames_left, failures, warnings, job_log, app_log)

    return _generate


def _job_logged(outcome: Outcome, *fragments: str) -> bool:
    """Whether the job's own log got a line with all the fragments (the runner's per-run lines go there, not to app.log)."""
    return any(line.startswith("INFO|") and all(f in line for f in fragments) for line in outcome.job_log)


def _warned(outcome: Outcome, *fragments: str) -> bool:
    return any(line.startswith("WARNING|") and all(f in line for f in fragments) for line in outcome.warnings)


def assert_published(outcome: Outcome, n_frames: int) -> None:
    assert not isinstance(outcome.result, Exception), f"expected a published preview, got {outcome.result!r}"
    success, image_count, *_ = outcome.result
    assert (success, image_count) == (True, n_frames)
    # The publisher re-reads the folder: every frame kept is renamed onto its timestamp.
    assert outcome.frames_left == [f"{k * INTERVAL_S:010d}.jpg" for k in range(n_frames)]
    assert outcome.failures == []


def assert_published_with_warning(outcome: Outcome, rc: int, n_frames: int) -> None:
    assert_published(outcome, n_frames)
    assert _warned(outcome, f"exited with code {rc}", f"writing {n_frames} ", "publishing them"), outcome.warnings


def assert_handed_to_cpu(outcome: Outcome) -> None:
    assert isinstance(outcome.result, CodecNotSupportedError), f"expected a CPU hand-off, got {outcome.result!r}"
    assert outcome.frames_left == [], "frames left on disk would be counted by the publisher"
    # A hand-off isn't a failed item: the same worker retries it on the CPU.
    assert outcome.failures == []


def assert_refused(outcome: Outcome) -> None:
    assert isinstance(outcome.result, WorkingFolderError), f"expected the folder's failure, got {outcome.result!r}"
    assert os.path.basename(outcome.result.filename) == "frames"
    assert outcome.frames_left == [], "frames left on disk would be counted by the publisher"
    # Nothing to retry on another device or tier: they write to the same folder.
    assert len(outcome.calls) == 1
    assert outcome.failures == []


def assert_failed(outcome: Outcome, rc: int) -> None:
    assert not isinstance(outcome.result, Exception), f"expected a failed item, got {outcome.result!r}"
    success, image_count, *_ = outcome.result
    assert (success, image_count) == (False, 0)
    assert outcome.frames_left == [], "frames left on disk would be counted by the publisher"
    assert [(f["exit_code"], f["worker_type"]) for f in outcome.failures] == [(rc, "CPU")]


def test_publish_ratio_is_ninety_five_percent():
    assert PUBLISH_MIN_FRAME_RATIO == 0.95


LEFT_ALONE_EXIT = 69  # what FFmpeg ends with once it has failed every packet of the file


def _runner(tmp_path, mock_config, gpu, device, **overrides):
    kwargs = dict(
        video_file=str(tmp_path / "movie.mkv"),
        output_folder=str(tmp_path / "frames"),
        gpu=gpu,
        gpu_device_path=device,
        config=mock_config,
        progress_callback=None,
        ffmpeg_threads_override=None,
        cancel_check=None,
        path_kind="sdr",
        libplacebo_vf=None,
        use_libplacebo=False,
        dv5_software_fallback=False,
        base_scale="scale=w=320:h=240:force_original_aspect_ratio=decrease",
        fps_filter="fps=fps=0.1:round=up:start_time=0",
        hdr10_zscale_chain="",
    )
    return create_ffmpeg_runner(**{**kwargs, **overrides})


def _fake_ffmpeg(stderr_lines: list[str], procs: list, exit_code: int = LEFT_ALONE_EXIT):
    """A ``Popen`` whose process prints ``stderr_lines``, runs for two polls, then exits ``exit_code`` unless
    terminated."""

    def popen(args, **kwargs):
        kwargs["stderr"].write("\n".join(stderr_lines) + "\n")
        kwargs["stderr"].flush()
        proc = MagicMock(pid=4242, returncode=None)
        polls_left = iter([None, None])

        def poll():
            if proc.returncode is None and next(polls_left, "exited") == "exited":
                proc.returncode = exit_code
            return proc.returncode

        def terminate():
            proc.returncode = FFMPEG_SIGNALLED  # FFmpeg's own exit code after a SIGTERM it handled

        proc.poll.side_effect = poll
        proc.terminate.side_effect = terminate
        procs.append(proc)
        return proc

    return popen


# Production stderr of an encrypted video track (exit 234 in ~20 ms), jellyfin-ffmpeg 8.1.2.
NO_DECODER_STDERR = [
    "[in#0 @ 0x64271d06af00] mov FourCC not found encv.",
    "[in#0 @ 0x64271d06af00] Unknown/unsupported AVCodecID V_QUICKTIME.",
    "[in#0/matroska,webm @ 0x64271d06af00] Could not find codec parameters for stream 0 "
    "(Video: none (encv / 0x76636E65), none, 1920x1080): unknown codec",
    "Input #0, matroska,webm, from 'movie.mkv':",
    "Metadata:",
    "encoder         : libebml v1.4.5 + libmatroska v1.7.1",
    "creation_time   : 2026-06-15T09:37:29.000000Z",
    "Duration: 00:42:03.18, start: 0.000000, bitrate: 10306 kb/s",
    "Stream #0:0: Video: none (encv / 0x76636E65), none, 1920x1080, SAR 1:1 DAR 16:9, 23.98 tbr, 1k tbn (default)",
    "Metadata:",
    "BPS             : 10242270",
    "DURATION        : 00:42:03.063000000",
    "NUMBER_OF_FRAMES: 60493",
    "NUMBER_OF_BYTES : 3230236810",
    "_STATISTICS_WRITING_APP: mkvmerge v97.0 ('You Don't Have A Clue') 64-bit",
    "_STATISTICS_WRITING_DATE_UTC: 2026-06-15 09:37:29",
    "_STATISTICS_TAGS: BPS DURATION NUMBER_OF_FRAMES NUMBER_OF_BYTES",
    "[vist#0:0/none @ 0x64271d086700] Decoding requested, but no decoder found for: none",
    "Error opening output file /tmp/frame_cache/frames-09c404b1d87b5255/img-%06d.jpg.",
    "Error opening output files: Invalid argument",
]
# The same file on a keyframe-only run (seen in production): with no decoder for the video nothing takes
# ``-skip_frame:v``, and FFmpeg stops on the leftover option at input open, before it says "no decoder found".
SKIP_OPTION_UNUSED = (
    "[in#0/matroska,webm @ 0x5caa7bd7ac40] Codec AVOption skip_frame:v (Rate Control Based Frame Skip) is not a "
    "decoding option."
)
BARE_SKIP_OPTION_UNUSED = (
    "[in#0/matroska,webm @ 0x5a4da9e2ad40] Codec AVOption skip_frame (Allow frame skipping) is not a decoding option."
)
NO_DECODER_KEYFRAME_STDERR = NO_DECODER_STDERR[:-3] + [
    "Stream #0:1(eng): Audio: aac (HE-AAC), 48000 Hz, stereo, fltp (default)",
    "Stream #0:2(eng): Subtitle: subrip (srt), start 4.796000",
    "[in#0/matroska,webm @ 0x5caa7bd7ac40] Codec AVOption threads:v (set the number of threads) has not been used "
    "for any stream. The most likely reason is either wrong type (e.g. a video option with no video streams) or "
    "that it is a private option of some decoder which was not actually used for any stream.",
    SKIP_OPTION_UNUSED,
    "Error opening input file movie.mkv.",
    "Error opening input files: Invalid argument",
]
VIDEO_STREAM_LINES = [NO_DECODER_STDERR[2], NO_DECODER_STDERR[8]]
# A file whose video decodes but whose *audio* codec FFmpeg doesn't know (production: av3a next to HEVC). "unknown
# codec" alone says nothing about the video, so it must not stop the CPU rerun.
UNKNOWN_AUDIO_CODEC = (
    "[in#0/mov,mp4,m4a,3gp,3g2,mj2 @ 0x5cd5d4e9ef40] Could not find codec parameters for stream 1 "
    "(Audio: none (av3a / 0x61337661), 48000 Hz, 6 channels, 384 kb/s): unknown codec"
)
NO_DECODER_EXIT = 234


def _make_integration_config(tmp_path):
    """Minimal Config mock matching what generate_images reads."""
    cfg = MagicMock()
    cfg.plex_bif_frame_interval = 2
    cfg.thumbnail_quality = 4
    cfg.tmp_folder = str(tmp_path)
    cfg.ffmpeg_path = "/usr/bin/ffmpeg"
    cfg.ffmpeg_threads = 2
    cfg.tonemap_algorithm = "hable"
    cfg.log_level = "INFO"
    cfg.server_display_name = None
    return cfg


def _wire_integration_mocks(
    *,
    mock_run,
    mock_popen,
    mock_mediainfo,
    mock_exists,
    mock_file,
    mock_glob,
    probe_stdout,
    temp_dir,
    duration_ms=None,
    image_count=None,
    mock_detect=None,
):
    """Set up the boundary mocks so generate_images runs end-to-end.

    ``subprocess.Popen`` plays both programs: ffprobe prints ``probe_stdout``, which the real
    ``_probe_max_keyframe_gap`` parses just like in production, and FFmpeg reports a clean rc=0 single-call run.

    ``duration_ms`` decides which probe mode runs: ``None`` leaves MediaInfo
    without a usable duration, so the probe falls back to the whole-file
    scan; a real value long enough to sample puts it in sampled mode
    (discussion #283).
    """
    mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

    mock_info = MagicMock()
    mock_info.video_tracks = [MagicMock(hdr_format=None, duration=duration_ms)]
    mock_mediainfo.parse.return_value = mock_info

    mock_proc = MagicMock()
    # Two None/0 cycles so the validator-retry test gets a fresh poll
    # sequence for its second FFmpeg pass without StopIteration.
    mock_proc.poll.side_effect = [None, 0, None, 0]
    mock_proc.returncode = 0
    ffprobe_proc = MagicMock(returncode=0)
    ffprobe_proc.communicate.return_value = (probe_stdout, "")
    mock_popen.side_effect = lambda args, **_: ffprobe_proc if Path(args[0]).name == "ffprobe" else mock_proc

    mock_exists.return_value = True
    mock_file.return_value.readlines.return_value = []
    if mock_detect is not None:
        mock_detect.return_value = False

    # By default a complete run's worth of thumbnails, so the #445 short-pass check sees a full fast pass: the runtime
    # over the integration config's 2 s interval, or two when the runtime is unknown.
    count = image_count if image_count is not None else (max(2, round(duration_ms / 1000 / 2)) if duration_ms else 2)
    images = [f"{temp_dir}/img-{i:06d}.jpg" for i in range(1, count + 1)]
    renamed = [f"{temp_dir}/{i * 2:010d}.jpg" for i in range(count)]

    def glob_side_effect(pattern):
        if "img*.jpg" in pattern or "img-*.jpg" in pattern:
            return images
        if pattern.endswith("*.jpg"):
            return renamed
        return []

    mock_glob.side_effect = glob_side_effect
