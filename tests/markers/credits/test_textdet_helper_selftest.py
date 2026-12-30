"""The helper process: its GPU self-test, its choice of backend and when it is absent."""

# ruff: noqa: F811 - imported fixtures

from __future__ import annotations

import subprocess
import sys
from types import SimpleNamespace

import numpy as np
import pytest

from media_preview_generator.markers.credits import textdet_helper as th
from media_preview_generator.markers.credits.textdet_helper import TextDetState
from tests.markers.credits.textdet_pool_helpers import clock  # noqa: F401 - fixtures
from tests.markers.fakes import SettableClock


def boxes_for(count, shift=0):
    """One frame's boxes: ``count`` of them, each ``shift`` pixels right of where the other side puts it."""
    return tuple((10 + shift, 10 + 30 * n, 60 + shift, 30 + 30 * n) for n in range(count))


class FakeDetector:
    def __init__(self, counts, per_frame_s, clock, shift=0, large_shift=0):
        self.counts, self.per_frame_s, self.clock, self.shift = counts, per_frame_s, clock, shift
        self.large_shift = large_shift

    def detect(self, frames):
        self.clock.now += self.per_frame_s * len(frames)
        shift = self.large_shift if frames.shape[1] > 180 else self.shift
        return [boxes_for(n, shift) for n in self.counts[: len(frames)]]

    def read_scripts(self, planes):
        return [[] for _ in planes]


@pytest.mark.parametrize(
    ("gpu_counts", "gpu_shift", "gpu_s", "use_gpu", "same"),
    [
        ([1, 0, 3], 0, 0.005, True, True),
        # A GPU worker's work runs on its GPU: a slower GPU is still used.
        ([1, 0, 3], 0, 0.030, True, True),
        ([1, 1, 3], 0, 0.005, False, False),
        # The same number of boxes in other places. The roll rule reads row[3], so this backend answers
        # differently from the CPU path on every file with an overlay or a band step, and a count test
        # passes it.
        ([1, 0, 3], 40, 0.005, False, False),
    ],
    ids=["same-boxes-and-faster", "same-boxes-and-slower", "different-counts", "same-counts-other-places"],
)
def test_the_self_test_needs_the_same_boxes_whatever_the_speed(gpu_counts, gpu_shift, gpu_s, use_gpu, same):
    clock = SettableClock(0.0)
    frames = np.zeros((3, 180, 320), np.uint8)
    gpu = FakeDetector(gpu_counts, gpu_s, clock, shift=gpu_shift)
    result = th.self_test(gpu, FakeDetector([1, 0, 3], 0.018, clock), frames, clock=clock, warmup=1)
    assert (result.use_gpu, result.same_boxes) == (use_gpu, same)
    assert result.cpu_ms == pytest.approx(18.0) and result.gpu_ms == pytest.approx(gpu_s * 1000)


@pytest.mark.parametrize(("large_shift", "use_gpu"), [(0, True), (40, False)], ids=["same", "other-places"])
def test_the_self_test_compares_the_boxes_at_640x360_too(large_shift, use_gpu):
    # The detector's larger reading sends 640x360 frames to the same helper. A GPU that finds the CPU's boxes at
    # 320x180 and other ones at 640x360 would answer differently from the CPU on every file read at that size.
    clock = SettableClock(0.0)
    frames = np.zeros((3, 180, 320), np.uint8)
    large = np.zeros((2, 360, 640), np.uint8)
    gpu = FakeDetector([1, 0, 3], 0.005, clock, large_shift=large_shift)
    result = th.self_test(gpu, FakeDetector([1, 0, 3], 0.018, clock), frames, clock=clock, warmup=1,
                          large_frames=large)  # fmt: skip
    assert (result.same_boxes, result.same_boxes_large, result.use_gpu) == (True, not large_shift, use_gpu)
    assert result.gpu_ms == pytest.approx(5.0)  # timed on the 320x180 frames only: what the helper mostly serves
    if not use_gpu:
        assert result.cpu_reason() == "the GPU got 1 of 5 test pictures wrong"


def test_the_self_test_warms_both_detectors_before_timing():
    clock = SettableClock(0.0)
    frames = np.zeros((6, 180, 320), np.uint8)
    gpu, cpu = FakeDetector([0] * 6, 0.001, clock), FakeDetector([0] * 6, 0.002, clock)
    seen: list[int] = []
    for detector in (gpu, cpu):
        detected = detector.detect
        detector.detect = lambda frames, detected=detected: (seen.append(len(frames)), detected(frames))[1]
    th.self_test(gpu, cpu, frames, clock=clock, warmup=2)
    assert th.SELFTEST_ROUNDS == 7
    assert seen == [2, 2] + [6, 6] * 7  # warm-up on both, then one timed pair per round


class TestAvailability:
    @pytest.fixture(autouse=True)
    def _fresh(self, monkeypatch, tmp_path):
        th.forget_text_detection_state()
        self.model = tmp_path / "model.onnx"
        self.model.write_bytes(b"m")
        monkeypatch.setenv(th.MODEL_ENV, str(self.model))
        self.rec_model = tmp_path / "rec.onnx"
        self.rec_model.write_bytes(b"r")
        monkeypatch.setenv(th.REC_MODEL_ENV, str(self.rec_model))
        monkeypatch.setattr(th, "_find_spec", lambda name: object())
        self.now = [1000.0]
        monkeypatch.setattr(th, "_monotonic", lambda: self.now[0])
        self.runs: list[tuple[list[str], dict]] = []
        yield
        th.forget_text_detection_state()

    def _run(self, monkeypatch, result):
        def run(cmd, **kwargs):
            self.runs.append((cmd, kwargs))
            if isinstance(result, BaseException):
                raise result
            return result

        monkeypatch.setattr(th.subprocess, "run", run)

    def test_a_passing_check_is_available_and_kept(self, monkeypatch):
        self._run(monkeypatch, SimpleNamespace(returncode=0, stdout="", stderr=""))
        assert th.text_detection_state() is TextDetState.AVAILABLE
        assert th.text_detection_status() == (True, "")
        self.now[0] += 10_000
        assert th.text_detection_state() is TextDetState.AVAILABLE
        assert len(self.runs) == 1
        command, kwargs = self.runs[0]
        assert command[1:] == [
            "-m", th.MODULE, "--check", "--model", str(self.model), "--rec-model", str(self.rec_model)
        ]  # fmt: skip
        # A check that never returns would hold _state_lock, and with it every Settings readiness call in the
        # single gunicorn worker.
        assert kwargs["timeout"] == th.CHECK_TIMEOUT_S
        assert kwargs["capture_output"] is True and kwargs["text"] is True

    @pytest.mark.parametrize("missing", ["onnxruntime", "cv2", "pyclipper"])
    def test_missing_packages_are_absent_without_running_anything(self, monkeypatch, missing):
        monkeypatch.setattr(th, "_find_spec", lambda name: None if name == missing else object())
        self._run(monkeypatch, AssertionError("must not run"))
        assert th.text_detection_status() == (
            False,
            "Needs ONNX Runtime and OpenCV, which the Docker image includes; they aren't installed here",
        )
        assert th.text_detection_state() is TextDetState.ABSENT

    def test_a_missing_model_is_absent(self, monkeypatch):
        self.model.unlink()
        self._run(monkeypatch, AssertionError("must not run"))
        assert th.text_detection_status() == (
            False,
            f"Needs the text detection model, which the Docker image includes; it isn't at {self.model}",
        )

    def test_a_missing_recognition_model_is_absent(self, monkeypatch):
        # The card at a credits start is read with it: without it credit text can't answer
        # as the image does, so it is as unavailable as without the detection model.
        self.rec_model.unlink()
        self._run(monkeypatch, AssertionError("must not run"))
        assert th.text_detection_status() == (
            False,
            f"Needs the text recognition model, which the Docker image includes; it isn't at {self.rec_model}",
        )

    def test_a_check_that_says_absent_is_absent_with_its_reason(self, monkeypatch):
        self._run(
            monkeypatch,
            SimpleNamespace(
                returncode=th.CHECK_ABSENT_CODE,
                stdout=f"The text detection model at {self.model} isn't the expected file\n",
                stderr="",
            ),
        )
        assert th.text_detection_status() == (
            False,
            f"The text detection model at {self.model} isn't the expected file",
        )
        self.now[0] += 10_000
        th.text_detection_state()
        assert len(self.runs) == 1  # absent is kept for the process

    @pytest.mark.parametrize(
        "result",
        [
            subprocess.TimeoutExpired("python", 30),
            OSError("exec"),
            SimpleNamespace(returncode=1, stdout="", stderr="Traceback"),
        ],
    )
    def test_a_check_that_does_not_answer_is_unknown_and_asked_again_after_10_minutes(
        self, monkeypatch, result, loguru_caplog
    ):
        loguru_caplog.set_level("DEBUG")
        self._run(monkeypatch, result)
        assert th.text_detection_status() == (
            False,
            "The text detection check didn't answer; it is checked again in 10 minutes",
        )
        assert "Text detection check" in loguru_caplog.text  # why it didn't answer
        self.now[0] += 599
        assert th.text_detection_state() is TextDetState.UNKNOWN and len(self.runs) == 1
        self.now[0] += 2
        th.text_detection_state()
        assert len(self.runs) == 2


def test_importing_the_helper_module_loads_no_onnxruntime_or_opencv():
    heavy = "('onnxruntime', 'cv2', 'pyclipper', 'onnxruntime_ep_webgpu')"
    code = ("import sys, media_preview_generator.markers.credits.textdet_helper; "
            f"print(sorted(m for m in {heavy} if m in sys.modules))")  # fmt: skip
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout.strip()
    assert out == "[]"


def _child(*argv: str) -> subprocess.CompletedProcess:
    """A real Python child: ``main`` redirects the process's stdout for good, so it can't run in this one."""
    return subprocess.run([sys.executable, *argv], capture_output=True, text=True, timeout=60)


def test_a_model_that_isnt_there_makes_the_check_say_absent_in_one_line(tmp_path):
    missing = tmp_path / "missing.onnx"

    done = _child("-m", th.MODULE, "--check", "--model", str(missing))

    assert done.returncode == th.CHECK_ABSENT_CODE, done.stderr
    (line,) = done.stdout.splitlines()
    assert f"it isn't at {missing}" in line


def test_packages_that_dont_import_make_the_check_say_absent_in_one_line():
    code = (f"import sys; sys.modules['onnxruntime'] = None; from {th.MODULE} import main; "
            "sys.exit(main(['--check']))")  # fmt: skip

    done = _child("-c", code)

    assert done.returncode == th.CHECK_ABSENT_CODE, done.stderr
    (line,) = done.stdout.splitlines()
    assert line.startswith(f"{th.NOT_INSTALLED} (")


class PacedDetector:
    """A detector whose per-frame cost and box counts can change round by round.

    The warm-up call takes the first value of each list; the last value repeats once the list runs out.
    """

    def __init__(self, counts, per_frame_s, clock):
        self.counts, self.per_frame_s, self.clock = list(counts), list(per_frame_s), clock

    def detect(self, frames):
        cost = self.per_frame_s.pop(0) if len(self.per_frame_s) > 1 else self.per_frame_s[0]
        counts = self.counts.pop(0) if len(self.counts) > 1 else self.counts[0]
        self.clock.now += cost * len(frames)
        return [boxes_for(n) for n in counts[: len(frames)]]


@pytest.mark.parametrize("ratio", [0.1, 30.0])
@pytest.mark.parametrize("same_text", [True, False])
@pytest.mark.parametrize("same_large", [True, False])
@pytest.mark.parametrize("same_boxes", [True, False])
def test_the_speed_ratio_never_decides(ratio, same_boxes, same_large, same_text):
    # The timing is logged for information; the boxes, at both sizes, and the words decide.
    result = th.SelfTest(5.0, 10.0, ratio, same_boxes, same_large, same_text)
    assert result.use_gpu is (same_boxes and same_large and same_text)


def _self_test(gpu_rounds_s: list[float], cpu_rounds_s: list[float]) -> th.SelfTest:
    """The self-test on detectors whose timed rounds cost these seconds per frame (warm-up free)."""
    clock = SettableClock(0.0)
    frames = np.zeros((3, 180, 320), np.uint8)
    gpu = PacedDetector([[1, 0, 3]], [0.0, *gpu_rounds_s], clock)
    cpu = PacedDetector([[1, 0, 3]], [0.0, *cpu_rounds_s], clock)
    return th.self_test(gpu, cpu, frames, clock=clock, warmup=1)


@pytest.mark.parametrize(
    ("gpu_rounds_s", "cpu_rounds_s", "expected"),
    [
        # One slow GPU round: a single sample would log a ratio of 10; the other six rounds outvote it.
        ([0.100, *[0.001] * 6], [0.010] * 7, (1.0, 10.0, 0.1, True)),
        # A GPU fast in one round only: six of seven back-to-back rounds say 0.95 of the CPU's time, so that is what
        # the log reports, not its luckiest round.
        ([0.004, 0.0095, 0.100, *[0.0095] * 4], [0.010] * 7, (9.5, 10.0, 0.95, True)),
        # Host load slows both sides in round 3: its ratio (0.5) is the others', so nothing changes.
        ([0.005, 0.005, 0.050, *[0.005] * 4], [0.010, 0.010, 0.100, *[0.010] * 4], (5.0, 10.0, 0.5, True)),
        # The same rounds with no load at all: the same logged ratio.
        ([0.005] * 7, [0.010] * 7, (5.0, 10.0, 0.5, True)),
        # Each round's own ratio, not the ratio of the two medians: rounds 4-7 slow the GPU (another job on the
        # card), rounds 5-7 the whole host. Six of seven back-to-back rounds say the GPU takes half the CPU's time;
        # the medians say 10 vs 10.
        ([*[0.005] * 3, *[0.010] * 4], [*[0.010] * 4, *[0.020] * 3], (10.0, 10.0, 0.5, True)),
        # The CPU busy in six rounds of seven while the GPU isn't: six back-to-back rounds say 0.475.
        ([0.0095] * 7, [0.020, 0.020, 0.010, *[0.020] * 4], (9.5, 20.0, 0.475, True)),
    ],
    ids=[
        "one-slow-gpu-round",
        "one-lucky-gpu-round",
        "load-on-both-sides",
        "no-load",
        "per-round-not-medians",
        "cpu-busy-in-most-rounds",
    ],
)
def test_the_logged_ratio_is_the_median_per_round_ratio(gpu_rounds_s, cpu_rounds_s, expected):
    result = _self_test(gpu_rounds_s, cpu_rounds_s)
    assert (result.gpu_ms, result.cpu_ms, result.ratio, result.use_gpu) == expected


@pytest.mark.parametrize(
    ("result", "reason"),
    [
        (th.SelfTest(1.0, 10.0, 0.1, False, pictures=31, wrong=3), "the GPU got 3 of 31 test pictures wrong"),
        (
            th.SelfTest(20.0, 10.0, 2.0, False, False, pictures=31, wrong=4, blank=1),
            "the GPU got 4 of 31 test pictures wrong (1 with no text at all)",
        ),
        (
            th.SelfTest(1.0, 10.0, 0.1, True, False, pictures=31, wrong=1, blank=1),
            "the GPU got 1 of 31 test pictures wrong (it found no text in it)",
        ),
        (
            th.SelfTest(1.0, 10.0, 0.1, False, pictures=31, wrong=2, blank=2),
            "the GPU got 2 of 31 test pictures wrong (it found no text in both)",
        ),
        (th.SelfTest(1.0, 10.0, 0.1, False), "the GPU got the test pictures wrong"),
    ],
    ids=["no-blank", "some-blank", "one-blank", "all-blank", "no-counts"],
)
def test_the_cpu_reason_counts_the_pictures_the_gpu_got_wrong(result, reason):
    assert result.cpu_reason() == reason


def test_boxes_that_differ_in_any_round_fail_the_self_test():
    clock = SettableClock(0.0)
    frames = np.zeros((3, 180, 320), np.uint8)
    gpu = PacedDetector([[1, 0, 3], [1, 0, 3], [1, 0, 3], [9, 9, 9]], [0.001], clock)
    cpu = PacedDetector([[1, 0, 3]], [0.010], clock)
    result = th.self_test(gpu, cpu, frames, clock=clock, warmup=1)
    assert result.same_boxes is False and result.use_gpu is False


class StubDetector:
    """A stand-in :class:`textdet.TextDetector` that costs a fixed time per frame on a fake clock."""

    def __init__(self, counts, ms_per_frame, clock, *, backend, fail_after=None, shift=0, large_shift=0):
        self.counts, self.ms_per_frame, self.clock = counts, ms_per_frame, clock
        self.backend, self._fail_after, self._calls, self.shift = backend, fail_after, 0, shift
        self.large_shift = large_shift

    def detect(self, frames):
        self._calls += 1
        if self._fail_after is not None and self._calls > self._fail_after:
            raise RuntimeError("the device was lost")
        self.clock.now += self.ms_per_frame * len(frames) / 1000.0
        shift = self.large_shift if frames.shape[1] > 180 else self.shift
        return [boxes_for(n, shift) for n in self.counts[: len(frames)]]


class StubTextDet:
    """The helper process's whole view of :mod:`textdet`, so ``_start_detector``'s branches can be driven directly."""

    class TextDetError(Exception):
        pass

    class ModelError(TextDetError):
        pass

    class GpuSessionError(TextDetError):
        pass

    def __init__(
        self,
        clock,
        *,
        addresses=("0000:02:00.0",),
        gpu_ms=1.0,
        cpu_ms=10.0,
        gpu_counts=None,
        gpu_shift=0,
        gpu_large_shift=0,
        webgpu_error=None,
        cpu_error=None,
        gpu_fail_after=None,
        openvino=("{domain: 0 bus: 0x65 device: 0 function: 0}", "{domain: 0 bus: 0x2 device: 0 function: 0}"),
    ):
        self.clock = clock
        self.devices = [SimpleNamespace(device=SimpleNamespace(metadata={"pci_bus_id": pci})) for pci in addresses]
        self.openvino_gpus = [SimpleNamespace(ep_metadata={"DEVICE_PCI_INFO": info}) for info in openvino]
        self.gpu_ms, self.cpu_ms = gpu_ms, cpu_ms
        self.gpu_counts = gpu_counts if gpu_counts is not None else list(range(th.SELFTEST_FRAMES))
        self.gpu_shift, self.gpu_large_shift = gpu_shift, gpu_large_shift
        self.cpu_counts = list(range(th.SELFTEST_FRAMES))
        self.frame_sizes: list[tuple] = []
        self.webgpu_error, self.cpu_error, self.gpu_fail_after = webgpu_error, cpu_error, gpu_fail_after
        self.cpu_sessions: list[tuple] = []
        self.gpu_sessions: list = []
        self.listed = 0

    def cpu_session(self, model, threads=2):
        if self.cpu_error is not None:
            raise self.cpu_error
        self.cpu_sessions.append((model, threads))
        return "cpu-session"

    def webgpu_devices(self):
        self.listed += 1
        return self.devices

    def openvino_devices(self):
        return self.openvino_gpus

    def gpu_session(self, model, device, threads=2):
        self.gpu_sessions.append(device)
        if self.webgpu_error is not None:
            raise self.webgpu_error
        return "gpu-session"

    def TextDetector(self, session, *, backend):  # the name textdet exports
        if backend == "cpu":
            return StubDetector(self.cpu_counts, self.cpu_ms, self.clock, backend="cpu")
        return StubDetector(self.gpu_counts, self.gpu_ms, self.clock, backend=backend,
                            fail_after=self.gpu_fail_after, shift=self.gpu_shift,
                            large_shift=self.gpu_large_shift)  # fmt: skip

    def synthetic_frames(self, count=20, scale=1):
        self.frame_sizes.append((count, scale))
        return np.zeros((count, 180 * scale, 320 * scale), np.uint8)


class StubReader:
    """A stand-in :class:`textrec.TextReader`: each frame's words, shifted on the GPU when a test says so."""

    def __init__(self, detector, *, differs=False):
        self.detector, self.differs = detector, differs

    def read(self, frames):
        word = "gpu" if self.differs and self.detector.backend != "cpu" else "cpu"
        return [[f"NAME {i} {word}."] for i in range(len(frames))]

    def read_scripts(self, frames):
        return [[] for _ in frames]


class StubTextRec:
    """The helper process's whole view of :mod:`textrec`."""

    def __init__(self, *, gpu_reads_differ=False, webgpu_error=None, script_webgpu_error=None):
        self.gpu_reads_differ, self.webgpu_error = gpu_reads_differ, webgpu_error
        self.script_webgpu_error = script_webgpu_error
        self.cpu_sessions: list[tuple] = []
        self.gpu_sessions: list = []
        self.script_sessions: list[tuple] = []
        self.readers: list[list] = []

    def cpu_session(self, model, threads=2):
        self.cpu_sessions.append((model, threads))
        return "cpu-rec-session"

    def gpu_session(self, model, device, threads=2):
        self.gpu_sessions.append(device)
        if self.webgpu_error is not None:
            raise self.webgpu_error
        return "gpu-rec-session"

    def script_cpu_session(self, model, threads=2):
        self.script_sessions.append(("cpu", model))
        return f"cpu-script-session {model}"

    def script_gpu_session(self, model, device, threads=2):
        self.script_sessions.append(("webgpu", model))
        if self.script_webgpu_error is not None:
            raise self.script_webgpu_error
        return f"gpu-script-session {model}"

    def verify_script_model(self, path):
        with open(path, "rb") as fh:
            if fh.read() == b"wrong":
                raise StubTextDet.ModelError(f"The text recognition model at {path} isn't the expected file")

    def TextReader(self, detector, session, scripts=()):  # the name textrec exports
        self.readers.append(list(scripts))
        return StubReader(detector, differs=self.gpu_reads_differ)


@pytest.mark.parametrize("error", [OSError("no libvulkan.so.1"), ValueError("a ctypes surprise")])
def test_a_vulkan_listing_that_breaks_is_left_to_the_session(monkeypatch, error):
    # Anything going wrong in the check itself skips it: it must never read as the GPU failing.
    import ctypes

    def broken(name):
        raise error

    monkeypatch.setattr(ctypes, "CDLL", broken)
    assert th._vulkan_adapters() is None


class TestHelperProcessBackendChoice:
    """``_start_detector``: what the helper process serves with, and the reason its ready line gives."""

    @pytest.fixture
    def selftest_clock(self, monkeypatch):
        selftest_clock = SettableClock(0.0)
        monkeypatch.setattr(th, "_perf_counter", selftest_clock)
        return selftest_clock

    @pytest.fixture(autouse=True)
    def adapters(self, monkeypatch):
        """The Vulkan devices the helper's own environment exposes: one hardware GPU unless a test says otherwise."""
        listed = [[("Test GPU", th.VK_DISCRETE_GPU)]]
        monkeypatch.setattr(th, "_vulkan_adapters", lambda: listed[0])
        return listed

    def _start(self, stub, rec=None, **overrides):
        args = SimpleNamespace(
            backend="webgpu", model="/models/det.onnx", rec_model="/models/rec.onnx", script_dir="/models/none",
            threads=2, pci_bus_id="0000:02:00.0", selftest=True,
        )  # fmt: skip
        for name, value in overrides.items():
            setattr(args, name, value)
        return th._start_detector(stub, rec if rec is not None else StubTextRec(), args)

    def test_a_gpu_that_is_clearly_faster_wins(self, selftest_clock):
        stub = StubTextDet(selftest_clock, gpu_ms=1.0, cpu_ms=10.0)
        detector, ready = self._start(stub)
        assert detector.backend == "webgpu"
        assert ready == {
            "backend": "webgpu",
            "selftest": {
                "gpu_ms": 1.0,
                "cpu_ms": 10.0,
                "ratio": 0.1,
                "same_boxes": True,
                "same_boxes_large": True,
                "same_text": True,
                "pictures": 31,
                "wrong": 0,
                "blank": 0,
                "examples": (),
            },
            "reason": "",
        }
        # 20 frames at 320x180 timed, 8 at 640x360 compared, and 3 at the 1280x720 a card is read at read.
        assert stub.frame_sizes == [(20, 1), (8, 2), (3, 4)]

    def test_a_slower_gpu_still_serves_from_the_gpu(self, selftest_clock):
        # The worker is a GPU worker: its text detection runs on its GPU when the GPU finds the CPU's boxes.
        stub = StubTextDet(selftest_clock, gpu_ms=20.0, cpu_ms=10.0)
        detector, ready = self._start(stub)
        assert detector.backend == "webgpu"
        assert ready == {
            "backend": "webgpu",
            "selftest": {
                "gpu_ms": 20.0,
                "cpu_ms": 10.0,
                "ratio": 2.0,
                "same_boxes": True,
                "same_boxes_large": True,
                "same_text": True,
                "pictures": 31,
                "wrong": 0,
                "blank": 0,
                "examples": (),
            },
            "reason": "",
        }

    @pytest.mark.parametrize("selftest", [True, False], ids=["first-start", "restart"])
    @pytest.mark.parametrize(
        "listed",
        [
            [("llvmpipe (LLVM 19.1.1, 256 bits)", th.VK_CPU)],
            # Named as a software renderer whatever type the driver reports.
            [("SwiftShader Device (Subzero)", th.VK_OTHER)],
        ],
        ids=["llvmpipe", "swiftshader"],
    )
    def test_a_software_adapter_is_not_a_gpu(self, selftest_clock, adapters, listed, selftest):
        # Dawn runs on whichever adapter the helper's Vulkan environment leaves it; llvmpipe finds the CPU's boxes, so
        # only this check keeps a GPU worker's text detection off a software renderer.
        adapters[0] = listed
        stub = StubTextDet(selftest_clock)
        detector, ready = self._start(stub, selftest=selftest)
        assert detector.backend == "cpu"
        assert ready == {
            "backend": "cpu",
            "selftest": None,
            "reason": f"WebGPU would run on {listed[0][0]}, a software renderer, not on this GPU",
        }
        assert stub.gpu_sessions == []  # checked before a session is built on it

    @pytest.mark.parametrize(
        "listed",
        [
            [("Test GPU", th.VK_DISCRETE_GPU), ("llvmpipe (LLVM 19.1.1, 256 bits)", th.VK_CPU)],
            [("Test iGPU", th.VK_INTEGRATED_GPU)],
            [("Virtual GPU", th.VK_VIRTUAL_GPU)],
            # Nothing listed, or Vulkan couldn't be asked: the WebGPU session itself says whether there's an adapter.
            [],
            None,
        ],
        ids=["hardware-beside-llvmpipe", "integrated", "virtual", "none-listed", "unknown"],
    )
    def test_anything_but_a_lone_software_renderer_is_left_to_the_session(self, selftest_clock, adapters, listed):
        adapters[0] = listed
        detector, ready = self._start(StubTextDet(selftest_clock))
        assert detector.backend == "webgpu" and ready["backend"] == "webgpu"

    def test_a_gpu_that_finds_different_boxes_serves_from_the_cpu(self, selftest_clock):
        stub = StubTextDet(selftest_clock, gpu_ms=1.0, cpu_ms=10.0, gpu_counts=[99] * th.SELFTEST_FRAMES)
        detector, ready = self._start(stub)
        assert detector.backend == "cpu"
        assert ready["reason"] == "the GPU got 28 of 31 test pictures wrong"
        assert ready["selftest"]["same_boxes"] is False

    def test_a_gpu_that_finds_the_same_boxes_elsewhere_serves_from_the_cpu(self, selftest_clock):
        # Same count, other places. The roll rule reads where a frame's text is, so this backend would
        # answer differently from the CPU path on every file with an overlay or a band step -- and the
        # self-test is the only runtime check there is.
        stub = StubTextDet(selftest_clock, gpu_ms=1.0, cpu_ms=10.0, gpu_shift=40)
        detector, ready = self._start(stub)
        assert detector.backend == "cpu"
        assert ready["reason"] == "the GPU got 19 of 31 test pictures wrong"
        assert ready["selftest"]["same_boxes"] is False

    def test_a_gpu_that_finds_other_boxes_at_640x360_serves_from_the_cpu(self, selftest_clock):
        stub = StubTextDet(selftest_clock, gpu_ms=1.0, cpu_ms=10.0, gpu_large_shift=40)
        detector, ready = self._start(stub)
        assert detector.backend == "cpu"
        assert ready["reason"] == "the GPU got 7 of 31 test pictures wrong"
        assert (ready["selftest"]["same_boxes"], ready["selftest"]["same_boxes_large"]) == (True, False)

    def test_a_self_test_that_fails_part_way_through_serves_from_the_cpu(self, selftest_clock):
        stub = StubTextDet(selftest_clock, gpu_fail_after=2)
        detector, ready = self._start(stub)
        assert detector.backend == "cpu"
        assert ready["selftest"] is None
        assert ready["reason"] == "the WebGPU session failed: RuntimeError: the device was lost"
        # A failure, not a verdict on the GPU: the parent tries the GPU again later.
        assert ready["failed"] is True

    @pytest.mark.parametrize(
        "listed", [[("Test GPU", th.VK_DISCRETE_GPU)], [], None], ids=["hardware-listed", "none-listed", "unknown"]
    )
    def test_a_gpu_session_error_is_a_cpu_fallback_not_a_crash(self, selftest_clock, adapters, listed):
        # Dawn gave no adapter, whatever Vulkan lists (a GPU Dawn rejects, say): the GPU can't run text detection here,
        # a verdict for the process rather than a failure that is tried again. A GPU that has served and then comes back
        # this way is a failure all the same (_accept_gpu_helper).
        adapters[0] = listed
        stub = StubTextDet(
            selftest_clock, webgpu_error=StubTextDet.GpuSessionError("providers: ['CPUExecutionProvider']")
        )
        detector, ready = self._start(stub)
        assert detector.backend == "cpu"
        assert ready["backend"] == "cpu"
        assert ready["reason"].startswith("this GPU has no usable WebGPU adapter: ")
        assert "failed" not in ready

    def test_no_ep_device_for_this_gpu_serves_from_the_cpu(self, selftest_clock):
        stub = StubTextDet(selftest_clock, addresses=("0000:07:00.0", "0000:65:00.0"))
        detector, ready = self._start(stub)
        assert detector.backend == "cpu"
        assert ready["reason"] == "no WebGPU device is this GPU (2 found)"
        assert stub.gpu_sessions == []  # no session was built on someone else's device

    def test_the_session_is_built_on_the_workers_own_ep_device(self, selftest_clock):
        stub = StubTextDet(selftest_clock, addresses=("0000:07:00.0", "0000:02:00.0"))
        detector, ready = self._start(stub)
        assert detector.backend == "webgpu" and ready["backend"] == "webgpu"
        assert stub.gpu_sessions == [stub.devices[1]]

    def test_openvino_runs_on_the_workers_own_gpu_after_the_same_self_test(self, selftest_clock, monkeypatch):
        monkeypatch.setattr(th, "_vulkan_adapters", lambda: pytest.fail("OpenVINO doesn't run on Vulkan"))
        stub = StubTextDet(selftest_clock)
        detector, ready = self._start(stub, backend="openvino")
        assert detector.backend == "openvino" and ready["backend"] == "openvino"
        assert ready["selftest"]["pictures"] == 31 and ready["selftest"]["wrong"] == 0
        assert stub.gpu_sessions == [stub.openvino_gpus[1]]
        assert stub.listed == 0  # WebGPU's plugin isn't loaded beside it

    @pytest.mark.parametrize(
        ("stub", "reason"),
        [
            ({"openvino": ()}, "no OpenVINO device is this GPU (0 found)"),
            ({"webgpu_error": RuntimeError("no kernel")}, "the OpenVINO session failed: RuntimeError: no kernel"),
            ({"webgpu_error": StubTextDet.GpuSessionError("on the CPU")},
             "this GPU has no usable OpenVINO adapter: on the CPU"),
            ({"gpu_shift": 1}, "the GPU got 19 of 31 test pictures wrong"),
        ],
        ids=["no-device", "failed", "no-provider", "other-boxes"],
    )  # fmt: skip
    def test_openvino_that_cant_serve_says_why(self, selftest_clock, stub, reason):
        detector, ready = self._start(StubTextDet(selftest_clock, **stub), backend="openvino")
        assert detector.backend == "cpu" and ready["backend"] == "cpu"
        assert ready["reason"].startswith(reason)

    def test_a_cpu_helper_never_lists_the_vulkan_adapters(self, selftest_clock, monkeypatch):
        monkeypatch.setattr(th, "_vulkan_adapters", lambda: pytest.fail("a CPU helper has no adapter to check"))
        detector, _ready = self._start(StubTextDet(selftest_clock), backend="cpu")
        assert detector.backend == "cpu"

    def test_no_selftest_keeps_the_gpu_and_builds_no_cpu_session(self, selftest_clock):
        stub = StubTextDet(selftest_clock, gpu_ms=99.0, cpu_ms=1.0)
        detector, ready = self._start(stub, selftest=False)
        assert detector.backend == "webgpu"
        assert ready == {"backend": "webgpu", "selftest": None, "reason": ""}
        assert stub.cpu_sessions == []

    def test_a_cpu_helper_never_looks_at_the_gpu(self, selftest_clock):
        stub = StubTextDet(selftest_clock)
        detector, ready = self._start(stub, backend="cpu")
        assert detector.backend == "cpu"
        assert ready == {"backend": "cpu", "selftest": None, "reason": ""}
        assert stub.listed == 0
        assert stub.cpu_sessions == [("/models/det.onnx", 2)]

    @pytest.mark.parametrize(("backend", "selftest"), [("cpu", True), ("webgpu", False)])
    def test_the_script_models_present_run_where_the_latin_one_does(self, selftest_clock, tmp_path, backend, selftest):
        (tmp_path / "ch_PP-OCRv5_rec_mobile.onnx").write_bytes(b"x")
        stub, rec = StubTextDet(selftest_clock), StubTextRec()
        self._start(stub, rec, backend=backend, selftest=selftest, script_dir=str(tmp_path))
        assert rec.script_sessions == [(backend, str(tmp_path / "ch_PP-OCRv5_rec_mobile.onnx"))]
        assert len(rec.readers[0]) == 1

    def test_a_script_model_that_isnt_its_pinned_file_is_left_out_and_the_rest_reads(self, selftest_clock, tmp_path):
        (tmp_path / "ch_PP-OCRv5_rec_mobile.onnx").write_bytes(b"wrong")
        (tmp_path / "korean_PP-OCRv5_rec_mobile.onnx").write_bytes(b"x")
        rec = StubTextRec()
        engine, ready = self._start(StubTextDet(selftest_clock), rec, backend="cpu", script_dir=str(tmp_path))
        assert engine.backend == "cpu"
        assert rec.script_sessions == [("cpu", str(tmp_path / "korean_PP-OCRv5_rec_mobile.onnx"))]
        assert ready["scripts"] == [
            f"The text recognition model at {tmp_path / 'ch_PP-OCRv5_rec_mobile.onnx'} isn't the expected file, "
            "so it is left out"
        ]

    def test_script_models_that_fail_on_the_gpu_read_on_the_cpu_and_the_gpu_keeps_the_rest(
        self, selftest_clock, tmp_path
    ):
        model = tmp_path / "ch_PP-OCRv5_rec_mobile.onnx"
        model.write_bytes(b"x")
        rec = StubTextRec(script_webgpu_error=RuntimeError("EP_FAIL"))
        engine, ready = self._start(StubTextDet(selftest_clock), rec, selftest=False, script_dir=str(tmp_path))
        assert engine.backend == "webgpu" and "failed" not in ready
        assert rec.script_sessions == [("webgpu", str(model)), ("cpu", str(model))]
        assert rec.readers[0] == [f"cpu-script-session {model}"]
        assert ready["scripts"] == ["the other scripts' models read on the CPU: RuntimeError: EP_FAIL"]

    def test_without_script_models_the_reader_reads_latin_only(self, selftest_clock):
        rec = StubTextRec()
        self._start(StubTextDet(selftest_clock), rec, backend="cpu")
        assert rec.script_sessions == [] and rec.readers == [[]]

    def test_a_bad_model_is_reported_not_swallowed(self, selftest_clock):
        stub = StubTextDet(selftest_clock, webgpu_error=StubTextDet.ModelError("isn't the expected file"))
        with pytest.raises(StubTextDet.ModelError):
            self._start(stub)


class _Reads(FakeDetector):
    def __init__(self, word, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.word = word

    def read(self, planes):
        return [[self.word] for _ in planes]


def test_the_self_test_needs_the_same_words_too():
    clock = SettableClock(0.0)
    frames = np.zeros((4, 180, 320), np.uint8)
    card = np.zeros((1, 720, 1280), np.uint8)
    gpu = _Reads("NAME 0 gpu.", [1] * 4, 0.001, clock)
    cpu = _Reads("NAME 0 cpu.", [1] * 4, 0.002, clock)
    result = th.self_test(gpu, cpu, frames, clock=clock, warmup=1, read_frames=card)
    assert (result.same_boxes, result.same_text, result.use_gpu) == (True, False, False)
    assert result.cpu_reason() == "the GPU got 1 of 5 test pictures wrong"
    same = th.self_test(cpu, cpu, frames, clock=clock, warmup=1, read_frames=card)
    assert same.same_text and same.use_gpu


def test_the_self_test_needs_the_same_words_from_the_other_scripts_models_too():
    class _ReadsScripts(_Reads):
        def read_scripts(self, planes):
            return [[self.word] for _ in planes]

    clock = SettableClock(0.0)
    frames = np.zeros((4, 180, 320), np.uint8)
    card = np.zeros((1, 720, 1280), np.uint8)
    gpu = _ReadsScripts("脚本 gpu", [1] * 4, 0.001, clock)
    cpu = _ReadsScripts("脚本 cpu", [1] * 4, 0.002, clock)
    gpu.read = cpu.read  # the Latin words agree
    result = th.self_test(gpu, cpu, frames, clock=clock, warmup=1, read_frames=card)
    assert (result.same_boxes, result.same_text, result.use_gpu) == (True, False, False)
    assert result.examples[0]["size"] == "card words, other scripts"


def test_the_self_tests_read_frames_are_the_size_a_card_is_read_at():
    from media_preview_generator.markers.credits import cards

    assert th.READ_SCALE == cards.READ_SCALE


def _helper_args() -> SimpleNamespace:
    return SimpleNamespace(backend="webgpu", model="/m/det.onnx", rec_model="/m/rec.onnx", script_dir="/m/none",
                           threads=2, pci_bus_id="0000:02:00.0", selftest=True)  # fmt: skip


def test_a_gpu_whose_reads_differ_serves_from_the_cpu_in_the_helper_process(monkeypatch):
    clock = SettableClock(0.0)
    monkeypatch.setattr(th, "_perf_counter", clock)
    monkeypatch.setattr(th, "_vulkan_adapters", lambda: [("Test GPU", th.VK_DISCRETE_GPU)])
    rec = StubTextRec(gpu_reads_differ=True)
    engine, ready = th._start_detector(StubTextDet(clock), rec, _helper_args())
    assert engine.backend == "cpu"
    assert ready["backend"] == "cpu" and ready["selftest"]["same_text"] is False
    assert ready["reason"] == "the GPU got 3 of 31 test pictures wrong"
    # Both models on each side: the recognition model's GPU session on the same EP device, a CPU session beside it.
    assert len(rec.gpu_sessions) == 1 and rec.cpu_sessions == [("/m/rec.onnx", 2)]


def test_a_recognition_session_that_fails_on_the_gpu_is_a_cpu_fallback_this_time(monkeypatch):
    clock = SettableClock(0.0)
    monkeypatch.setattr(th, "_perf_counter", clock)
    monkeypatch.setattr(th, "_vulkan_adapters", lambda: [("Test GPU", th.VK_DISCRETE_GPU)])
    rec = StubTextRec(webgpu_error=RuntimeError("EP_FAIL"))
    engine, ready = th._start_detector(StubTextDet(clock), rec, _helper_args())
    assert engine.backend == "cpu"
    assert ready["failed"] is True and "EP_FAIL" in ready["reason"]


class _Blank(FakeDetector):
    """A detector that finds nothing in the frames at ``blank_at`` and reads nothing there either."""

    def __init__(self, *args, blank_at=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.blank_at = blank_at

    def detect(self, frames):
        found = super().detect(frames)
        return [() if i in self.blank_at else boxes for i, boxes in enumerate(found)]


class TestSelfTestCounts:
    """How many test pictures the GPU got wrong, and how many of those it found no text in."""

    COUNTS = [1, 2, 3, 4, 5]

    def _run(self, gpu, **kwargs):
        clock = SettableClock(0.0)
        frames = np.zeros((len(self.COUNTS), 180, 320), np.uint8)
        cpu = FakeDetector(self.COUNTS, 0.01, clock)
        gpu.clock = clock
        return th.self_test(gpu, cpu, frames, clock=clock, warmup=1, **kwargs)

    def test_a_gpu_that_finds_nothing_in_two_pictures_is_a_driver_suspect(self):
        result = self._run(_Blank(self.COUNTS, 0.01, None, blank_at=(1, 3)))
        assert (result.pictures, result.wrong, result.blank) == (5, 2, 2)
        assert result.driver_suspect is True
        assert result.same_boxes is False and result.use_gpu is False
        assert "2 of 5" in result.cpu_reason() and "no text" in result.cpu_reason()

    def test_a_gpu_that_shifts_the_boxes_is_not_a_driver_suspect(self):
        result = self._run(FakeDetector(self.COUNTS, 0.01, None, shift=40))
        assert (result.pictures, result.wrong, result.blank) == (5, 5, 0)
        assert [(e["size"], e["frame"]) for e in result.examples] == [("320x180", 0), ("320x180", 1), ("320x180", 2)]
        assert result.driver_suspect is False
        assert result.cpu_reason() == "the GPU got 5 of 5 test pictures wrong"

    def test_a_wrong_picture_counts_once_however_many_rounds_show_it(self):
        result = self._run(_Blank(self.COUNTS, 0.01, None, blank_at=(0,)))
        assert (result.wrong, result.blank) == (1, 1)
        assert result.cpu_reason() == "the GPU got 1 of 5 test pictures wrong (it found no text in it)"

    def test_a_picture_the_gpu_has_no_answer_for_is_wrong_and_blank(self):
        result = self._run(FakeDetector(self.COUNTS[:3], 0.01, None))
        assert (result.wrong, result.blank, result.same_boxes) == (2, 2, False)

    def test_a_mix_of_blank_and_shifted_pictures_says_how_many_had_no_text(self):
        gpu = _Blank(self.COUNTS, 0.01, None, shift=40, blank_at=(4,))
        result = self._run(gpu)
        assert (result.wrong, result.blank) == (5, 1)
        assert result.driver_suspect is False
        assert result.cpu_reason() == "the GPU got 5 of 5 test pictures wrong (1 with no text at all)"

    def test_the_larger_and_read_pictures_are_counted_after_the_small_ones(self):
        gpu = _Reads("NAME gpu.", self.COUNTS, 0.01, None, large_shift=40)
        cpu = _Reads("NAME cpu.", self.COUNTS, 0.01, None)
        clock = SettableClock(0.0)
        gpu.clock = cpu.clock = clock
        frames = np.zeros((5, 180, 320), np.uint8)
        large = np.zeros((2, 360, 640), np.uint8)
        card = np.zeros((1, 720, 1280), np.uint8)
        result = th.self_test(gpu, cpu, frames, clock=clock, warmup=1, large_frames=large, read_frames=card)
        assert (result.same_boxes, result.same_boxes_large, result.same_text) == (True, False, False)
        assert (result.pictures, result.wrong, result.blank) == (8, 3, 0)
        # The bug report names each wrong picture by the size it was compared at.
        assert [(e["size"], e["frame"]) for e in result.examples] == [
            ("640x360", 0), ("640x360", 1), ("card words", 0)
        ]  # fmt: skip
