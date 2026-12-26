"""Reading a card's words (``textrec``): the pinned model, rapidocr's line pre- and post-processing, the reading order,
and the reader over a detector's boxes."""

from __future__ import annotations

import hashlib

import numpy as np
import pytest

from media_preview_generator.markers.credits import textdet, textdet_helper, textrec
from tests.markers.credits.helpers import FakeOptions, ep_device

REC_BYTES = b"rec-model"


class TestModel:
    @pytest.mark.parametrize(
        ("exists", "pin_size", "pin_hash", "error"),
        [
            (False, True, True, "isn't at"),
            (True, False, True, "isn't the expected file"),
            (True, True, False, "isn't the expected file"),
            (True, True, True, None),
        ],
        ids=["missing", "wrong-size", "right-size-wrong-hash", "match"],
    )
    def test_only_the_pinned_file_passes(self, tmp_path, monkeypatch, exists, pin_size, pin_hash, error):
        model = tmp_path / "rec.onnx"
        if exists:
            model.write_bytes(REC_BYTES)
        if pin_size:
            monkeypatch.setattr(textrec, "MODEL_SIZE", len(REC_BYTES))
        if pin_hash:
            monkeypatch.setattr(textrec, "MODEL_SHA256", hashlib.sha256(REC_BYTES).hexdigest())
        if error is None:
            textrec.verify_model(str(model))
        else:
            with pytest.raises(textdet.ModelError, match=error):
                textrec.verify_model(str(model))

    def test_the_helper_looks_for_the_pinned_file_where_the_image_puts_it(self):
        assert textdet_helper.DEFAULT_REC_MODEL_PATH == f"/app/models/{textrec.MODEL_FILE}"

    @pytest.mark.parametrize(
        ("builder", "check", "webgpu"),
        [
            ("cpu_session", "verify_model", False),
            ("webgpu_session", "verify_model", True),
            ("script_cpu_session", "verify_script_model", False),
            ("script_webgpu_session", "verify_script_model", True),
        ],
    )
    def test_every_session_checks_its_own_model_and_runs_the_same_basic_graph(
        self, fake_ort, monkeypatch, builder, check, webgpu
    ):
        # The extended level fuses each Conv with its activation, which ONNX Runtime's WebGPU provider can't build:
        # the GPU and the CPU must run the same graph for the self-test to compare like with like.
        checked: dict[str, list[str]] = {"verify_model": [], "verify_script_model": []}
        for name, paths in checked.items():
            monkeypatch.setattr(textrec, name, paths.append)
        gpu = ep_device("WebGpuExecutionProvider")
        if webgpu:
            monkeypatch.setattr(textdet.ort, "SessionOptions", FakeOptions)
            fake_ort.providers = ["WebGpuExecutionProvider", "CPUExecutionProvider"]

        getattr(textrec, builder)("/models/rec.onnx", *([gpu] if webgpu else []), 3)

        assert checked == {"verify_model": [], "verify_script_model": [], check: ["/models/rec.onnx"]}
        assert fake_ort.verified == []  # never the detection model's size and hash
        [session] = fake_ort.sessions
        assert session.options.graph_optimization_level == textrec.ort.GraphOptimizationLevel.ORT_ENABLE_BASIC
        assert session.options.intra_op_num_threads == 3
        if webgpu:
            assert session.options.devices == [([gpu], {})]


class TestPreprocess:
    def test_a_line_is_48_px_tall_at_least_320_wide_normalised_and_padded(self):
        line = np.full((24, 60, 3), 255, np.uint8)  # ratio 2.5: 120 px wide at 48 tall, padded to 320
        tensor = textrec.preprocess(line)
        assert tensor.shape == (1, 3, 48, 320)
        assert np.allclose(tensor[0, :, :, :120], 1.0) and np.allclose(tensor[0, :, :, 120:], 0.0)

    def test_a_long_line_keeps_its_ratio(self):
        tensor = textrec.preprocess(np.zeros((20, 400, 3), np.uint8))
        assert tensor.shape == (1, 3, 48, 960)
        assert np.allclose(tensor, -1.0)  # black is -1 once normalised

    def test_a_crop_with_no_area_is_not_read(self):
        assert textrec.preprocess(np.zeros((1, 50, 3), np.uint8)) is None


class TestReadingOrderLines:
    @staticmethod
    def _quad(left: float, centre: float, height: float = 16.0) -> np.ndarray:
        top, bottom = centre - height / 2, centre + height / 2
        return np.array([[left, top], [left + 80, top], [left + 80, bottom], [left, bottom]], np.float32)

    def test_boxes_of_one_line_either_side_of_a_band_edge_read_left_to_right(self):
        quads = np.stack([self._quad(10, 124.4), self._quad(200, 123.6)])
        assert textrec.reading_order(quads) == [0, 1]

    def test_a_role_and_a_larger_name_on_one_line_read_left_to_right(self):
        quads = np.stack([self._quad(10, 100, 12), self._quad(200, 104, 30)])
        assert textrec.reading_order(quads) == [0, 1]

    def test_two_close_lines_stay_apart(self):
        quads = np.stack([self._quad(200, 100), self._quad(10, 117)])
        assert textrec.reading_order(quads) == [0, 1]

    def test_a_line_right_under_another_is_read_after_it_however_close(self):
        quads = np.stack([self._quad(14, 100), self._quad(10, 107)])
        assert textrec.reading_order(quads) == [0, 1]

    def test_a_small_line_under_a_tall_title_is_read_after_it(self):
        quads = np.stack([self._quad(60, 100, 60), self._quad(40, 120, 16)])
        assert textrec.reading_order(quads) == [0, 1]


class TestCtcDecode:
    def test_repeats_and_blanks_are_dropped_and_the_confidence_is_the_kept_steps_mean(self):
        chars = ["blank", "A", "B", " "]
        steps = [(1, 0.9), (1, 0.8), (0, 0.99), (1, 0.7), (2, 0.6), (3, 0.5), (0, 0.9)]
        pred = np.zeros((len(steps), 4), np.float32)
        for i, (index, prob) in enumerate(steps):
            pred[i, index] = prob
        text, confidence = textrec.ctc_decode(pred, chars)
        assert text == "AAB "
        assert confidence == pytest.approx(np.mean([0.9, 0.7, 0.6, 0.5]))

    def test_all_blank_is_nothing(self):
        pred = np.zeros((5, 3), np.float32)
        pred[:, 0] = 1.0
        assert textrec.ctc_decode(pred, ["blank", "A", " "]) == ("", 0.0)

    def test_the_classes_are_blank_the_models_characters_and_a_space(self):
        class Meta:
            custom_metadata_map = {"character": "a\nb\nc"}

        class Session:
            def get_modelmeta(self):
                return Meta()

        assert textrec.characters(Session()) == ["blank", "a", "b", "c", " "]


def quad(left, top, right, bottom):
    return np.array([[left, top], [right, top], [right, bottom], [left, bottom]], np.float32)


def test_boxes_are_read_top_to_bottom_then_left_to_right():
    quads = np.array([quad(200, 100, 300, 120), quad(10, 10, 100, 30), quad(10, 102, 150, 121)])
    assert textrec.reading_order(quads) == [1, 2, 0]


@pytest.mark.parametrize(
    ("box", "expected"),
    [
        # A wide line is cut out as it is.
        ((2, 1, 8, 3), lambda image: image[1:3, 2:8]),
        # A box 1.5 times as tall as wide or more is turned on its side, counter-clockwise: its right column becomes the
        # top row, so its top edge ends up on the left.
        ((2, 1, 4, 7), lambda image: np.rot90(image[1:7, 2:4])),
    ],
    ids=["wide", "tall"],
)
def test_a_box_is_cut_out_and_a_tall_one_turned_on_its_side(box, expected):
    image = np.random.default_rng(7).integers(0, 256, (10, 10, 3), dtype=np.uint8)
    out = textrec.crop(image, quad(*box))
    assert out.shape == expected(image).shape
    assert np.abs(out.astype(int) - expected(image).astype(int)).max() <= 1


class FakeDetector:
    def __init__(self, quads):
        self.quads, self.images = quads, []

    def boxes(self, image):
        self.images.append(image)
        return self.quads


class FakeRecSession:
    """One line's classes: the crop's width decides the text, so each box reads apart."""

    class _Input:
        name = "x"

    class _Meta:
        custom_metadata_map = {"character": "\n".join("ABCDEFGHIJKLMNOPQRSTUVWXYZ.")}

    def get_inputs(self):
        return [self._Input()]

    def get_modelmeta(self):
        return self._Meta()

    def run(self, _outputs, feed):
        width = feed["x"].shape[3]
        steps = np.zeros((1, 3, 29), np.float32)
        letter = 1 + (width // 16) % 26
        sure = 0.95 if width != 336 else 0.85  # the crop 336 px wide reads as another script's text does
        steps[0, 0, letter] = sure
        steps[0, 1, 0] = 0.95
        steps[0, 2, 27] = sure
        return [steps]


def test_the_reader_reads_each_box_of_each_plane_and_leaves_out_unsure_ones():
    quads = np.array([quad(10, 10, 200, 30), quad(10, 50, 110, 70), quad(10, 90, 150, 110)])
    detector = FakeDetector(quads)
    reader = textrec.TextReader(detector, FakeRecSession())
    planes = np.zeros((2, 180, 320), np.uint8)
    read = reader.read(planes)
    assert len(read) == 2 and read[0] == read[1]
    assert len(read[0]) == 2  # the box read with low confidence is left out
    assert all(line.endswith(".") for line in read[0])
    # Luma fed as three equal channels, as detection is.
    assert detector.images[0].shape == (180, 320, 3)


def test_a_frame_full_of_lines_reads_only_its_first_lines(monkeypatch):
    # A wall of 550 names took the CPU helper past its request timeout; the first lines judge the card as well.
    monkeypatch.setattr(textrec, "MAX_LINES", 3)
    # A width per row, so each line reads apart, listed bottom up: the first lines are the top ones.
    quads = np.array([quad(10, 10 + 20 * row, 120 + 20 * row, 25 + 20 * row) for row in reversed(range(8))])
    reader = textrec.TextReader(FakeDetector(quads), FakeRecSession())

    assert reader.read(np.zeros((1, 180, 320), np.uint8)) == [["W.", "A.", "E."]]


class FakeScriptSession(FakeRecSession):
    """A script model: every line reads as ``text`` at ``confidence``; counts the lines it is asked."""

    def __init__(self, text, confidence):
        self.chars = sorted(set(text))
        self.text, self.confidence, self.asked = text, confidence, 0

    def get_modelmeta(self):
        meta = self._Meta()
        meta.custom_metadata_map = {"character": "\n".join(self.chars)}
        return meta

    def run(self, _outputs, feed):
        self.asked += 1
        steps = np.zeros((1, 2 * len(self.text), len(self.chars) + 2), np.float32)
        for i, ch in enumerate(self.text):
            steps[0, 2 * i, 1 + self.chars.index(ch)] = self.confidence
            steps[0, 2 * i + 1, 0] = self.confidence
        return [steps]


class TestScripts:
    QUADS = np.array([quad(10, 10, 200, 30), quad(10, 50, 110, 70), quad(10, 90, 150, 110)])  # the last one unsure

    def read(self, *scripts):
        return textrec.TextReader(FakeDetector(self.QUADS), FakeRecSession(), scripts).read(
            np.zeros((1, 180, 320), np.uint8)
        )[0]

    def test_a_line_the_latin_model_is_unsure_of_is_read_by_the_script_models(self):
        japanese = FakeScriptSession("脚本", 0.99)
        lines = self.read(japanese)
        assert lines[-1] == "脚本" and len(lines) == 3
        assert japanese.asked == 1  # only the unsure line

    def test_the_surest_script_reading_wins(self):
        assert self.read(FakeScriptSession("脚本", 0.85), FakeScriptSession("감독", 0.97))[-1] == "감독"

    @pytest.mark.parametrize(
        ("text", "confidence"),
        [("脚本", 0.7), ("AB", 0.99)],
        ids=["below-script-confidence", "no-script-character"],
    )
    def test_a_script_reading_unsure_or_holding_none_of_its_script_is_left_out(self, text, confidence):
        assert len(self.read(FakeScriptSession(text, confidence))) == 2

    def test_without_script_models_an_unsure_line_is_left_out(self):
        assert len(self.read()) == 2

    def test_a_box_with_no_area_is_left_out_without_asking_the_script_models(self):
        japanese = FakeScriptSession("脚本", 0.99)
        reader = textrec.TextReader(FakeDetector(self.QUADS), FakeRecSession(), [japanese])
        assert reader._read(np.zeros((1, 40, 3), np.uint8)) is None
        assert japanese.asked == 0

    def test_read_scripts_gives_every_script_models_reading_of_every_line(self):
        # What the self-test compares between the GPU and the CPU: sure lines too, an unsure reading as "".
        reader = textrec.TextReader(
            FakeDetector(self.QUADS),
            FakeRecSession(),
            [FakeScriptSession("脚本", 0.99), FakeScriptSession("감독", 0.5)],
        )
        assert reader.read_scripts(np.zeros((1, 180, 320), np.uint8)) == [["脚本", "", "脚本", "", "脚本", ""]]

    @pytest.mark.parametrize(
        ("contents", "name", "error"),
        [(None, "ch_PP-OCRv5_rec_mobile.onnx", "isn't at"), (b"x", "other.onnx", "isn't the expected file")],
        ids=["missing", "not-a-script-model"],
    )
    def test_only_a_pinned_script_model_passes(self, tmp_path, contents, name, error):
        model = tmp_path / name
        if contents is not None:
            model.write_bytes(contents)
        with pytest.raises(textdet.ModelError, match=error):
            textrec.verify_script_model(str(model))

    def test_a_pinned_script_model_passes(self, tmp_path, monkeypatch):
        model = tmp_path / "korean_PP-OCRv5_rec_mobile.onnx"
        model.write_bytes(REC_BYTES)
        monkeypatch.setitem(textrec.SCRIPT_MODELS, model.name, (len(REC_BYTES), hashlib.sha256(REC_BYTES).hexdigest()))
        textrec.verify_script_model(str(model))

    def test_the_helper_loads_only_the_script_models_present(self, tmp_path):
        (tmp_path / "korean_PP-OCRv5_rec_mobile.onnx").write_bytes(b"x")
        (tmp_path / "other.onnx").write_bytes(b"x")
        assert textdet_helper.script_model_paths(str(tmp_path)) == [str(tmp_path / "korean_PP-OCRv5_rec_mobile.onnx")]
        assert textdet_helper.script_model_paths(str(tmp_path / "none")) == []

    def test_the_helper_command_passes_the_script_folder(self, monkeypatch):
        monkeypatch.setenv(textdet_helper.SCRIPT_DIR_ENV, "/models/scripts")
        spec = textdet_helper.HelperSpec(key="cpu", backend="cpu", pci_bus_id=None, selftest=False, env=None)
        command = textdet_helper.helper_command(spec)
        assert command[command.index("--script-dir") + 1] == "/models/scripts"
