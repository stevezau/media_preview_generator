"""nodes.remote_ops: every way a node's step can end is raised as the class the local function raises."""

from __future__ import annotations

import pytest

from media_preview_generator.loudness import analyze as loudness
from media_preview_generator.markers.audio import end_picture, fingerprint
from media_preview_generator.markers.credits import frames, textdet_helper
from media_preview_generator.nodes import protocol, remote_ops
from media_preview_generator.nodes.executor import NodeTaskCancelledError, NodeTaskError
from media_preview_generator.processing.ffmpeg_exits import CancellationError
from media_preview_generator.voice import analyze as voice


class _Config:
    thumbnail_interval = 5
    tonemap_algorithm = "hable"
    thumbnail_quality = 4
    ffmpeg_threads = 2


ON_CPU = {"gpu": None, "gpu_device_path": None}
FILE = "/data/a.mkv"


def _previews(tmp_path):
    return remote_ops.generate_images(FILE, str(tmp_path), None, None, _Config())


def _loudness(_tmp_path):
    return remote_ops.loudness_run("f", FILE, 1, duration_ms=1000)


def _loudness_batch(_tmp_path):
    return remote_ops.loudness_run_many("f", FILE, [(1, "aac", 1000)])


def _voice(_tmp_path):
    return remote_ops.voice_run("f", FILE, 1, 4)


def _fingerprint(_tmp_path):
    return remote_ops.compute_fingerprint(FILE, 1000, ffmpeg="f")


def _end_picture(_tmp_path):
    return remote_ops.decode_frames(FILE, 0.0, 1.0, ffmpeg="f", **ON_CPU, container_start_s=0.0, download_format=None)


def _title_text(_tmp_path):
    return remote_ops.read_opening(FILE, 10.0, ffmpeg="f", **ON_CPU, gpu_worker=False)


def _credits(_tmp_path):
    return remote_ops.find_credits(FILE, duration_ms=1000, is_episode=True, ffmpeg="f", **ON_CPU)


def _raised_for(monkeypatch, tmp_path, call, error: NodeTaskError) -> BaseException:
    def run_on_node(*args, **kwargs):
        raise error

    monkeypatch.setattr(remote_ops, "run_on_node", run_on_node)
    with pytest.raises(Exception) as raised:
        call(tmp_path)
    return raised.value


def _names(value: object) -> str | None:
    return getattr(value, "__name__", None)


@pytest.mark.parametrize(
    ("call", "cancelled"),
    [
        (_previews, CancellationError),
        (_loudness, loudness.LoudnessCancelled),
        (_loudness_batch, loudness.LoudnessCancelled),
        (_voice, voice.VoiceCancelled),
        # A cancelled fingerprint has no class of its own, here or in the local function.
        (_fingerprint, fingerprint.FingerprintError),
        (_end_picture, frames.DecodeCancelledError),
        (_title_text, frames.DecodeCancelledError),
        (_credits, frames.DecodeCancelledError),
    ],
    ids=_names,
)
def test_a_cancel_that_names_no_error_is_the_steps_own_cancelled_error(monkeypatch, tmp_path, call, cancelled):
    """A cancelled job, a stopping app and a stopping node name none: read as any other class, the file has failed."""
    error = NodeTaskCancelledError(protocol.KIND_CANCELLED, "cancelled")
    assert type(_raised_for(monkeypatch, tmp_path, call, error)) is cancelled


LOUDNESS_ERRORS = (
    loudness.LoudnessError,
    loudness.LoudnessUnmeasurable,
    loudness.LoudnessCantMeasure,
    loudness.LoudnessNoDecoder,
    loudness.LoudnessFormatChanged,
    loudness.LoudnessTooManyDropped,
    loudness.LoudnessCancelled,
    loudness.LoudnessTimeout,
    loudness.LoudnessStalled,
)
VOICE_ERRORS = (
    voice.VoiceError,
    voice.VoiceUnanalysable,
    voice.VoiceNoDecoder,
    voice.VoiceCancelled,
    voice.VoiceTimeout,
    voice.VoiceStalled,
)
FINGERPRINT_ERRORS = (
    fingerprint.FingerprintError,
    fingerprint.FingerprintStartError,
    fingerprint.FingerprintStalledError,
    fingerprint.NoAudioDecoderError,
)
FRAME_ERRORS = (
    frames.FrameDecodeError,
    frames.ReadStalledError,
    frames.GpuDecodeError,
    frames.GpuReadNothingError,
    frames.SideDataTwiceError,
    frames.NoDecoderError,
    frames.DamagedVideoError,
    frames.DecodeTimeoutError,
    frames.DecodeCancelledError,
    end_picture.GpuAttemptFailedError,
    textdet_helper.TextDetCancelledError,
    textdet_helper.TextDetUnavailableError,
    # A node that is stopping: raised as a plain NodeTaskError, it failed the file.
    textdet_helper.TextDetShuttingDownError,
)


@pytest.mark.parametrize(
    ("call", "sent"),
    [
        *((call, cls) for call in (_loudness, _loudness_batch) for cls in LOUDNESS_ERRORS),
        *((_voice, cls) for cls in VOICE_ERRORS),
        *((_fingerprint, cls) for cls in FINGERPRINT_ERRORS),
        *((call, cls) for call in (_end_picture, _title_text, _credits) for cls in FRAME_ERRORS),
    ],
    ids=_names,
)
def test_an_error_a_node_names_comes_back_as_that_class(monkeypatch, tmp_path, call, sent):
    error = NodeTaskError(protocol.KIND_FAILED, "why", error_type=sent.__name__)
    raised = _raised_for(monkeypatch, tmp_path, call, error)
    assert type(raised) is sent and str(raised) == "why"


@pytest.mark.parametrize(
    ("call", "sent", "rebuilt"),
    [
        (_loudness, loudness.LoudnessError, loudness.LoudnessUnmeasurable),
        (_voice, voice.VoiceError, voice.VoiceUnanalysable),
    ],
    ids=_names,
)
def test_an_error_marked_a_file_fault_comes_back_as_one(monkeypatch, tmp_path, call, sent, rebuilt):
    error = NodeTaskError(protocol.KIND_FAILED, "why", error_type=sent.__name__, extra={"file_fault": True})
    assert type(_raised_for(monkeypatch, tmp_path, call, error)) is rebuilt


@pytest.mark.parametrize(
    ("call", "base"),
    [
        (_loudness, loudness.LoudnessError),
        (_voice, voice.VoiceError),
        (_fingerprint, fingerprint.FingerprintError),
        (_credits, frames.FrameDecodeError),
        (_credits, textdet_helper.TextDetUnavailableError),
    ],
    ids=_names,
)
def test_an_error_class_added_to_a_steps_family_comes_back_as_itself(monkeypatch, tmp_path, call, base):
    """The known classes were listed by hand, and one a stopping node sends was missing from the list."""
    child = type("AddedChildError", (base,), {})
    grandchild = type("AddedGrandchildError", (child,), {})
    error = NodeTaskError(protocol.KIND_FAILED, "why", error_type="AddedGrandchildError")
    assert type(_raised_for(monkeypatch, tmp_path, call, error)) is grandchild
