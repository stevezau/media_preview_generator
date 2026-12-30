# Pre- and post-processing below are adapted from rapidocr_onnxruntime 1.4.4 (ch_ppocr_det/text_detect.py and
# ch_ppocr_det/utils.py): Copyright (c) 2020 PaddlePaddle Authors, Licensed under the Apache License, Version 2.0
# (http://www.apache.org/licenses/LICENSE-2.0). See PP-OCRv4-det-NOTICE.txt.
"""Text boxes on credit frames: PP-OCRv4's detection model on ONNX Runtime.

Vendored because rapidocr_onnxruntime 1.4.4 caps Python below 3.13 and is no longer maintained. It must give the same
boxes: ``tests/markers/credits/test_textdet.py`` compares it with a verbatim copy on generated inputs. Left out:
recognition, angle classification, the "slow" box score. Shapely's polygon area and length are computed directly (a box
is a four-point polygon).

Imported only by the text detection helper process and tests: never by the web app.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import threading
from collections.abc import Callable, Sequence
from typing import Any, cast

import cv2
import numpy as np
import onnxruntime as ort
import pyclipper

from .roll_rule import FRAME_H, FRAME_W, Box

MODEL_FILE = "ch_PP-OCRv4_det_infer.onnx"
MODEL_SHA256 = "d2a7720d45a54257208b1e13e36a8479894cb74155a5efe29462512d42f49da9"
MODEL_SIZE = 4_745_517
INTRA_OP_THREADS = 2
MEAN = (0.5, 0.5, 0.5)
STD = (0.5, 0.5, 0.5)
THRESH = 0.3
BOX_THRESH = 0.5
MAX_CANDIDATES = 1000
UNCLIP_RATIO = 1.6
MIN_SIZE = 3
_DILATION_KERNEL = np.array([[1, 1], [1, 1]])
_registered_lock = threading.Lock()
_registered: set[str] = set()  # the plugin EPs whose library ONNX Runtime has loaded


class TextDetError(Exception):
    """Text detection can't run."""


class ModelError(TextDetError):
    """The model file is missing, unreadable or isn't the pinned file."""


class GpuSessionError(TextDetError):
    """ONNX Runtime didn't put the session on the GPU."""


def verify_pinned(path: str, size: int, sha256: str, label: str, hint: str = "") -> None:
    """Check a model is the pinned file (size, then sha256).

    Args:
        path: The model file.
        size: Its pinned size in bytes.
        sha256: Its pinned hex digest.
        label: What the model does, for the messages ("text detection").
        hint: Added to the message for a missing file.

    Raises:
        ModelError: Missing, unreadable, or another file.
    """
    if not os.path.isfile(path):
        raise ModelError(
            f"Needs the {label} model, which the Docker image includes; it isn't at {path}"
            + (f". {hint}" if hint else "")
        )
    try:
        if os.path.getsize(path) != size:
            raise ModelError(f"The {label} model at {path} isn't the expected file")
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            for block in iter(lambda: fh.read(1 << 20), b""):
                digest.update(block)
    except OSError as exc:
        raise ModelError(f"The {label} model at {path} can't be read: {exc}") from exc
    if digest.hexdigest() != sha256:
        raise ModelError(f"The {label} model at {path} isn't the expected file")


def verify_model(path: str) -> None:
    """Check the detection model is the pinned file.

    Raises:
        ModelError: Missing, unreadable, or another file.
    """
    verify_pinned(path, MODEL_SIZE, MODEL_SHA256, "text detection", "Set MEDIA_PREVIEW_TEXTDET_MODEL to point at it.")


def _resize_limit(max_side: int) -> int:
    # rapidocr's TextDetector.get_preprocess: under limit type "max" the configured 320 is replaced by 960, 1500 or
    # 2000, so frames under 960 px keep their own size.
    if max_side < 960:
        return 960
    return 1500 if max_side < 1500 else 2000


def preprocess(image: np.ndarray) -> np.ndarray | None:
    """rapidocr's DetPreProcess under limit type "max": resize to multiples of 32, normalise, CHW, batch of one.

    Args:
        image: (H, W, 3) uint8.

    Returns:
        (1, 3, H', W') float32, or None when a side would be 0.
    """
    h, w = image.shape[:2]
    limit = _resize_limit(max(h, w))
    ratio = (float(limit) / h if h > w else float(limit) / w) if max(h, w) > limit else 1.0
    resize_h = int(round(int(h * ratio) / 32) * 32)
    resize_w = int(round(int(w * ratio) / 32) * 32)
    if resize_w <= 0 or resize_h <= 0:
        return None
    resized = cv2.resize(image, (resize_w, resize_h))
    normalised = (resized.astype("float32") * (1 / 255.0) - np.array(MEAN)) / np.array(STD)
    return np.expand_dims(normalised.transpose((2, 0, 1)), axis=0).astype(np.float32)


def _mini_box(contour: np.ndarray) -> tuple[np.ndarray, float]:
    bounding_box = cv2.minAreaRect(contour)
    points = sorted(list(cv2.boxPoints(bounding_box)), key=lambda x: x[0])
    first, fourth = (0, 1) if points[1][1] > points[0][1] else (1, 0)
    second, third = (2, 3) if points[3][1] > points[2][1] else (3, 2)
    return np.array([points[first], points[second], points[third], points[fourth]]), min(bounding_box[1])


def _box_score_fast(bitmap: np.ndarray, points: np.ndarray) -> float:
    h, w = bitmap.shape[:2]
    box = points.copy()
    xmin = np.clip(np.floor(box[:, 0].min()).astype(np.int32), 0, w - 1)
    xmax = np.clip(np.ceil(box[:, 0].max()).astype(np.int32), 0, w - 1)
    ymin = np.clip(np.floor(box[:, 1].min()).astype(np.int32), 0, h - 1)
    ymax = np.clip(np.ceil(box[:, 1].max()).astype(np.int32), 0, h - 1)
    mask = np.zeros((ymax - ymin + 1, xmax - xmin + 1), dtype=np.uint8)
    box[:, 0] = box[:, 0] - xmin
    box[:, 1] = box[:, 1] - ymin
    cv2.fillPoly(mask, cast(Sequence[np.ndarray], box.reshape(1, -1, 2).astype(np.int32)), 1)
    return cv2.mean(bitmap[ymin : ymax + 1, xmin : xmax + 1], mask)[0]


def _area_and_length(points: np.ndarray) -> tuple[float, float]:
    """A simple polygon's area and perimeter with the same float operations as shapely 2.1 (GEOS): shoelace relative to
    the first x, and summed ``sqrt(dx² + dy²)``. Other orderings (``np.hypot``, the textbook shoelace) differ in the
    last bit on 9–347 of 20,000 boxes, which moves pyclipper's offset."""
    ring = [(float(p[0]), float(p[1])) for p in points]
    ring.append(ring[0])
    x0 = ring[0][0]
    area = 0.0
    for i in range(1, len(ring) - 1):
        area += (ring[i][0] - x0) * (ring[i - 1][1] - ring[i + 1][1])
    length = 0.0
    for i in range(1, len(ring)):
        dx, dy = ring[i][0] - ring[i - 1][0], ring[i][1] - ring[i - 1][1]
        length += math.sqrt(dx * dx + dy * dy)
    return abs(area / 2.0), length


def _unclip(box: np.ndarray) -> np.ndarray:
    area, length = _area_and_length(box)
    offset = pyclipper.PyclipperOffset()
    offset.AddPath(box, pyclipper.JT_ROUND, pyclipper.ET_CLOSEDPOLYGON)
    return np.array(offset.Execute(area * UNCLIP_RATIO / length)).reshape((-1, 1, 2))


def _boxes_from_bitmap(pred: np.ndarray, bitmap: np.ndarray, dest_width: int, dest_height: int) -> np.ndarray:
    height, width = bitmap.shape
    found = cv2.findContours((bitmap * 255).astype(np.uint8), cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    contours = found[1] if len(found) == 3 else found[0]
    boxes = []
    for contour in contours[:MAX_CANDIDATES]:
        points, short_side = _mini_box(contour)
        if short_side < MIN_SIZE:
            continue
        if BOX_THRESH > _box_score_fast(pred, points.reshape(-1, 2)):
            continue
        box, short_side = _mini_box(_unclip(points))
        if short_side < MIN_SIZE + 2:
            continue
        box[:, 0] = np.clip(np.round(box[:, 0] / width * dest_width), 0, dest_width)
        box[:, 1] = np.clip(np.round(box[:, 1] / height * dest_height), 0, dest_height)
        boxes.append(box.astype(np.int32))
    return np.array(boxes, dtype=np.int32)


def _order_points_clockwise(pts: np.ndarray) -> np.ndarray:
    x_sorted = pts[np.argsort(pts[:, 0]), :]
    left, right = x_sorted[:2, :], x_sorted[2:, :]
    top_left, bottom_left = left[np.argsort(left[:, 1]), :]
    top_right, bottom_right = right[np.argsort(right[:, 1]), :]
    return np.array([top_left, top_right, bottom_right, bottom_left], dtype="float32")


def _clip(points: np.ndarray, img_height: int, img_width: int) -> np.ndarray:
    for n in range(points.shape[0]):
        points[n, 0] = int(min(max(points[n, 0], 0), img_width - 1))
        points[n, 1] = int(min(max(points[n, 1], 0), img_height - 1))
    return points


def postprocess(pred: np.ndarray, src_hw: tuple[int, int]) -> np.ndarray:
    """rapidocr's DBPostProcess (threshold 0.3, box threshold 0.5, unclip 1.6, dilation, fast score) and its box filter.

    Args:
        pred: The model's probability map, (1, 1, H', W').
        src_hw: The original image's height and width.

    Returns:
        The kept boxes, (n, 4, 2) float32; (0, 4, 2) when none.
    """
    src_h, src_w = src_hw
    prob = pred[:, 0, :, :]
    mask = cv2.dilate(np.array(prob[0] > THRESH).astype(np.uint8), _DILATION_KERNEL)
    kept = []
    for box in _boxes_from_bitmap(prob[0], mask, src_w, src_h):
        box = _clip(_order_points_clockwise(box), src_h, src_w)
        if int(np.linalg.norm(box[0] - box[1])) <= 3 or int(np.linalg.norm(box[0] - box[3])) <= 3:
            continue
        kept.append(box)
    return np.array(kept) if kept else np.zeros((0, 4, 2), dtype=np.float32)


def session_options(intra_op_threads: int) -> ort.SessionOptions:
    # rapidocr's OrtInferSession options: graph optimisations and arena settings change the numbers at the margin.
    opts = ort.SessionOptions()
    opts.log_severity_level = 4
    opts.enable_cpu_mem_arena = False
    opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    opts.intra_op_num_threads = intra_op_threads
    opts.inter_op_num_threads = 1
    return opts


def cpu_session(
    model_path: str,
    intra_op_threads: int = INTRA_OP_THREADS,
    *,
    verify: Callable[[str], None] | None = None,
    options: Callable[[int], ort.SessionOptions] | None = None,
) -> ort.InferenceSession:
    """An ONNX Runtime CPU session of a model (verified first).

    Args:
        model_path: The model file.
        intra_op_threads: Threads for one operator.
        verify: Checks the model file; the detection model's check by default (the recognition model passes its own).
        options: Builds the session options; :func:`session_options` by default.

    Raises:
        ModelError: The model is missing or not the pinned file.
    """
    (verify or verify_model)(model_path)
    return ort.InferenceSession(
        model_path,
        sess_options=(options or session_options)(intra_op_threads),
        providers=[("CPUExecutionProvider", {"arena_extend_strategy": "kSameAsRequested"})],
    )


def webgpu_devices() -> list:
    """The WebGPU plugin EP's devices (``OrtEpDevice``), or [] when the plugin isn't installed (arm64 Linux)."""
    try:
        import onnxruntime_ep_webgpu as webgpu_ep
    except ImportError:
        return []
    return _plugin_devices("webgpu", webgpu_ep)


def openvino_devices() -> list:
    """The GPUs OpenVINO found (``OrtEpDevice``), or [] when its plugin isn't installed (anything but x86_64 Linux)."""
    try:
        import onnxruntime_ep_openvino as openvino_ep
    except ImportError:
        return []
    # It lists the CPU too.
    return [d for d in _plugin_devices("openvino", openvino_ep) if d.ep_metadata.get("ov_device", "").startswith("GPU")]


def _plugin_devices(name: str, plugin: Any) -> list:
    """A plugin EP's devices, its library registered with ONNX Runtime on the first call."""
    with _registered_lock:
        if name not in _registered:
            ort.register_execution_provider_library(name, plugin.get_library_path())
            _registered.add(name)
    return [d for d in ort.get_ep_devices() if d.ep_name == plugin.get_ep_name()]


def _provider_options(device) -> dict[str, str]:
    """What an EP device needs set to give the CPU's numbers."""
    ov_device = device.ep_metadata.get("ov_device")
    if ov_device is None:
        return {}
    # OpenVINO's GPU plugin computes in 16 bits unless told otherwise, which moves boxes by a pixel and changes words.
    # Measured with 1.9.0: it takes the setting only under the device's own name ("GPU.0"). Under "GPU", or as an option
    # of its own, it is ignored without an error; the self-test then fails.
    return {"load_config": json.dumps({ov_device: {"INFERENCE_PRECISION_HINT": "f32"}})}


def gpu_session(
    model_path: str,
    device,
    intra_op_threads: int = INTRA_OP_THREADS,
    *,
    verify: Callable[[str], None] | None = None,
    options: Callable[[int], ort.SessionOptions] | None = None,
    label: str = "text detection",
) -> ort.InferenceSession:
    """A session of a model on one GPU device of a plugin EP.

    An OpenVINO device is the GPU itself. A WebGPU one selects the execution provider only: Dawn runs on the adapter
    the process's Vulkan environment leaves it (``MESA_VK_DEVICE_SELECT`` and the ICD overrides), which the caller sets
    before this process starts. On a Mac it runs on Metal, on the one GPU there is.

    Args:
        model_path: The model file.
        device: An ``OrtEpDevice`` from :func:`webgpu_devices` or :func:`openvino_devices`.
        intra_op_threads: Threads for one operator.
        verify: As for :func:`cpu_session`.
        options: As for :func:`cpu_session`.
        label: What the model does, for the error message.

    Raises:
        ModelError: The model is missing or not the pinned file.
        GpuSessionError: The session came up without the device's provider.
    """
    (verify or verify_model)(model_path)
    opts = (options or session_options)(intra_op_threads)
    opts.add_provider_for_devices([device], _provider_options(device))
    session = ort.InferenceSession(model_path, sess_options=opts)
    # With no usable adapter (no Vulkan driver, a device id past the first) ONNX Runtime quietly builds a CPU session.
    providers = session.get_providers()
    if device.ep_name not in providers:
        raise GpuSessionError(f"ONNX Runtime didn't start {device.ep_name} for {label} (providers: {providers})")
    return session


def bounds(quads: np.ndarray) -> tuple[Box, ...]:
    """Each quadrilateral's axis-aligned bounds as whole pixels.

    Args:
        quads: Boxes as (n, 4, 2) corners, from :meth:`TextDetector.boxes`.

    Returns:
        ``(left, top, right, bottom)`` per box, in the frame's own pixels. :func:`postprocess` has already rounded and
        clipped every corner to a whole pixel inside the frame, so nothing is lost here.
    """
    return tuple(
        (int(quad[:, 0].min()), int(quad[:, 1].min()), int(quad[:, 0].max()), int(quad[:, 1].max())) for quad in quads
    )


class TextDetector:
    """Text boxes per frame from one ONNX Runtime session."""

    def __init__(self, session: ort.InferenceSession, *, backend: str) -> None:
        """Wrap a session.

        Args:
            session: From :func:`cpu_session` or :func:`gpu_session`.
            backend: ``openvino``, ``webgpu`` or ``cpu`` (for logs and the helper's ready line).
        """
        self._session = session
        self._input = session.get_inputs()[0].name
        self.backend = backend

    def boxes(self, image: np.ndarray) -> np.ndarray:
        """Text boxes on one (H, W, 3) uint8 image."""
        tensor = preprocess(image)
        if tensor is None:
            return np.zeros((0, 4, 2), dtype=np.float32)
        return postprocess(self._session.run(None, {self._input: tensor})[0], image.shape[:2])

    def detect(self, planes: np.ndarray) -> list[tuple[Box, ...]]:
        """Each frame's text boxes for (n, H, W) uint8 luma planes, fed as three equal channels (as the roll rule was
        measured)."""
        return [bounds(self.boxes(np.stack([plane] * 3, axis=-1))) for plane in planes]


def synthetic_frames(count: int = 20, scale: int = 1) -> np.ndarray:
    """Deterministic luma frames for the GPU self-test, ``scale`` times 320×180: dark cards with white names, bright
    gradients with and without a caption, the same picture drawn larger at a larger scale. No real footage."""
    width = FRAME_W * scale
    frames = np.zeros((count, FRAME_H * scale, width), dtype=np.uint8)
    for i in range(count):
        frame = frames[i]
        if i % 2 == 0:
            frame[:] = 8
            for line in range(1 + i % 4):
                cv2.putText(frame, f"NAME {i:02d} {line}", ((40 + 3 * line) * scale, (40 + 30 * line) * scale),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.6 * scale, 235, scale, cv2.LINE_AA)  # fmt: skip
        else:
            frame[:] = np.linspace(60, 200, width, dtype=np.uint8)[None, :]
            if i % 3 == 0:
                cv2.putText(frame, "CAPTION", (100 * scale, 160 * scale), cv2.FONT_HERSHEY_DUPLEX, 0.7 * scale, 20,
                            2 * scale, cv2.LINE_AA)  # fmt: skip
    return frames
