"""The decode command, parsing frames, keyframe thinning and how far a file can be read."""

from __future__ import annotations

import io
import queue
import threading
import time

import pytest

from media_preview_generator.markers.credits import frames
from media_preview_generator.markers.credits.frames import (
    DecodeCancelledError,
    DecodeTimeoutError,
    KeyframeThinning,
)
from media_preview_generator.media.ffprobe import (
    MediaProbe,
    ProbeError,
    ProbeStalledError,
    ProbeTimeoutError,
    VideoPacket,
    VideoPackets,
)
from tests.markers.credits.frames_helpers import FF, MOVIE
from tests.markers.credits.helpers import RENDER

# Imported before ``tests/markers/conftest.py`` fakes it for every test: these are its own tests.
readable_video_s = frames.readable_video_s


TAIL = ["-an", "-sn", "-dn", "-fps_mode", "passthrough"]


class TestCommand:
    # Every path scales the same way: the decoded frame, whole, through one software scaler taking the nearest pixel
    # (flags=neighbor). A GPU scaler of its own (scale_cuda, scale_vaapi) or swscale's default bicubic blurs text only a
    # few pixels tall differently on each vendor, and credits found on NVIDIA were lost on Intel and the CPU.
    CUDA = ["-hwaccel", "cuda", "-hwaccel_device", "1", "-hwaccel_output_format", "cuda"]
    VAAPI = ["-hwaccel", "vaapi", "-hwaccel_device", RENDER, "-hwaccel_output_format", "vaapi", "-extra_hw_frames", "8"]

    def test_nvidia_keyframes_of_the_tail(self):
        cmd, hw = frames.decode_command(
            FF,
            MOVIE,
            start_s=5100.0,
            length_s=None,
            keyframes_only=True,
            fps=None,
            gpu="NVIDIA",
            gpu_device_path="cuda:1",
            download_format="nv12",
        )
        assert hw is True
        assert cmd == [FF, "-nostdin", "-hide_banner", "-loglevel", "info", *self.CUDA,
                       "-skip_frame", "nokey", "-ss", "5100.000", "-copyts", "-i", MOVIE, *TAIL,
                       "-vf", "hwdownload,format=nv12,setparams=color_trc=bt709,scale=320:180:flags=neighbor,format=nv12,showinfo",
                       "-f", "rawvideo", "-"]  # fmt: skip

    def test_the_dense_section_decode_skips_non_reference_frames(self):
        cmd, _ = frames.decode_command(
            FF, MOVIE, start_s=7000.0, length_s=300.0, keyframes_only=False, fps=0.5, gpu=None, gpu_device_path=None,
            skip_non_ref=True,
        )  # fmt: skip
        assert cmd == [FF, "-nostdin", "-hide_banner", "-loglevel", "info", "-skip_frame", "noref",
                       "-ss", "7000.000", "-t", "300.000", "-copyts", "-i", MOVIE, *TAIL,
                       "-vf", "fps=0.5,setparams=color_trc=bt709,scale=320:180:flags=neighbor,format=nv12,showinfo",
                       "-f", "rawvideo", "-"]  # fmt: skip

    def test_the_keyframe_pass_keeps_nokey_whatever_skip_non_ref_says(self):
        cmd, _ = frames.decode_command(
            FF, MOVIE, start_s=5100.0, length_s=None, keyframes_only=True, fps=None, gpu=None, gpu_device_path=None,
            skip_non_ref=True,
        )  # fmt: skip
        assert cmd[cmd.index("-skip_frame") + 1] == "nokey"
        assert cmd.count("-skip_frame") == 1

    def test_vaapi_refine_window_at_1_fps_of_a_10_bit_stream(self):
        # fps=1 picks the frames while they are still GPU surfaces: only those are downloaded, in the stream's own
        # format (P010 for 10-bit), and the scaler converts to the 8-bit luma text detection reads. On VAAPI a GPU
        # copy stands before the download (test_a_vaapi_download_never_takes_a_decoder_surface).
        cmd, hw = frames.decode_command(
            FF,
            MOVIE,
            start_s=5680.5,
            length_s=21.0,
            keyframes_only=False,
            fps=1,
            gpu="INTEL",
            gpu_device_path=RENDER,
            download_format="p010le",
        )
        assert hw is True
        assert cmd == [FF, "-nostdin", "-hide_banner", "-loglevel", "info", *self.VAAPI,
                       "-ss", "5680.500", "-t", "21.000", "-copyts", "-i", MOVIE, *TAIL,
                       "-vf", f"fps=1,{self.VAAPI_COPY},hwdownload,format=p010le,"
                              "setparams=color_trc=bt709,scale=320:180:flags=neighbor,format=nv12,showinfo",
                       "-f", "rawvideo", "-"]  # fmt: skip

    VAAPI_COPY = "scale_vaapi=out_chroma_location=left"

    @pytest.mark.parametrize("fps", [None, 1, 2], ids=["keyframes", "refine", "end-picture"])
    @pytest.mark.parametrize("download_format", ["nv12", "p010le"], ids=["8-bit", "10-bit"])
    @pytest.mark.parametrize(("gpu", "device"), [("INTEL", RENDER), ("AMD", "/dev/dri/renderD129")])
    def test_a_vaapi_download_never_takes_a_decoder_surface(self, gpu, device, download_format, fps):
        # Seen in production on an Intel iGPU: 54 credit reads fell back to the CPU on ffmpeg's exit 251 (46 H.264, 7 of
        # 7 AV1). hwdownload's sync of a decoder surface failed there ("Failed to sync surface: 1 (operation failed)" or
        # "34 (HW busy now)"): 15 of 16 runs of an AV1 keyframe pass, 16 of 30 of an H.264 1 fps window. Behind a VAAPI
        # filter, as in previews, 0 of 40 each, and the frames are the same bytes (H.264 8-bit, HEVC and AV1 10-bit).
        cmd, hw = frames.decode_command(FF, MOVIE, start_s=5680.5, length_s=21.0, keyframes_only=fps is None, fps=fps,
                                        gpu=gpu, gpu_device_path=device, download_format=download_format)  # fmt: skip
        picked = f"fps={fps}," if fps else ""
        assert hw is True
        assert cmd[cmd.index("-vf") + 1] == (
            f"{picked}{self.VAAPI_COPY},hwdownload,format={download_format},"
            "setparams=color_trc=bt709,scale=320:180:flags=neighbor,format=nv12,showinfo"
        )

    @pytest.mark.parametrize(
        ("gpu", "device", "download_format", "fps", "video_filter"),
        [
            # CUDA's download never failed this way (1,368 production reads): its chain is as it was.
            ("NVIDIA", "cuda:0", "nv12", None, "hwdownload,format=nv12,setparams=color_trc=bt709,scale=320:180:flags=neighbor,format=nv12"),
            ("NVIDIA", "cuda:0", "nv12", 1, "fps=1,hwdownload,format=nv12,setparams=color_trc=bt709,scale=320:180:flags=neighbor,format=nv12"),
            ("NVIDIA", "cuda:0", "p010le", 2,
             "fps=2,hwdownload,format=p010le,setparams=color_trc=bt709,scale=320:180:flags=neighbor,format=nv12"),
            # Frames ffmpeg downloads itself are never surfaces in the graph: no VAAPI filter could take them.
            ("INTEL", RENDER, None, None, "setparams=color_trc=bt709,scale=320:180:flags=neighbor,format=nv12"),
            ("INTEL", RENDER, None, 1, "fps=1,setparams=color_trc=bt709,scale=320:180:flags=neighbor,format=nv12"),
            ("INTEL", RENDER, None, 0.5, "fps=0.5,setparams=color_trc=bt709,scale=320:180:flags=neighbor,format=nv12"),
            ("NVIDIA", "cuda:0", "nv12", 0.5,
             "fps=0.5,hwdownload,format=nv12,setparams=color_trc=bt709,scale=320:180:flags=neighbor,format=nv12"),
            ("AMD", RENDER, None, 1, "fps=1,setparams=color_trc=bt709,scale=320:180:flags=neighbor,format=nv12"),
            ("ARM", RENDER, "nv12", 1, "fps=1,setparams=color_trc=bt709,scale=320:180:flags=neighbor,format=nv12"),
            ("INTEL", None, "nv12", 1, "fps=1,setparams=color_trc=bt709,scale=320:180:flags=neighbor,format=nv12"),
            ("APPLE", None, "nv12", 1, "fps=1,setparams=color_trc=bt709,scale=320:180:flags=neighbor,format=nv12"),
            (None, None, "nv12", 1, "fps=1,setparams=color_trc=bt709,scale=320:180:flags=neighbor,format=nv12"),
        ],
        ids=["cuda-keyframes", "cuda-refine", "cuda-end-picture-10-bit", "intel-unknown-format-keyframes",
             "intel-unknown-format", "intel-sections", "cuda-sections", "amd-unknown-format", "other-vaapi-node", "intel-without-device", "apple", "cpu"],
    )  # fmt: skip
    def test_no_vaapi_copy_anywhere_else(self, gpu, device, download_format, fps, video_filter):
        cmd, _ = frames.decode_command(FF, MOVIE, start_s=5680.5, length_s=21.0, keyframes_only=fps is None, fps=fps,
                                       gpu=gpu, gpu_device_path=device, download_format=download_format)  # fmt: skip
        assert cmd[cmd.index("-vf") + 1] == f"{video_filter},showinfo"

    @pytest.mark.parametrize(
        ("gpu", "device", "download_format", "hw_args", "hw"),
        [
            (None, None, "nv12", [], False),
            (None, None, None, [], False),
            ("INTEL", None, "nv12", [], False),
            ("APPLE", "videotoolbox", "nv12", ["-hwaccel", "videotoolbox"], True),
            # Only CUDA and the VAAPI GPUs keep their surfaces for the graph to download: other VAAPI nodes decode on
            # the GPU and ffmpeg downloads each frame itself (no -hwaccel_output_format).
            ("ARM", RENDER, "nv12", ["-hwaccel", "vaapi", "-hwaccel_device", RENDER], True),
            ("VIDEOCORE", RENDER, "nv12", ["-hwaccel", "vaapi", "-hwaccel_device", RENDER], True),
            ("UNKNOWN", RENDER, "nv12", ["-hwaccel", "vaapi", "-hwaccel_device", RENDER], True),
            # A stream whose surfaces' format isn't known (4:2:2, 4:4:4, 12-bit, a failed probe): hwdownload would
            # need it named, so ffmpeg downloads each frame itself, as on any other GPU.
            ("NVIDIA", "cuda:0", None, ["-hwaccel", "cuda", "-hwaccel_device", "0"], True),
            ("INTEL", RENDER, None, ["-hwaccel", "vaapi", "-hwaccel_device", RENDER], True),
            ("AMD", RENDER, None, ["-hwaccel", "vaapi", "-hwaccel_device", RENDER], True),
        ],
        ids=["cpu", "cpu-unknown-format", "intel-without-device", "apple", "arm", "videocore", "unknown",
             "cuda-unknown-format", "intel-unknown-format", "amd-unknown-format"],
    )  # fmt: skip
    def test_software_scaling_cells(self, gpu, device, download_format, hw_args, hw):
        cmd, active = frames.decode_command(FF, MOVIE, start_s=0.0, length_s=None, keyframes_only=True, fps=None,
                                            gpu=gpu, gpu_device_path=device, download_format=download_format)  # fmt: skip
        assert active is hw
        assert cmd == [FF, "-nostdin", "-hide_banner", "-loglevel", "info", *hw_args,
                       "-skip_frame", "nokey", "-ss", "0.000", "-copyts", "-i", MOVIE, *TAIL,
                       "-vf", "setparams=color_trc=bt709,scale=320:180:flags=neighbor,format=nv12,showinfo", "-f", "rawvideo", "-"]  # fmt: skip

    @pytest.mark.parametrize(
        ("gpu", "device", "download_format", "hw_args"),
        [
            ("AMD", "/dev/dri/renderD129", "nv12", ["-hwaccel", "vaapi", "-hwaccel_device", "/dev/dri/renderD129", "-hwaccel_output_format", "vaapi"]),
            ("INTEL", RENDER, "p010le", ["-hwaccel", "vaapi", "-hwaccel_device", RENDER, "-hwaccel_output_format", "vaapi"]),
            ("NVIDIA", None, "p010le", ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]),
            ("NVIDIA", "cuda:0", "nv12", ["-hwaccel", "cuda", "-hwaccel_device", "0", "-hwaccel_output_format", "cuda"]),
        ],
        ids=["amd", "intel-10-bit", "cuda-without-index-10-bit", "cuda"],
    )  # fmt: skip
    def test_gpu_download_cells(self, gpu, device, download_format, hw_args):
        # Spare surfaces for the frames the graph holds while it downloads them, on VAAPI: a 4K VAAPI decode failed
        # without them. CUDA never needed them (its scale_cuda chain held more frames than hwdownload alone does), and
        # each is a full-size NVDEC surface.
        cmd, active = frames.decode_command(FF, MOVIE, start_s=12.25, length_s=None, keyframes_only=True, fps=None,
                                            gpu=gpu, gpu_device_path=device, download_format=download_format)  # fmt: skip
        spare = [] if gpu == "NVIDIA" else ["-extra_hw_frames", "8"]
        copy = "" if gpu == "NVIDIA" else f"{self.VAAPI_COPY},"
        assert active is True
        assert cmd == [FF, "-nostdin", "-hide_banner", "-loglevel", "info", *hw_args, *spare,
                       "-skip_frame", "nokey", "-ss", "12.250", "-copyts", "-i", MOVIE, *TAIL,
                       "-vf", f"{copy}hwdownload,format={download_format},setparams=color_trc=bt709,scale=320:180:flags=neighbor,format=nv12,"
                              "showinfo",
                       "-f", "rawvideo", "-"]  # fmt: skip

    @pytest.mark.parametrize(
        ("gpu", "device", "fps", "video_filter"),
        [
            (
                "NVIDIA",
                "cuda:0",
                None,
                "hwdownload,format=nv12,setparams=color_trc=bt709,scale=640:360:flags=neighbor,format=nv12",
            ),
            (
                "INTEL",
                RENDER,
                None,
                "scale_vaapi=out_chroma_location=left,hwdownload,format=nv12,setparams=color_trc=bt709,scale=640:360:flags=neighbor,format=nv12",
            ),
            (None, None, None, "setparams=color_trc=bt709,scale=640:360:flags=neighbor,format=nv12"),
            (
                "NVIDIA",
                "cuda:0",
                1,
                "fps=1,hwdownload,format=nv12,setparams=color_trc=bt709,scale=640:360:flags=neighbor,format=nv12",
            ),
            (
                "INTEL",
                RENDER,
                1,
                "fps=1,scale_vaapi=out_chroma_location=left,hwdownload,format=nv12,"
                "setparams=color_trc=bt709,scale=640:360:flags=neighbor,format=nv12",
            ),
            (None, None, 1, "fps=1,setparams=color_trc=bt709,scale=640:360:flags=neighbor,format=nv12"),
        ],
        ids=["nvidia", "vaapi", "cpu", "nvidia-refine", "vaapi-refine", "cpu-refine"],
    )
    def test_a_scale_of_2_decodes_every_frame_at_640x360(self, gpu, device, fps, video_filter):
        # The larger read of a tail whose 320x180 frames gave no answer: the same command with only the frame's size
        # doubled, on every path.
        window = {"start_s": 5100.0, "length_s": None, "keyframes_only": fps is None, "fps": fps, "gpu": gpu,
                  "gpu_device_path": device, "download_format": "nv12"}  # fmt: skip
        cmd, _ = frames.decode_command(FF, MOVIE, **window, scale=2)
        plain, _ = frames.decode_command(FF, MOVIE, **window)
        vf = cmd.index("-vf") + 1
        assert cmd[vf] == f"{video_filter},showinfo"
        assert cmd[:vf] + cmd[vf + 1 :] == plain[:vf] + plain[vf + 1 :]

    @pytest.mark.parametrize(
        ("gpu", "device", "ffmpeg_threads", "threads"),
        [
            ("NVIDIA", "cuda:1", 3, ["-threads", "3", "-filter_threads", "3"]),
            ("INTEL", RENDER, 3, ["-threads", "3", "-filter_threads", "3"]),
            ("NVIDIA", "cuda:1", None, []),
            ("NVIDIA", "cuda:1", 0, []),
            (None, None, None, []),
            (None, None, 3, []),
        ],
        ids=["gpu-worker-3", "vaapi-worker-3", "gpu-worker-no-value", "gpu-worker-0", "cpu-worker",
             "cpu-decode-on-a-gpu-worker"],
    )  # fmt: skip
    def test_a_gpu_workers_own_ffmpeg_threads_cap_its_decode_as_previews_do(self, gpu, device, ffmpeg_threads, threads):
        # Previews cap a GPU worker's FFmpeg at its GPU's ffmpeg_threads (-threads and -filter_threads) and leave every
        # CPU decode, a GPU worker's CPU rerun included, at FFmpeg's own count. 0 or no value is no cap there too.
        cmd, _ = frames.decode_command(FF, MOVIE, start_s=5100.0, length_s=None, keyframes_only=True, fps=None,
                                       gpu=gpu, gpu_device_path=device, download_format="nv12",
                                       ffmpeg_threads=ffmpeg_threads)  # fmt: skip
        assert cmd[:5] == [FF, "-nostdin", "-hide_banner", "-loglevel", "info"]
        assert cmd[5 : 5 + len(threads)] == threads
        assert cmd.count("-threads") == cmd.count("-filter_threads") == (1 if threads else 0)

    GPU_DOWNLOAD = "hwdownload,format=nv12,setparams=color_trc=bt709,scale=320:180:flags=neighbor,format=nv12"
    VAAPI_DOWNLOAD = f"{VAAPI_COPY},{GPU_DOWNLOAD}"
    CPU_SCALE = "setparams=color_trc=bt709,scale=320:180:flags=neighbor,format=nv12"

    # A packet drop is an input option (before -i): as a filter after the decoder, every frame would still be decoded.
    # V:0 is the stream the stride was measured on (ffmpeg may decode another). The comma is escaped for ffmpeg's
    # bitstream filter list, not for a shell: argv never goes through one. One -bsf:V:0 per command: a second would
    # replace the first. noise drops a packet whose expression is non-zero, and both terms are 0 or more, so the sum
    # drops what either term drops.
    PACKET_DROPS = {
        (None, False): None,
        (48, False): r"noise=drop=mod(n\,48)",
        (None, True): "noise=drop=not(key)",
        (48, True): r"noise=drop=not(key)+mod(n\,48)",
    }

    @pytest.mark.parametrize(("keep_every", "drop_non_key"), list(PACKET_DROPS), ids=["plain", "intra-only", "vp9",
                                                                                       "vp9-intra-only"])  # fmt: skip
    @pytest.mark.parametrize(
        ("gpu", "device", "hw_args", "scale"),
        [
            (None, None, [], CPU_SCALE),
            ("NVIDIA", "cuda:0", ["-hwaccel", "cuda", "-hwaccel_device", "0", "-hwaccel_output_format", "cuda"], GPU_DOWNLOAD),
            ("INTEL", RENDER, ["-hwaccel", "vaapi", "-hwaccel_device", RENDER, "-hwaccel_output_format", "vaapi", "-extra_hw_frames", "8"], VAAPI_DOWNLOAD),
        ],
        ids=["cpu", "cuda", "vaapi"],
    )  # fmt: skip
    @pytest.mark.parametrize("keyframe_pass", [True, False], ids=["keyframe-pass", "refine"])
    def test_every_packet_drop_cell_builds_its_own_argv(self, keep_every, drop_non_key, gpu, device, hw_args, scale,
                                                        keyframe_pass):  # fmt: skip
        # The whole matrix: VP9 or not × intra-only or not × CPU or GPU × keyframe pass or 1 fps refine. The detector
        # never passes a drop to a refine decode (test_detector); these refine rows pin that the command itself adds
        # nothing it wasn't asked for.
        window = (
            {"start_s": 5100.0, "length_s": None, "keyframes_only": True, "fps": None}
            if keyframe_pass
            else {"start_s": 5680.0, "length_s": 21.0, "keyframes_only": False, "fps": 1}
        )
        cmd, _ = frames.decode_command(FF, MOVIE, **window, gpu=gpu, gpu_device_path=device, keep_every=keep_every,
                                       drop_non_key=drop_non_key, download_format="nv12")  # fmt: skip
        bsf = self.PACKET_DROPS[(keep_every, drop_non_key)]
        seek = ["-skip_frame", "nokey", "-ss", "5100.000"] if keyframe_pass else ["-ss", "5680.000", "-t", "21.000"]
        video_filter = f"{scale},showinfo" if keyframe_pass else f"fps=1,{scale},showinfo"
        assert cmd == [FF, "-nostdin", "-hide_banner", "-loglevel", "info", *hw_args,
                       *(["-bsf:V:0", bsf] if bsf else []), *seek, "-copyts", "-i", MOVIE, *TAIL,
                       "-vf", video_filter, "-f", "rawvideo", "-"]  # fmt: skip
        assert cmd.count("-bsf:V:0") == (1 if bsf else 0)

    @pytest.mark.parametrize(
        ("duration_ms", "tail_s", "expected"),
        [(6_000_000, 900.0, 5100.0), (1_320_000, 450.0, 870.0), (300_000, 450.0, 0.0), (600_000, 900.0, 0.0),
         (6_000_000, 1800.0, 4200.0), (1_320_000, 300.0, 1020.0)],
    )  # fmt: skip
    def test_tail_start(self, duration_ms, tail_s, expected):
        assert frames.tail_start_s(duration_ms, tail_s=tail_s) == expected

    @pytest.mark.parametrize(
        ("is_episode", "tv_s", "movie_s", "expected"),
        [
            # Automatic is what it has always been: 450 s an episode, 900 s a movie or a file of unknown kind.
            (True, None, None, 450.0),
            (False, None, None, 900.0),
            # A window applies to its own kind only.
            (True, 600, None, 600.0),
            (False, 600, None, 900.0),
            (True, None, 1800, 450.0),
            (False, None, 1800, 1800.0),
            (True, 300, 1800, 300.0),
            (False, 300, 1800, 1800.0),
        ],
    )
    def test_tail_length_follows_the_window_for_the_files_kind(self, is_episode, tv_s, movie_s, expected):
        assert frames.tail_length_s(is_episode=is_episode, tv_s=tv_s, movie_s=movie_s) == expected

    @pytest.mark.parametrize(
        ("is_episode", "duration_min", "expected"),
        [
            (False, 120, 900.0),  # a tenth is 12 min: 15 min stays
            (False, 180, 1080.0),  # a tenth is 18 min, longer than 15
            (True, 22, 450.0),
            (True, 90, 540.0),  # a tenth is 9 min, longer than 7.5
        ],
    )
    def test_automatic_tail_is_at_least_a_tenth_of_the_file(self, is_episode, duration_min, expected):
        assert frames.tail_length_s(is_episode=is_episode, duration_ms=duration_min * 60_000) == expected

    def test_a_chosen_window_ignores_the_files_length(self):
        assert frames.tail_length_s(is_episode=False, duration_ms=180 * 60_000, movie_s=600) == 600.0


class TestReadFrames:
    def test_the_end_marker_waits_for_room_however_slow_the_consumer_is(self, monkeypatch):
        # Directly pins the reader's half of the end-of-stream contract: with a queue too small for the stream and a
        # consumer that takes longer than any put timeout, every frame and the end marker still arrive.
        monkeypatch.setattr(frames, "_POLL_S", 0.02)
        stream = io.BytesIO(b"".join(bytes([value]) * (320 * 180 * 3 // 2) for value in (1, 2, 3)))
        items: queue.Queue = queue.Queue(maxsize=1)
        stop = threading.Event()
        reader = threading.Thread(target=frames._read_frames, args=(stream, items, stop), daemon=True)
        reader.start()
        drained = []
        try:
            for _ in range(4):
                time.sleep(0.2)  # ten put timeouts: the queue is full each time the reader has more to put
                drained.append(items.get(timeout=5))
        finally:
            stop.set()
        assert [d[0] for d in drained[:3]] == [1, 2, 3]
        assert drained[3] is frames._END
        reader.join(timeout=5)
        assert not reader.is_alive()


def _packets(count: int, *, fps: float = 24.0, start_s: float = 0.0, keyframe: bool = True) -> list[VideoPacket]:
    return [VideoPacket(round(start_s + i / fps, 6), keyframe) for i in range(count)]


class TestKeyframeThinning:
    @pytest.fixture
    def probed(self, monkeypatch):
        """Every packet probe's arguments; it answers ``probed.codec`` and ``probed.packets`` (or raises
        ``probed.error``)."""

        class Probed(list):
            codec: str | None = "h264"
            pix_fmt: str | None = None
            turned: bool = False
            packets: list[VideoPacket] = []
            error: Exception | None = None

        calls = Probed()

        def video_packets(path, **kwargs):
            calls.append({"path": path, **kwargs})
            if calls.error:
                raise calls.error
            return VideoPackets(calls.codec, tuple(calls.packets), calls.pix_fmt, calls.turned)

        monkeypatch.setattr(frames, "video_packets", video_packets)
        return calls

    @pytest.mark.parametrize(
        ("fps", "stride"),
        [(24.0, 48), (24000 / 1001, 48), (25.0, 50), (30000 / 1001, 60), (50.0, 100), (60.0, 120), (1.0, 2)],
    )
    def test_an_intra_only_stream_keeps_one_packet_per_two_seconds(self, probed, fps, stride):
        probed.packets = _packets(
            24, fps=fps, start_s=30000.0
        )  # a recording's PCR base changes nothing: only gaps count
        assert frames.keyframe_thinning(MOVIE, FF) == KeyframeThinning(stride, False)
        # The ffprobe beside the configured ffmpeg, 24 packets, the probe's short bound: handing ffprobe the ffmpeg
        # binary or its 60 s default would only show up in production.
        assert probed == [{"path": MOVIE, "ffprobe": frames.ffprobe_path_for(FF), "packets": 24, "timeout_s": 30.0}]

    def test_the_millisecond_times_of_a_matroska_file_give_the_same_stride(self, probed):
        # Matroska stores milliseconds: 24 fps reads 0, 42, 83, 125 … ms, gaps of 41 and 42.
        probed.packets = [VideoPacket(round(i / 24, 3), True) for i in range(24)]
        assert frames.keyframe_thinning(MOVIE, FF).keep_every == 48

    def test_packets_out_of_order_or_repeated_or_without_a_time_still_give_the_frame_interval(self, probed):
        packets = _packets(26)
        probed.packets = [packets[1], packets[0], *packets[2:10], VideoPacket(None, True), *packets[10:22], packets[21]]
        assert len(probed.packets) == 24
        assert frames.keyframe_thinning(MOVIE, FF).keep_every == 48
        probed.packets = packets[23::-1]  # listed last to first: every gap between neighbours is negative
        assert frames.keyframe_thinning(MOVIE, FF).keep_every == 48

    def test_one_jump_in_the_times_leaves_the_frame_interval_alone(self, probed):
        # A timestamp discontinuity (a splice, a dropped run of frames) among the packets: the typical gap is the
        # frame interval, where an average over them would read one frame per half second.
        probed.packets = [*_packets(12), *_packets(12, start_s=10.0)]
        assert frames.keyframe_thinning(MOVIE, FF).keep_every == 48

    NORMAL_GOP = [VideoPacket(0.0, True), *_packets(23, start_s=1 / 24, keyframe=False)]

    @pytest.mark.parametrize(
        ("codec", "drop_non_key"),
        [("vp9", True), ("h264", False), ("hevc", False), ("av1", False), ("vp8", False), ("mpeg2video", False),
         ("mpeg4", False), ("vc1", False), ("mjpeg", False), (None, False)],
    )  # fmt: skip
    @pytest.mark.parametrize(("intra_only", "keep_every"), [(False, None), (True, 48)], ids=["gop", "intra-only"])
    def test_only_vp9_drops_its_non_key_packets_and_the_stride_is_decided_apart(self, probed, codec, drop_non_key,
                                                                               intra_only, keep_every):  # fmt: skip
        # VP9's decoder never reads -skip_frame (every hwaccel decodes inside it); every other decoder honours it, so
        # its command stays the plain one (measured per codec). The codec comes from the one ffprobe
        # that reads the packets: no second process per file.
        probed.codec = codec
        probed.packets = _packets(24) if intra_only else self.NORMAL_GOP
        assert frames.keyframe_thinning(MOVIE, FF) == KeyframeThinning(keep_every, drop_non_key)
        assert len(probed) == 1

    @pytest.mark.parametrize(
        ("pix_fmt", "download_format"),
        [("yuv420p", "nv12"), ("nv12", "nv12"), ("yuv420p10le", "p010le"), ("p010le", "p010le"),
         # MJPEG's full-range 4:2:0: VAAPI's JPEG surfaces aren't reliably NV12, so ffmpeg downloads them itself.
         ("yuvj420p", None), ("yuv422p10le", None), ("yuv444p", None), ("yuv420p12le", None), ("gray", None),
         (None, None)],
    )  # fmt: skip
    def test_the_stream_names_the_format_its_gpu_surfaces_are_downloaded_in(self, probed, pix_fmt, download_format):
        # CUDA and VAAPI decode 8-bit 4:2:0 into NV12 surfaces and 10-bit 4:2:0 into P010; hwdownload has to be told
        # which. Anything else is left to ffmpeg to download (``frames.decode_command``). Read from the same ffprobe
        # as the packets: no second process per file.
        probed.pix_fmt, probed.packets = pix_fmt, self.NORMAL_GOP
        assert frames.keyframe_thinning(MOVIE, FF) == KeyframeThinning(None, False, download_format)
        assert len(probed) == 1

    @pytest.mark.parametrize("pix_fmt", ["yuv420p", "yuv420p10le"])
    def test_a_stream_ffmpeg_shows_turned_is_downloaded_by_ffmpeg(self, probed, pix_fmt):
        # FFmpeg turns and mirrors frames in memory but not GPU surfaces: downloaded by ffmpeg, a GPU's frames of a
        # phone's portrait (or mirrored) video are read as the CPU reads them.
        probed.pix_fmt, probed.packets, probed.turned = pix_fmt, self.NORMAL_GOP, True
        assert frames.keyframe_thinning(MOVIE, FF) == KeyframeThinning(None, False, None)

    def test_a_short_vp9_stream_still_drops_its_non_key_packets(self, probed):
        # Too few packets to call it intra-only says nothing about its decoder.
        probed.codec, probed.packets = "vp9", self.NORMAL_GOP[:10]
        assert frames.keyframe_thinning(MOVIE, FF) == KeyframeThinning(None, True)

    @pytest.mark.parametrize(
        "packets",
        [
            [VideoPacket(0.0, True), *_packets(23, start_s=1 / 24, keyframe=False)],  # a normal stream: one keyframe
            [*_packets(23), VideoPacket(23 / 24, False)],  # one frame that isn't a keyframe is enough
            _packets(23),  # too short to tell (and to take long, read in full)
            [],  # no video stream
            [VideoPacket(None, True)] * 24,  # no times: no frame interval to step by
            [VideoPacket(5.0, True)] * 24,  # one time for all: no frame interval either
            _packets(24, fps=0.5),  # a frame every 2 s already: a stride of 1 is no stride
            _packets(24, fps=0.4),  # sparser still (the stride would round to 1)
        ],
        ids=["normal-gop", "one-non-key", "too-short", "no-video", "no-times", "one-time", "stride-1", "sparser"],
    )
    def test_anything_else_is_read_the_ordinary_way(self, probed, packets):
        probed.packets = packets
        assert frames.keyframe_thinning(MOVIE, FF) == KeyframeThinning(None, False)

    def test_packets_that_cant_be_read_leave_the_file_read_the_ordinary_way(self, probed, loguru_caplog):
        # The start time probe on the same file already succeeded: failing here too would only lose an answer the file
        # could get the ordinary way.
        probed.error = ProbeError("ffprobe exited 1 for /media/Movie (2020)/Movie.mkv: invalid data")
        assert frames.keyframe_thinning(MOVIE, FF) == KeyframeThinning(None, False, None)  # ffmpeg downloads frames
        assert "Couldn't read the video packets of Movie.mkv, so it is read the ordinary way" in loguru_caplog.text

    def test_a_probe_that_times_out_is_a_decode_timeout(self, probed):
        probed.error = ProbeTimeoutError("ffprobe failed for /media/Movie (2020)/Movie.mkv: TimeoutExpired")
        with pytest.raises(DecodeTimeoutError, match="reading the video packets of Movie.mkv timed out after 7 s"):
            frames.keyframe_thinning(MOVIE, FF, timeout_s=7.0)
        assert probed[0]["timeout_s"] == 7.0

    def test_a_probe_not_started_for_earlier_stuck_ones_is_no_answer_this_time(self, probed):
        # Not this file's fault, and not a timeout of its own: no answer this run, nothing recorded against it.
        probed.error = ProbeStalledError("Not reading x: 2 earlier ffprobes are still stuck reading their files")
        with pytest.raises(
            frames.ReadStalledError, match="could not read the video packets of Movie.mkv: Not reading x"
        ):
            frames.keyframe_thinning(MOVIE, FF)

    def test_a_cancelled_job_is_not_probed(self, probed):
        with pytest.raises(DecodeCancelledError, match="cancelled before decoding Movie.mkv"):
            frames.keyframe_thinning(MOVIE, FF, cancel_check=lambda: True)
        assert probed == []


class TestReadableVideo:
    """How far a file whose tail gave no frame can be read (a file cut short keeps its stated duration)."""

    @pytest.fixture
    def reads(self, monkeypatch):
        """``probe.last_video_time_s`` per call: the next of ``reads.answers`` (a time, None, or an error). The
        container's start time comes from the real ``container_start_s``, over a probe answering ``reads.start``
        milliseconds (or raising it); ``reads.starts`` is every such probe."""

        class Reads(list):
            answers: list = []
            start: int | BaseException = 0
            starts: list = []

        calls = Reads()

        def last_video_time_s(path, **kwargs):
            calls.append({"path": path, **kwargs})
            answer = calls.answers[len(calls) - 1]
            if isinstance(answer, BaseException):
                raise answer
            return answer

        def probe_media(path, **kwargs):
            calls.starts.append({"path": path, **kwargs})
            if isinstance(calls.start, BaseException):
                raise calls.start
            return MediaProbe(1000, (), start_time_ms=calls.start)

        calls.starts = []
        monkeypatch.setattr(frames, "last_video_time_s", last_video_time_s)
        monkeypatch.setattr(frames, "probe_media", probe_media)
        return calls

    def test_the_tail_is_read_from_where_it_starts(self, reads):
        reads.answers = [1630.2]
        assert readable_video_s(MOVIE, FF, from_s=2190.0) == 1630.2
        # The ffprobe beside the configured ffmpeg, the probe's short bound.
        assert reads == [{"path": MOVIE, "ffprobe": frames.ffprobe_path_for(FF), "from_s": 2190.0, "timeout_s": 30.0}]
        assert reads.starts == [{"path": MOVIE, "ffprobe": frames.ffprobe_path_for(FF), "timeout_s": 30.0}]

    def test_the_seek_is_on_the_streams_own_times(self, reads):
        # A recording whose times start 30000 s in: seeking to 2190 would read the whole file from its first packet.
        reads.start, reads.answers = 30_000_000, [2230.5]
        assert readable_video_s(MOVIE, FF, from_s=2190.0) == 2230.5
        assert reads[0]["from_s"] == 32190.0

    def test_a_tail_read_that_finds_no_packet_reads_the_whole_file(self, reads):
        # An MP4 cut short: its index points past the end, so the seek into the tail reads nothing.
        reads.answers = [None, 45.2]
        assert readable_video_s(MOVIE, FF, from_s=2190.0, timeout_s=7.0) == 45.2
        assert [(call["from_s"], call["timeout_s"]) for call in reads] == [(2190.0, 7.0), (None, 7.0)]

    @pytest.mark.parametrize(
        ("start", "answers"),
        [
            (0, [None, None]),
            (0, [ProbeTimeoutError("ffprobe failed: TimeoutExpired")]),
            (0, [ProbeStalledError("Not reading x: 2 earlier ffprobes are still stuck")]),
            (0, [None, ProbeError("ffprobe exited 1")]),
            (ProbeTimeoutError("ffprobe failed: TimeoutExpired"), []),
            (ProbeStalledError("Not reading x: 2 earlier ffprobes are still stuck"), []),
            (ProbeError("ffprobe exited 1"), []),
        ],
        ids=["no-packets", "timeout", "stalled", "failed", "start-timeout", "start-stalled", "start-failed"],
    )
    def test_what_cant_be_told_is_none(self, reads, start, answers):
        # Never a reason to call a file cut short: its tail is then "nothing found", as before.
        reads.start, reads.answers = start, answers
        assert readable_video_s(MOVIE, FF, from_s=2190.0) is None

    def test_a_cancelled_job_is_not_probed(self, reads):
        with pytest.raises(DecodeCancelledError, match="cancelled before decoding Movie.mkv"):
            readable_video_s(MOVIE, FF, from_s=2190.0, cancel_check=lambda: True)
        assert (list(reads), reads.starts) == ([], [])
