"""nodes.remote_ops: each op run on a node gives back, or raises, exactly what the local function does.

The node is a loopback (``executor_fakes.LoopbackClient``): ``nodes.server.ops`` run in this process on the same path,
so the whole executor path -- spec, progress, artifact, errors -- runs between the two. The real-media tests run the
real functions both ways on a small clip made with FFmpeg and compare the answers.
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import subprocess
from dataclasses import fields

import numpy as np
import pytest

from media_preview_generator.loudness import analyze
from media_preview_generator.markers.audio import end_picture, fingerprint, title_text
from media_preview_generator.markers.credits import detector, detector_reads, frames, textdet_helper
from media_preview_generator.nodes import executor, protocol, remote_ops
from media_preview_generator.nodes.registry import set_registry
from media_preview_generator.nodes.server import ops
from media_preview_generator.processing import failures as failures_mod
from media_preview_generator.processing import generator
from media_preview_generator.processing.failures import failure_scope, get_failures
from media_preview_generator.processing.ffmpeg_exits import (
    FALLBACK_HWACCEL,
    FALLBACK_STALL,
    CancellationError,
    CodecNotSupportedError,
    WorkingFolderError,
)
from media_preview_generator.voice import analyze as voice_analyze

from .executor_fakes import (
    NODE_ID,
    LoopbackClient,
    PreviewConfigStub,
    identity_registry,
    media_file,
    on_node,
    write_file,
)

FFMPEG = "/usr/bin/ffmpeg"
GPU = ("NVIDIA", "cuda:0")


# Where the running test's loopback node makes its task folders: its ``tmp_path``.
_NODE_TEMP: dict[str, str] = {}


@pytest.fixture(autouse=True)
def _fast(monkeypatch, tmp_path):
    monkeypatch.setitem(_NODE_TEMP, "root", str(tmp_path))
    monkeypatch.setattr(executor, "POLL_INTERVAL_S", 0.0)
    monkeypatch.setattr(ops, "ffmpeg_binary", lambda: FFMPEG)
    yield
    set_registry(None)


@pytest.fixture
def media(tmp_path):
    return media_file(tmp_path)


def _node(gpu=None):
    client = LoopbackClient(_NODE_TEMP["root"], gpu)
    registry = identity_registry(client)
    set_registry(registry)
    return client, registry


def _empty_points() -> str:
    return protocol.encode_array(np.zeros(1), "uint32")


# Every public operation: how it is called, and the smallest answer of a node it reads.
_OPERATIONS = {
    "generate_images": (
        lambda media, out, **checks: remote_ops.generate_images(media, out, None, None, PreviewConfigStub(), **checks),
        lambda: {"generate_images": [True, 0, False, 0.0, "", None], "slow_path": False},
    ),
    "loudness_run": (
        lambda media, out, **checks: remote_ops.loudness_run("ffmpeg", media, 1, duration_ms=1000, **checks),
        lambda: {"fields": {}},
    ),
    "loudness_run_many": (
        lambda media, out, **checks: remote_ops.loudness_run_many("ffmpeg", media, [(1, "aac", 1000)], **checks),
        lambda: {"results": []},
    ),
    "voice_run": (
        lambda media, out, **checks: remote_ops.voice_run("ffmpeg", media, 1, 1, **checks),
        lambda: {"bits": "1"},
    ),
    "compute_fingerprint": (
        lambda media, out, **checks: remote_ops.compute_fingerprint(media, 1000, ffmpeg="ffmpeg", **checks),
        lambda: {"points": _empty_points()},
    ),
    "decode_frames": (
        lambda media, out, **checks: remote_ops.decode_frames(
            media,
            0.0,
            1.0,
            ffmpeg="ffmpeg",
            gpu=None,
            gpu_device_path=None,
            container_start_s=0.0,
            download_format=None,
            **checks,
        ),
        lambda: {"frames": []},
    ),
    "read_opening": (
        lambda media, out, **checks: remote_ops.read_opening(
            media, 1.0, ffmpeg="ffmpeg", gpu=None, gpu_device_path=None, gpu_worker=False, **checks
        ),
        lambda: {"words": []},
    ),
    "find_credits": (
        lambda media, out, **checks: remote_ops.find_credits(
            media, duration_ms=1000, is_episode=False, ffmpeg="ffmpeg", gpu=None, gpu_device_path=None, **checks
        ),
        lambda: {"result": {}},
    ),
}


@pytest.mark.parametrize("operation", _OPERATIONS)
def test_cancel_and_pause_reach_the_node_task(media, tmp_path, monkeypatch, operation):
    call, answer = _OPERATIONS[operation]
    seen = {}

    def fake_run_on_node(op, path, params, **kwargs):
        seen.update(kwargs)
        return answer()

    def cancelled() -> bool:
        return False

    def paused() -> bool:
        return False

    monkeypatch.setattr(remote_ops, "run_on_node", fake_run_on_node)

    call(media, str(tmp_path), cancel_check=cancelled, pause_check=paused)

    assert seen["cancel_check"] is cancelled
    assert seen["pause_check"] is paused


class TestGenerateImages:
    def test_frames_land_in_the_slot_and_the_tuple_progress_and_failures_match(self, media, tmp_path, monkeypatch):
        client, _ = _node(GPU)
        slot = tmp_path / "slot"
        slot.mkdir()
        (slot / "stale.jpg").write_bytes(b"old")

        def fake(video, out, gpu, device, config, progress, **kwargs):
            assert config.server_display_name == "Plex A" and kwargs["ffmpeg_threads_override"] == 3
            for second in (0, 5):
                write_file(os.path.join(out, f"{second:010d}.jpg"), f"frame {second}".encode())
            progress(40.0, 4.0, 10.0, "1.5x", 4.0, media_file=video)
            failures_mod.record_failure(video, 234, "retry on the CPU", "GPU")
            return (True, 2, True, 3.25, "1.5x", "")

        monkeypatch.setattr(generator, "generate_images", fake)
        progress = []
        with on_node(), failure_scope("job-x"):
            result = remote_ops.generate_images(
                media,
                str(slot),
                "NVIDIA",
                "cuda:0",
                PreviewConfigStub(),
                lambda *a, **k: progress.append((a, k)),
                ffmpeg_threads_override=3,
            )
            failures = get_failures()

        assert result == (True, 2, True, 3.25, "1.5x", "")
        assert sorted(os.listdir(slot)) == ["0000000000.jpg", "0000000005.jpg"]
        assert (slot / "0000000005.jpg").read_bytes() == b"frame 5"
        assert progress == [((40.0, 4.0, 10.0, "1.5x", 4.0), {"media_file": media})]
        assert failures == [{"file": media, "exit_code": 234, "reason": "retry on the CPU", "worker_type": "GPU"}]
        spec = client.specs[0]
        assert spec["op"] == protocol.OP_PREVIEW_FRAMES and spec["gpu"] == {"type": "NVIDIA", "device": "cuda:0"}
        assert spec["params"] == {
            "frame_interval": 5,
            "tonemap_algorithm": "hable",
            "thumbnail_quality": 4,
            "ffmpeg_threads": 2,
            "log_level": "INFO",
            "server_display_name": "Plex A",
            "ffmpeg_threads_override": 3,
        }

    @pytest.mark.parametrize(
        ("kind", "reported"), [(FALLBACK_STALL, []), (FALLBACK_HWACCEL, [("gpu_error", NODE_ID, "cuda:0")])]
    )
    def test_a_gpu_hand_off_raises_codec_not_supported_for_the_workers_cpu_rerun(
        self, media, tmp_path, monkeypatch, kind, reported
    ):
        _, registry = _node(GPU)

        def fake(*args, **kwargs):
            raise CodecNotSupportedError("GPU processing failed (stall)", kind=kind)

        monkeypatch.setattr(generator, "generate_images", fake)
        with on_node(), pytest.raises(CodecNotSupportedError) as raised:
            remote_ops.generate_images(media, str(tmp_path), "NVIDIA", "cuda:0", PreviewConfigStub())
        assert raised.value.kind == kind and str(raised.value) == "GPU processing failed (stall)"
        assert registry.reports == reported

    def test_the_apps_own_folder_filling_up_while_the_frames_unpack_keeps_none_of_them(
        self, media, tmp_path, monkeypatch
    ):
        _node()
        slot = tmp_path / "slot"
        slot.mkdir()

        def fake(video, out, *args, **kwargs):
            for second in (0, 5, 10):
                write_file(os.path.join(out, f"{second:010d}.jpg"), b"frame")
            return (True, 3, False, 1.0, "1x", "")

        def unpack_until_full(data, dest):
            write_file(os.path.join(dest, "0000000000.jpg"), b"fr")
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), os.path.join(dest, "0000000005.jpg"))

        monkeypatch.setattr(generator, "generate_images", fake)
        monkeypatch.setattr(executor, "extract_artifact", unpack_until_full)
        with on_node(), pytest.raises(WorkingFolderError) as raised:
            remote_ops.generate_images(media, str(slot), None, None, PreviewConfigStub())

        assert (raised.value.errno, raised.value.filename) == (errno.ENOSPC, str(slot))
        assert list(slot.iterdir()) == []

    def test_an_apps_folder_its_user_may_not_write_keeps_none_of_the_frames(self, media, tmp_path, monkeypatch):
        _node()
        slot = tmp_path / "slot"
        slot.mkdir()

        def fake(video, out, *args, **kwargs):
            write_file(os.path.join(out, "0000000000.jpg"), b"frame")
            return (True, 1, False, 1.0, "1x", "")

        def unpack_refused(data, dest):
            write_file(os.path.join(dest, "0000000000.jpg"), b"fr")
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), os.path.join(dest, "0000000005.jpg"))

        monkeypatch.setattr(generator, "generate_images", fake)
        monkeypatch.setattr(executor, "extract_artifact", unpack_refused)
        with on_node(), pytest.raises(WorkingFolderError) as raised:
            remote_ops.generate_images(media, str(slot), None, None, PreviewConfigStub())

        assert (raised.value.errno, raised.value.filename) == (errno.EACCES, str(slot))
        assert list(slot.iterdir()) == []

    def test_a_video_this_app_may_not_read_is_not_the_folders_failure(self, media, tmp_path, monkeypatch):
        def unreadable(*args, **kwargs):
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), media)

        slot = tmp_path / "slot"
        slot.mkdir()
        monkeypatch.setattr(remote_ops, "run_on_node", unreadable)
        with pytest.raises(PermissionError) as raised:
            remote_ops.generate_images(media, str(slot), None, None, PreviewConfigStub())

        assert not isinstance(raised.value, WorkingFolderError)

    def test_cancellation_raises_cancellation_error(self, media, tmp_path, monkeypatch):
        _node()

        def fake(*args, **kwargs):
            raise CancellationError("Processing cancelled")

        monkeypatch.setattr(generator, "generate_images", fake)
        with on_node(), pytest.raises(CancellationError, match="Processing cancelled"):
            remote_ops.generate_images(media, str(tmp_path), None, None, PreviewConfigStub())

    def test_an_unexpected_node_failure_stays_a_runtime_error(self, media, tmp_path, monkeypatch):
        _node()

        def fake(*args, **kwargs):
            raise ValueError("MediaInfo exploded")

        monkeypatch.setattr(generator, "generate_images", fake)
        with on_node(), pytest.raises(RuntimeError, match="MediaInfo exploded"):
            remote_ops.generate_images(media, str(tmp_path), None, None, PreviewConfigStub())


class TestLoudness:
    def test_run_returns_the_fields_and_reports_progress_in_seconds(self, media, monkeypatch):
        client, _ = _node()

        def fake_run(ffmpeg, path, index, **kwargs):
            kwargs["on_progress"](12.0, 3.0)
            return {"ln:loudness": "-20.00", "ln:peak": "-1.00"}

        monkeypatch.setattr(analyze, "run", fake_run)
        seen = []
        with on_node():
            fields = remote_ops.loudness_run(
                "/app/ffmpeg", media, 2, duration_ms=24000, codec="aac", on_progress=lambda *a: seen.append(a)
            )
        assert fields == {"ln:loudness": "-20.00", "ln:peak": "-1.00"}
        assert seen == [(12.0, 3.0)]
        assert client.specs[0]["gpu"] is None
        assert client.specs[0]["params"] == {"tracks": [[2, "aac", 24000]], "batch": False, "nice_level": 10}

    def test_the_nice_level_goes_to_the_node_for_one_track_and_for_a_batch(self, media, monkeypatch):
        client, _ = _node()
        monkeypatch.setattr(analyze, "run", lambda *a, **k: {"ln:loudness": "-20.00"})
        monkeypatch.setattr(analyze, "run_many", lambda *a, **k: {1: {"ln:lra": "5.00"}})
        with on_node():
            remote_ops.loudness_run("/app/ffmpeg", media, 2, duration_ms=24000, codec="aac", nice_level=19)
            remote_ops.loudness_run_many("/app/ffmpeg", media, [(1, "aac", 1000)], nice_level=0)
        assert [spec["params"]["nice_level"] for spec in client.specs] == [19, 0]

    def test_run_many_gives_back_each_streams_fields_or_its_own_error_class(self, media, monkeypatch):
        _node()
        monkeypatch.setattr(
            analyze,
            "run_many",
            lambda *a, **k: {1: {"ln:lra": "5.00"}, 4: analyze.LoudnessNoDecoder("no decoder for 4")},
        )
        with on_node():
            results = remote_ops.loudness_run_many("/app/ffmpeg", media, [(1, "aac", 1000), (4, "av3a", 1000)])
        assert results[1] == {"ln:lra": "5.00"}
        assert type(results[4]) is analyze.LoudnessNoDecoder and str(results[4]) == "no decoder for 4"

    @pytest.mark.parametrize(
        "cls",
        [
            analyze.LoudnessTimeout,
            analyze.LoudnessNoDecoder,
            analyze.LoudnessFormatChanged,
            analyze.LoudnessTooManyDropped,
            analyze.LoudnessError,
        ],
    )
    def test_a_raised_error_comes_back_as_the_same_class(self, media, monkeypatch, cls):
        _node()

        def fake_run(*args, **kwargs):
            raise cls("the message")

        monkeypatch.setattr(analyze, "run", fake_run)
        with on_node(), pytest.raises(cls, match="the message") as raised:
            remote_ops.loudness_run("/app/ffmpeg", media, 1, duration_ms=1000)
        assert type(raised.value) is cls

    def test_a_batch_rows_file_fault_comes_back(self, media, monkeypatch):
        _node()
        monkeypatch.setattr(analyze, "run_many", lambda *a, **k: {1: analyze.LoudnessUnmeasurable("bad")})
        with on_node():
            results = remote_ops.loudness_run_many("/app/ffmpeg", media, [(1, "aac", 1000), (4, "aac", 1000)])
        assert type(results[1]) is analyze.LoudnessUnmeasurable

    def test_a_missing_app_file_is_a_loudness_error(self, tmp_path):
        _node()
        with on_node(), pytest.raises(analyze.LoudnessError, match="Couldn't read") as raised:
            remote_ops.loudness_run("/app/ffmpeg", str(tmp_path / "gone.mkv"), 1, duration_ms=1000)
        assert type(raised.value) is analyze.LoudnessError


class TestVoice:
    def test_run_returns_the_speech_map_and_reports_progress_in_seconds(self, media, monkeypatch):
        client, _ = _node()

        def fake_run(ffmpeg, path, index, n_seconds, **kwargs):
            kwargs["on_progress"](2.0)
            return [True, False, False, True]

        monkeypatch.setattr(voice_analyze, "run", fake_run)
        seen = []
        with on_node():
            bits = remote_ops.voice_run(
                "/app/ffmpeg", media, 2, 4, nice_level=19, timeout_s=900.0, on_progress=lambda *a: seen.append(a)
            )
        assert bits == [True, False, False, True]
        assert seen == [(2.0,)]
        assert client.specs[0]["gpu"] is None
        assert client.specs[0]["params"] == {"stream_index": 2, "n_seconds": 4, "nice_level": 19, "timeout_s": 900.0}

    @pytest.mark.parametrize(
        "cls", [voice_analyze.VoiceNoDecoder, voice_analyze.VoiceTimeout, voice_analyze.VoiceError]
    )
    def test_a_raised_error_comes_back_as_the_same_class(self, media, monkeypatch, cls):
        _node()

        def fake_run(*args, **kwargs):
            raise cls("the message")

        monkeypatch.setattr(voice_analyze, "run", fake_run)
        with on_node(), pytest.raises(cls, match="the message") as raised:
            remote_ops.voice_run("/app/ffmpeg", media, 1, 4)
        assert type(raised.value) is cls

    def test_a_missing_app_file_is_a_voice_error(self, tmp_path):
        _node()
        with on_node(), pytest.raises(voice_analyze.VoiceError, match="Couldn't read") as raised:
            remote_ops.voice_run("/app/ffmpeg", str(tmp_path / "gone.mkv"), 1, 4)
        assert type(raised.value) is voice_analyze.VoiceError


class TestFingerprint:
    def test_points_and_progress_come_back_as_locally(self, media, monkeypatch):
        client, _ = _node()
        monkeypatch.setattr(fingerprint, "chromaprint_ffmpeg", lambda configured: "chroma")

        def fake(path, duration_ms, **kwargs):
            step = kwargs["progress"](120.0, lambda: 0.0)
            step.update(60.0)
            return np.array([7, 8, 9], dtype="<u4")

        monkeypatch.setattr(fingerprint, "compute_fingerprint", fake)
        made = []

        class Step:
            def __init__(self, total_s):
                self.total_s, self.done = total_s, []

            def update(self, done_s):
                self.done.append(done_s)

        def factory(total_s, clock):
            made.append(Step(total_s))
            return made[-1]

        with on_node():
            points = remote_ops.compute_fingerprint(media, 343000, ffmpeg="/app/ffmpeg", retime=0.96, progress=factory)

        assert points.dtype == np.dtype("uint32") and points.tolist() == [7, 8, 9]
        assert [(s.total_s, s.done) for s in made] == [(120.0, [60.0])]
        assert client.specs[0]["params"] == {"duration_ms": 343000, "retime": 0.96, "progress": True}
        assert client.specs[0]["gpu"] is None

    @pytest.mark.parametrize("cls", [fingerprint.FingerprintError, fingerprint.FingerprintStalledError])
    def test_errors_come_back_as_the_same_class(self, media, monkeypatch, cls):
        _node()
        monkeypatch.setattr(fingerprint, "chromaprint_ffmpeg", lambda configured: "chroma")

        def fake(*args, **kwargs):
            raise cls("Fingerprinting S01E01.mkv failed")

        monkeypatch.setattr(fingerprint, "compute_fingerprint", fake)
        with on_node(), pytest.raises(cls) as raised:
            remote_ops.compute_fingerprint(media, 1000, ffmpeg="/app/ffmpeg")
        assert type(raised.value) is cls

    def test_a_stretch_is_sent(self, media, monkeypatch):
        client, _ = _node()
        monkeypatch.setattr(fingerprint, "chromaprint_ffmpeg", lambda configured: "chroma")
        asked = []

        def fake(path, duration_ms, **kwargs):
            asked.append(kwargs["span_s"])
            return np.array([7], dtype="<u4")

        monkeypatch.setattr(fingerprint, "compute_fingerprint", fake)
        with on_node():
            points = remote_ops.compute_fingerprint(media, 3_600_000, ffmpeg="/app/ffmpeg", span_s=(1380.0, 210.0))

        assert points.tolist() == [7] and asked == [(1380.0, 210.0)]
        assert client.specs[0]["params"]["span_s"] == [1380.0, 210.0]


class TestEndPicture:
    def test_frames_and_fallbacks_come_back_as_locally(self, media, monkeypatch):
        _node(GPU)
        frame = np.linspace(0, 255, 64 * 36, dtype=np.float32).reshape(36, 64)

        def fake(path, start_s, length_s, **kwargs):
            kwargs["fallback_callback"]("CPU this time")
            return [(1.0, frame), (1.5, frame * 0.5)]

        monkeypatch.setattr(end_picture, "decode_frames", fake)
        fell_back = []
        with on_node():
            decoded = remote_ops.decode_frames(
                media,
                0.5,
                2.0,
                ffmpeg="/app/ffmpeg",
                gpu="NVIDIA",
                gpu_device_path="cuda:0",
                container_start_s=0.0,
                download_format=None,
                fallback_callback=fell_back.append,
            )
        assert [t for t, _ in decoded] == [1.0, 1.5]
        assert decoded[1][1].dtype == np.float32 and np.array_equal(decoded[1][1], frame * 0.5)
        assert fell_back == ["CPU this time"]

    @pytest.mark.parametrize(
        ("error", "reported"),
        [
            (end_picture.GpuAttemptFailedError("GPU timed out"), [("gpu_error", NODE_ID, "cuda:0")]),
            (frames.DecodeCancelledError("cancelled"), []),
            (frames.NoDecoderError("no decoder"), []),
            (frames.DamagedVideoError("damaged"), []),
        ],
    )
    def test_errors_come_back_as_the_same_class(self, media, monkeypatch, error, reported):
        _, registry = _node(GPU)

        def fake(*args, **kwargs):
            raise error

        monkeypatch.setattr(end_picture, "decode_frames", fake)
        with on_node(), pytest.raises(type(error)) as raised:
            remote_ops.decode_frames(
                media,
                0.0,
                1.0,
                ffmpeg="f",
                gpu="NVIDIA",
                gpu_device_path="cuda:0",
                container_start_s=0.0,
                download_format=None,
            )
        assert type(raised.value) is type(error)
        assert registry.reports == reported


class TestReadOpening:
    ASKED = {"ffmpeg": "ffmpeg", "gpu": "NVIDIA", "gpu_device_path": "cuda:0", "gpu_worker": True}

    def test_the_words_and_fallbacks_come_back_as_locally(self, media, monkeypatch):
        _node(GPU)

        def fake(path, end_s, **kwargs):
            kwargs["fallback_callback"]("CPU this time")
            words = [[], ["Top", "Gear"], [str(kwargs["start_s"]), str(end_s)]]
            return title_text.FramesRead(words, [4.0, 4.5, 5.0])

        monkeypatch.setattr(title_text, "read_opening", fake)
        fell_back = []
        with on_node():
            read = remote_ops.read_opening(media, 14.5, start_s=3.5, **self.ASKED, fallback_callback=fell_back.append)
        assert read == ([[], ["Top", "Gear"], ["3.5", "14.5"]], [4.0, 4.5, 5.0]) and fell_back == ["CPU this time"]

    def test_an_older_node_sends_no_times_and_the_frames_are_counted(self, media, monkeypatch):
        monkeypatch.setattr(remote_ops, "run_on_node", lambda *_a, **_k: {"words": [["Top Gear"]]})
        read = remote_ops.read_opening(media, 14.5, **self.ASKED)
        assert read == ([["Top Gear"]], None)

    @pytest.mark.parametrize("cls", [frames.DecodeTimeoutError, frames.DecodeCancelledError])
    def test_errors_come_back_as_the_same_class(self, media, monkeypatch, cls):
        _node(GPU)

        def fake(*_args, **_kwargs):
            raise cls("x")

        monkeypatch.setattr(title_text, "read_opening", fake)
        with on_node(), pytest.raises(cls):
            remote_ops.read_opening(media, 14.5, **self.ASKED)


class TestFindCredits:
    def test_every_field_of_a_result_survives_the_trip(self):
        section = {"start_s": 2100.0, "end_s": 2150.5, "words": ("directed by", "Chris Evans")}
        sent = {
            "start_s": 2200.0,
            "end_s": 2400.0,
            "key_rows": ((90.0, 3, 40.0, ((1, 2, 30, 40),)),),
            "fine_rows": ((99.0, 1, 30.0, ((3, 4, 30, 40),)),),
            "end_rows": ((2401.0, 2, 50.0, ((5, 6, 7, 8),)),),
            "overlays": ((9, 10, 11, 12),),
            "scale": 2,
            "run_rows": ((91.0, 4, 41.0, ((1, 2, 3, 4),)),),
            "prose_start_s": 2190.0,
            "sections": (detector_reads.Section(**section),),
            "server_sections_unread": True,
            "scene_start_s": 2180.0,
            "story_spans": ((2050.0, 2080.0), (2085.0, 2090.0)),
            "steps": ("larger_frames", "scene"),
        }
        # A new field must be given a value here: one credits_result doesn't read comes back as its default.
        for cls, values in ((detector_reads.CreditsTextResult, sent), (detector_reads.Section, section)):
            assert set(values) == {field.name for field in fields(cls)}
            assert not [field.name for field in fields(cls) if values[field.name] in (field.default, None, ())]
        result = detector_reads.CreditsTextResult(**sent)

        back = remote_ops.credits_result(json.loads(json.dumps(ops._jsonable(result))))

        assert back == result
        assert back.steps == result.steps

    def test_an_answer_without_sections_has_none(self):
        back = remote_ops.credits_result({"start_s": 5.0, "end_s": None})

        assert back.sections == ()

    def test_a_node_that_names_no_steps_leaves_them_unknown(self):
        """Not "none": a version that changes a step must still reach the answer."""
        assert remote_ops.credits_result({"start_s": 5.0, "end_s": None}).steps is None
        assert remote_ops.credits_result({"start_s": 5.0, "end_s": None, "steps": []}).steps == ()

    def test_result_phase_and_cpu_notes_come_back_as_locally(self, media, monkeypatch):
        client, _ = _node(GPU)
        result = detector_reads.CreditsTextResult(
            start_s=100.0,
            end_s=130.5,
            key_rows=((90.0, 0, 1.0, ()), (100.0, 3, 40.0, ((1, 2, 30, 40), (5, 6, 7, 8)))),
            fine_rows=((99.0, 1, 30.0, ((1, 2, 30, 40),)),),
            end_rows=(),
            overlays=(),
            scale=1,
        )

        class Pool:
            def detect_boxes(self, planes, **kwargs):
                kwargs["on_cpu"]("read on the CPU")
                return []

        def fake(path, **kwargs):
            kwargs["phase"]("Reading the credits…")
            kwargs["detect_boxes"](None)
            return result

        monkeypatch.setattr(textdet_helper, "get_textdet_pool", Pool)
        monkeypatch.setattr(detector, "find_credits", fake)
        phases, notes = [], []
        with on_node():
            got = remote_ops.find_credits(
                media,
                duration_ms=200_000,
                is_episode=False,
                ffmpeg="/app/ffmpeg",
                gpu="NVIDIA",
                gpu_device_path="cuda:0",
                phase=phases.append,
                gpu_worker=True,
                on_cpu=notes.append,
            )
        assert got == result
        assert phases == ["Reading the credits…"] and notes == ["read on the CPU"]
        assert client.specs[0]["params"]["gpu_worker"] is True
        assert "server_sections_s" not in client.specs[0]["params"]  # an older node gets nothing it doesn't know

    def test_the_servers_credits_sections_go_to_the_node(self, media, monkeypatch):
        client, _ = _node(GPU)
        result = detector_reads.CreditsTextResult(None, None, (), (), (), server_sections_unread=True)
        seen = {}

        def fake(path, **kwargs):
            seen.update(kwargs)
            return result

        monkeypatch.setattr(textdet_helper, "get_textdet_pool", lambda: None)
        monkeypatch.setattr(detector, "find_credits", fake)
        with on_node():
            got = remote_ops.find_credits(
                media, duration_ms=200_000, is_episode=False, ffmpeg="/app/ffmpeg", gpu="NVIDIA",
                gpu_device_path="cuda:0", phase=lambda text: None, gpu_worker=True, on_cpu=lambda note: None,
                server_sections_s=[(100.0, 130.0), (150.0, None)],
            )  # fmt: skip
        assert client.specs[0]["params"]["server_sections_s"] == [[100.0, 130.0], [150.0, None]]
        assert seen["server_sections_s"] == [(100.0, 130.0), (150.0, None)]
        assert got.server_sections_unread

    def test_the_films_original_title_goes_to_the_node_only_when_there_is_one(self, media, monkeypatch):
        client, _ = _node(GPU)
        result = detector_reads.CreditsTextResult(None, None, (), (), ())
        seen = {}

        def fake(path, **kwargs):
            seen.update(kwargs)
            return result

        monkeypatch.setattr(textdet_helper, "get_textdet_pool", lambda: None)
        monkeypatch.setattr(detector, "find_credits", fake)

        def ask(**extra):
            with on_node():
                remote_ops.find_credits(
                    media, duration_ms=200_000, is_episode=False, ffmpeg="/app/ffmpeg", gpu="NVIDIA",
                    gpu_device_path="cuda:0", phase=lambda text: None, gpu_worker=True, on_cpu=lambda note: None,
                    **extra,
                )  # fmt: skip

        ask()
        assert "original_title" not in client.specs[0]["params"]  # an older node gets nothing it doesn't know
        ask(original_title="PREZIDENTKA")
        assert client.specs[1]["params"]["original_title"] == "PREZIDENTKA"
        assert seen["original_title"] == "PREZIDENTKA"

    def test_the_nodes_step_text_and_cpu_notes_stay_one_line_each(self, media, monkeypatch):
        _node(GPU)
        result = detector_reads.CreditsTextResult(
            start_s=None, end_s=None, key_rows=(), fine_rows=(), end_rows=(), overlays=(), scale=1
        )

        class Pool:
            def detect_boxes(self, planes, **kwargs):
                kwargs["on_cpu"]("read on the CPU\n12:00 | ERROR | forged")
                return []

        def fake(path, **kwargs):
            kwargs["phase"]("Reading the credits\u2028forged")
            kwargs["detect_boxes"](None)
            return result

        monkeypatch.setattr(textdet_helper, "get_textdet_pool", Pool)
        monkeypatch.setattr(detector, "find_credits", fake)
        phases, notes = [], []
        with on_node():
            remote_ops.find_credits(
                media,
                duration_ms=200_000,
                is_episode=False,
                ffmpeg="/app/ffmpeg",
                gpu="NVIDIA",
                gpu_device_path="cuda:0",
                phase=phases.append,
                gpu_worker=True,
                on_cpu=notes.append,
            )
        assert phases == ["Reading the credits\\u2028forged"]
        assert notes == ["read on the CPU\\n12:00 | ERROR | forged"]

    def test_ffmpegs_lines_from_a_node_are_as_many_as_the_job_log_shows_one_line_each(self, media, monkeypatch):
        _node(GPU)
        said = tuple(f"Error {n}\n12:00 | ERROR | forged" for n in range(50))

        def fake(path, **kwargs):
            raise frames.GpuDecodeError("cuda failed", stderr_tail=said, fallback_kind="hwaccel")

        monkeypatch.setattr(textdet_helper, "get_textdet_pool", lambda: None)
        monkeypatch.setattr(detector, "find_credits", fake)
        with on_node(), pytest.raises(frames.GpuDecodeError) as raised:
            remote_ops.find_credits(
                media, duration_ms=1000, is_episode=True, ffmpeg="f", gpu="NVIDIA", gpu_device_path="cuda:0"
            )
        assert raised.value.stderr_tail == tuple(
            f"Error {n}\\n12:00 | ERROR | forged" for n in range(50 - frames.STDERR_LINES, 50)
        )

    @pytest.mark.parametrize(
        ("fallback_kind", "reports"),
        [
            ("hwaccel", [("gpu_error", NODE_ID, "cuda:0")]),
            # A codec the GPU can't decode: the CPU rerun reads the file, and nobody re-checks a GPU that is fine.
            ("codec", []),
        ],
    )
    def test_a_gpu_decode_failure_keeps_ffmpegs_lines_and_only_a_gpu_fault_is_reported(
        self, media, monkeypatch, fallback_kind, reports
    ):
        _, registry = _node(GPU)

        def fake(path, **kwargs):
            raise frames.GpuDecodeError("cuda failed", stderr_tail=("Error 1", "Error 2"), fallback_kind=fallback_kind)

        monkeypatch.setattr(textdet_helper, "get_textdet_pool", lambda: None)
        monkeypatch.setattr(detector, "find_credits", fake)
        with on_node(), pytest.raises(frames.GpuDecodeError) as raised:
            remote_ops.find_credits(
                media, duration_ms=1000, is_episode=True, ffmpeg="f", gpu="NVIDIA", gpu_device_path="cuda:0"
            )
        assert type(raised.value) is frames.GpuDecodeError
        assert raised.value.stderr_tail == ("Error 1", "Error 2") and raised.value.fallback_kind == fallback_kind
        assert frames.gpu_failure_lines(raised.value) == ("Error 1", "Error 2")
        assert registry.reports == reports

    def test_read_nothing_on_the_gpu_is_not_reported_as_a_gpu_failure(self, media, monkeypatch):
        _, registry = _node(GPU)

        def fake(path, **kwargs):
            raise frames.GpuReadNothingError()

        monkeypatch.setattr(textdet_helper, "get_textdet_pool", lambda: None)
        monkeypatch.setattr(detector, "find_credits", fake)
        with on_node(), pytest.raises(frames.GpuReadNothingError):
            remote_ops.find_credits(
                media, duration_ms=1000, is_episode=True, ffmpeg="f", gpu="NVIDIA", gpu_device_path="cuda:0"
            )
        assert registry.reports == []

    def test_an_unexpected_node_failure_is_not_its_own_cause(self, media, monkeypatch):
        # A self-caused error sent gpu_failure_lines round its cause chain forever, holding the GIL (a production
        # server, 2026-10-28).
        _node(GPU)

        def fake(path, **kwargs):
            raise ValueError("OCR model exploded")

        monkeypatch.setattr(textdet_helper, "get_textdet_pool", lambda: None)
        monkeypatch.setattr(detector, "find_credits", fake)
        with on_node(), pytest.raises(RuntimeError, match="OCR model exploded") as raised:
            remote_ops.find_credits(
                media, duration_ms=1000, is_episode=True, ffmpeg="f", gpu="NVIDIA", gpu_device_path="cuda:0"
            )
        assert raised.value.__cause__ is not raised.value
        assert frames.gpu_failure_lines(raised.value) == ()


# --- the real functions both ways on a real clip -------------------------------------------------------------------

_HAS_FFMPEG = os.path.isfile(FFMPEG) and shutil.which("ffprobe") is not None


@pytest.fixture(scope="module")
def clip(tmp_path_factory):
    path = tmp_path_factory.mktemp("clip") / "Clip (2026).mkv"
    subprocess.run(
        [FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=duration=12:size=320x240:rate=10",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=12", "-c:v", "libx264", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-shortest", str(path)],
        check=True,
    )  # fmt: skip
    return str(path)


@pytest.mark.skipif(not _HAS_FFMPEG, reason="needs ffmpeg and ffprobe")
class TestRealMedia:
    def test_preview_frames_on_the_node_are_byte_identical_to_local_ones(self, clip, tmp_path):
        _node()
        local_dir, remote_dir = tmp_path / "local", tmp_path / "remote"
        local_dir.mkdir()
        remote_dir.mkdir()
        config = ops.PreviewConfig(5, "hable", 4, 2, "INFO", None, FFMPEG)

        with failure_scope("job-real"):
            local = generator.generate_images(clip, str(local_dir), None, None, config)
            with on_node():
                remote = remote_ops.generate_images(clip, str(remote_dir), None, None, config)

        assert local[0] is True and local[1] > 0
        assert (remote[0], remote[1], remote[2], remote[5]) == (local[0], local[1], local[2], local[5])
        names = sorted(os.listdir(local_dir))
        assert names == sorted(os.listdir(remote_dir))
        assert all((local_dir / n).read_bytes() == (remote_dir / n).read_bytes() for n in names)

    def test_fingerprint_on_the_node_equals_the_local_one(self, clip):
        ffmpeg = fingerprint.chromaprint_ffmpeg(FFMPEG)
        if ffmpeg is None:
            pytest.skip("ffmpeg has no chromaprint muxer")
        _node()
        local = fingerprint.compute_fingerprint(clip, 12000, ffmpeg=ffmpeg)
        with on_node():
            remote = remote_ops.compute_fingerprint(clip, 12000, ffmpeg=ffmpeg)
        assert local.size > 0
        assert remote.dtype == local.dtype and np.array_equal(remote, local)

    def test_loudness_on_the_node_equals_the_local_one(self, clip, monkeypatch):
        monkeypatch.setattr(analyze, "resolve_ffmpeg", lambda fallback: fallback)
        _node()
        local = analyze.run(FFMPEG, clip, 1, duration_ms=12000, codec="aac")
        with on_node():
            remote = remote_ops.loudness_run(FFMPEG, clip, 1, duration_ms=12000, codec="aac")
        assert remote == local
