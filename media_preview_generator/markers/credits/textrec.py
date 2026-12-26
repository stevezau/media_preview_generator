# The crop, pre- and post-processing below are adapted from rapidocr_onnxruntime 1.4.4 (ch_ppocr_rec/text_recognize.py,
# ch_ppocr_rec/utils.py and utils.py's get_rotate_crop_image): Copyright (c) 2020 PaddlePaddle Authors, Licensed under
# the Apache License, Version 2.0 (http://www.apache.org/licenses/LICENSE-2.0). See PP-OCRv5-rec-NOTICE.txt.
"""Reading a credits card's words with PP-OCRv5's recognition models (Latin, Chinese/Japanese, Korean) on ONNX Runtime.

Each line the detection model boxes on a full-size frame is cropped, scaled to 48 px tall and read by greedy CTC over
the model's own character list (stored in the model file). A line the Latin model is unsure of is read again by the
Chinese and Japanese model and the Korean one, when the helper has them (``SCRIPT_MODELS``). Only the credits detector's
card reading uses it, on the few frames at a credits start, in the same helper process and on the same device as the
detection model.

Imported only by the text detection helper process and tests: never by the web app.
"""

from __future__ import annotations

import math
import os
from collections.abc import Sequence

import cv2
import numpy as np
import onnxruntime as ort

from . import credit_words, textdet
from .textdet import TextDetector, session_options, verify_pinned

MODEL_FILE = "latin_PP-OCRv5_rec_mobile.onnx"
MODEL_SHA256 = "b20bd37c168a570f583afbc8cd7925603890efbcdc000a59e22c269d160b5f5a"
MODEL_SIZE = 7_904_513
LINE_HEIGHT = 48
MIN_LINE_WIDTH = 320
# A line read with a lower mean confidence than this is left out: text in a script the Latin model can't read comes out
# as words at 0.5-0.8 (a Kannada crawl read as lower-case "prose"), while Latin lines, even cut short by
# their boxes, read at 0.95 or more.
MIN_CONFIDENCE = 0.9
# Credits in Chinese, Japanese or Korean: PP-OCRv5's own models for those scripts, from the same repository and tag as
# the Latin one, read a line only when the Latin model reads it below ``MIN_CONFIDENCE``. A line they read is kept when
# it holds a character of their scripts at this confidence or more (Japanese staff cards read at 0.8-1.0).
SCRIPT_MODELS: dict[str, tuple[int, str]] = {
    "ch_PP-OCRv5_rec_mobile.onnx": (16_631_306, "5825fc7ebf84ae7a412be049820b4d86d77620f204a041697b0494669b1742c5"),
    "korean_PP-OCRv5_rec_mobile.onnx": (13_488_748, "cd6e2ea50f6943ca7271eb8c56a877a5a90720b7047fe9c41a2e541a25773c9b"),
}
SCRIPT_MIN_CONFIDENCE = 0.8
# A frame's first lines in reading order are all a card read keeps. A wall of backer names holds 550 lines, and reading
# each one (twice more when the script models are asked) takes the CPU helper its whole request timeout; the card rules
# judge a frame by the share of its lines that are names or prose, which 60 lines decide as well as 550.
MAX_LINES = 60


def _options(intra_op_threads: int) -> ort.SessionOptions:
    # Basic graph optimisations on every device, so both run the same graph: the extended level fuses each Conv with
    # its activation, a fused kernel ONNX Runtime's WebGPU provider can't build (EP_FAIL in conv.h).
    opts = session_options(intra_op_threads)
    opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_BASIC
    return opts


def verify_model(path: str) -> None:
    """Check the recognition model is the pinned file (size, then sha256).

    Raises:
        ModelError: Missing, unreadable, or another file.
    """
    verify_pinned(path, MODEL_SIZE, MODEL_SHA256, "text recognition")


def verify_script_model(path: str) -> None:
    """Check a script model (``SCRIPT_MODELS``) is its pinned file (size, then sha256).

    Raises:
        ModelError: Missing, unreadable, another file, or not one of ``SCRIPT_MODELS``.
    """
    name = os.path.basename(path)
    size, sha256 = SCRIPT_MODELS.get(name, (-1, ""))
    verify_pinned(path, size, sha256, f"text recognition ({name})")


def script_cpu_session(model_path: str, intra_op_threads: int) -> ort.InferenceSession:
    """As :func:`cpu_session`, for a script model (:func:`verify_script_model`)."""
    return textdet.cpu_session(model_path, intra_op_threads, verify=verify_script_model, options=_options)


def script_webgpu_session(model_path: str, device, intra_op_threads: int) -> ort.InferenceSession:
    """As :func:`webgpu_session`, for a script model (:func:`verify_script_model`)."""
    return textdet.webgpu_session(
        model_path,
        device,
        intra_op_threads,
        verify=verify_script_model,
        options=_options,
        label=f"text recognition ({os.path.basename(model_path)})",
    )


def cpu_session(model_path: str, intra_op_threads: int) -> ort.InferenceSession:
    """An ONNX Runtime CPU session of the recognition model (verified first).

    Raises:
        ModelError: The model is missing or not the pinned file.
    """
    return textdet.cpu_session(model_path, intra_op_threads, verify=verify_model, options=_options)


def webgpu_session(model_path: str, device, intra_op_threads: int) -> ort.InferenceSession:
    """A session of the recognition model on the WebGPU EP device the detection model runs on.

    Raises:
        ModelError: The model is missing or not the pinned file.
        WebGpuSessionError: The session came up without the WebGPU provider.
    """
    return textdet.webgpu_session(
        model_path, device, intra_op_threads, verify=verify_model, options=_options, label="text recognition"
    )


def characters(session: ort.InferenceSession) -> list[str]:
    """The model's CTC classes: blank, its stored character list, then a space (rapidocr's ``use_space_char``)."""
    return ["blank", *session.get_modelmeta().custom_metadata_map["character"].splitlines(), " "]


def crop(image: np.ndarray, quad: np.ndarray) -> np.ndarray:
    """rapidocr's ``get_rotate_crop_image``: the quadrilateral straightened, turned upright when it is tall."""
    points = quad.astype(np.float32)
    width = int(max(np.linalg.norm(points[0] - points[1]), np.linalg.norm(points[2] - points[3])))
    height = int(max(np.linalg.norm(points[0] - points[3]), np.linalg.norm(points[1] - points[2])))
    target = np.array([[0, 0], [width, 0], [width, height], [0, height]], dtype=np.float32)
    out = cv2.warpPerspective(
        image,
        cv2.getPerspectiveTransform(points, target),
        (width, height),
        borderMode=cv2.BORDER_REPLICATE,
        flags=cv2.INTER_CUBIC,
    )
    if out.shape[0] * 1.0 / max(out.shape[1], 1) >= 1.5:
        out = np.rot90(out)
    return out


def preprocess(line: np.ndarray) -> np.ndarray | None:
    """rapidocr's ``resize_norm_img`` for one line: 48 px tall, at least 320 px wide, normalised, padded.

    Returns:
        (1, 3, 48, W) float32, or None for a crop with no area.
    """
    h, w = line.shape[:2]
    if h < 2 or w < 2:
        return None
    ratio = w / float(h)
    width = max(MIN_LINE_WIDTH, int(LINE_HEIGHT * ratio))
    resized_w = min(width, int(math.ceil(LINE_HEIGHT * ratio)))
    resized = cv2.resize(line, (resized_w, LINE_HEIGHT)).astype("float32").transpose((2, 0, 1)) / 255
    padded = np.zeros((3, LINE_HEIGHT, width), dtype=np.float32)
    padded[:, :, :resized_w] = (resized - 0.5) / 0.5
    return padded[np.newaxis]


def ctc_decode(pred: np.ndarray, chars: list[str]) -> tuple[str, float]:
    """rapidocr's ``CTCLabelDecode``: the best class per step, repeats and blanks dropped, and the mean confidence."""
    index, prob = pred.argmax(axis=1), pred.max(axis=1)
    keep = np.ones(len(index), dtype=bool)
    keep[1:] = index[1:] != index[:-1]
    keep &= index != 0
    text = "".join(chars[i] for i in index[keep] if i < len(chars))
    return text, float(prob[keep].mean()) if keep.any() else 0.0


def _over_each_other(a: np.ndarray, b: np.ndarray) -> bool:
    """Whether two boxes cover each other sideways by more than half the narrower one's width: they are on two lines."""
    shared = min(a[:, 0].max(), b[:, 0].max()) - max(a[:, 0].min(), b[:, 0].min())
    return bool(shared > min(np.ptp(a[:, 0]), np.ptp(b[:, 0])) / 2)


def reading_order(quads: np.ndarray) -> list[int]:
    """The boxes top to bottom, then left to right (indices).

    A box joins the line above while its centre is within half a box height (the smaller of the two) of the line's
    first box and it lies beside the line's boxes, not under one.
    """
    lines: list[list[int]] = []
    for i in sorted(range(len(quads)), key=lambda i: float(quads[i][:, 1].mean())):
        if lines:
            first = quads[lines[-1][0]]
            reach = min(np.ptp(first[:, 1]), np.ptp(quads[i][:, 1])) / 2
            below = float(quads[i][:, 1].mean() - first[:, 1].mean())
            if below <= reach and not any(_over_each_other(quads[i], quads[j]) for j in lines[-1]):
                lines[-1].append(i)
                continue
        lines.append([i])
    return [i for line in lines for i in sorted(line, key=lambda i: float(quads[i][:, 0].min()))]


class TextReader:
    """A card's lines of text from one detection session and one recognition session on the same device."""

    def __init__(
        self, detector: TextDetector, session: ort.InferenceSession, scripts: Sequence[ort.InferenceSession] = ()
    ) -> None:
        """Wrap the sessions.

        Args:
            detector: The text detector (boxes at the frame's own size).
            session: From :func:`cpu_session` or :func:`webgpu_session`.
            scripts: Script models' sessions (``SCRIPT_MODELS``), read where the Latin one is unsure.
        """
        self._detector = detector
        self._session = session
        self._input = session.get_inputs()[0].name
        self._chars = characters(session)
        self._scripts = [(script, script.get_inputs()[0].name, characters(script)) for script in scripts]

    def _read(self, image: np.ndarray) -> str | None:
        """One cropped line's text: the Latin model's when it is sure, else the surest script model's reading at
        ``SCRIPT_MIN_CONFIDENCE`` or more that holds a Han, kana or Hangul character, else None."""
        tensor = preprocess(image)
        if tensor is None:
            return None
        text, confidence = ctc_decode(self._session.run(None, {self._input: tensor})[0][0], self._chars)
        if confidence >= MIN_CONFIDENCE or not self._scripts:
            return text if confidence >= MIN_CONFIDENCE and text.strip() else None
        best: tuple[float, str] | None = None
        for script in self._scripts:
            text, confidence = self._script_line(script, tensor)
            if (
                confidence >= SCRIPT_MIN_CONFIDENCE
                and credit_words.is_cjk(text)
                and (best is None or confidence > best[0])
            ):
                best = (confidence, text.strip())
        return best[1] if best else None

    @staticmethod
    def _script_line(script: tuple[ort.InferenceSession, str, list[str]], tensor: np.ndarray) -> tuple[str, float]:
        session, name, chars = script
        return ctc_decode(session.run(None, {name: tensor})[0][0], chars)

    def _lines(self, plane: np.ndarray) -> list[np.ndarray]:
        """A (H, W) uint8 luma plane's first ``MAX_LINES`` boxed lines, cropped from it fed as three equal channels, top
        to bottom."""
        image = np.stack([plane] * 3, axis=-1)
        quads = self._detector.boxes(image)
        return [crop(image, quads[i]) for i in reading_order(quads)[:MAX_LINES]]

    def read(self, planes: np.ndarray) -> list[list[str]]:
        """Each plane's text, one entry per box the detection model finds, top to bottom, for (n, H, W) uint8 luma
        planes. A box the Latin model reads below ``MIN_CONFIDENCE`` and no script model reads (:meth:`_read`), or read
        as nothing, is left out."""
        return [[text for line in self._lines(plane) if (text := self._read(line))] for plane in planes]

    def read_scripts(self, planes: np.ndarray) -> list[list[str]]:
        """Each plane's lines as every script model reads them, whatever the Latin model reads: what the self-test
        compares between the GPU and the CPU, since its cards are Latin text that :meth:`read` never passes to them.
        A reading below ``SCRIPT_MIN_CONFIDENCE``, which :meth:`_read` would never keep, is an empty string."""
        cards = []
        for plane in planes:
            card = []
            for line in self._lines(plane):
                tensor = preprocess(line)
                for script in self._scripts:
                    text, confidence = ("", 0.0) if tensor is None else self._script_line(script, tensor)
                    card.append(text.strip() if confidence >= SCRIPT_MIN_CONFIDENCE else "")
            cards.append(card)
        return cards
