"""The image gets the pinned text detection and recognition models where the app looks for them, verified by sha256
at build."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import re
import zipfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.tooling

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("fetch_textdet_model", ROOT / "scripts/fetch_textdet_model.py")
fetch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fetch)


def test_pins_match_the_detector_and_the_helper():
    from media_preview_generator.markers.credits import textdet, textdet_helper

    assert fetch.MODEL_SHA256 == textdet.MODEL_SHA256
    assert fetch.MODEL_SIZE == textdet.MODEL_SIZE
    assert fetch.MODEL_MEMBER.endswith("/" + textdet.MODEL_FILE)
    assert fetch.MODEL_FILE == textdet.MODEL_FILE
    assert textdet_helper.DEFAULT_MODEL_PATH == f"/app/models/{textdet.MODEL_FILE}"
    assert re.fullmatch(r"[0-9a-f]{64}", fetch.WHEEL_SHA256)


def test_recognition_pins_match_the_reader_and_the_helper():
    from media_preview_generator.markers.credits import textdet_helper, textrec

    assert (fetch.REC_FILE, fetch.REC_SHA256, fetch.REC_SIZE) == (
        textrec.MODEL_FILE,
        textrec.MODEL_SHA256,
        textrec.MODEL_SIZE,
    )
    assert textdet_helper.DEFAULT_REC_MODEL_PATH == f"/app/models/{textrec.MODEL_FILE}"
    # A tag, not a branch: the file behind the URL can't change under the pin.
    assert fetch.REC_URL.startswith("https://") and "/resolve/v3.9.2/" in fetch.REC_URL
    assert fetch.REC_URL.endswith("/" + fetch.REC_FILE)


def test_script_model_pins_match_the_reader():
    from media_preview_generator.markers.credits import textdet_helper, textrec

    assert {name: (size, sha256) for name, sha256, size in fetch.SCRIPT_MODELS} == textrec.SCRIPT_MODELS
    assert textdet_helper.DEFAULT_SCRIPT_DIR == "/app/models"


def _stages() -> dict[str, str]:
    """Each build stage's instructions (comments left out) by stage name (``""`` for the unnamed final stage)."""
    stages = {}
    for block in re.split(r"(?m)^FROM ", (ROOT / "Dockerfile").read_text())[1:]:
        header, _, body = block.partition("\n")
        instructions = "\n".join(line for line in body.splitlines() if not line.lstrip().startswith("#"))
        stages[header.split(" AS ", 1)[1].strip() if " AS " in header else ""] = instructions
    return stages


def test_the_model_is_fetched_in_its_own_stage_and_copied_to_app_models():
    stages = _stages()
    assert "COPY scripts/fetch_textdet_model.py /tmp/fetch_textdet_model.py" in stages["model"]
    assert "RUN python3 /tmp/fetch_textdet_model.py --out /models" in stages["model"]
    # An edit to the fetch script must not invalidate the dependency wheel cache the builder's Layer A keeps.
    assert "fetch_textdet_model" not in stages["toolchain"] + stages["builder"]
    # The script writes the names the app looks for, so the image copies its folder unchanged.
    assert "COPY --from=model /models/ /app/models/" in stages[""]


def test_both_models_licences_ship_with_the_code():
    folder = ROOT / "media_preview_generator/markers/credits"
    licence = "PP-OCR-LICENSE-Apache-2.0.txt"
    assert "Apache License" in (folder / licence).read_text()
    pinned = {
        "PP-OCRv4-det-NOTICE.txt": {fetch.MODEL_FILE: fetch.MODEL_SHA256},
        "PP-OCRv5-rec-NOTICE.txt": {
            fetch.REC_FILE: fetch.REC_SHA256,
            **{name: sha256 for name, sha256, _ in fetch.SCRIPT_MODELS},
        },
    }
    for notice, models in pinned.items():
        text = (folder / notice).read_text()
        assert f"The full licence text is in {licence} next to this file." in text, notice
        for name, sha256 in models.items():
            assert name in text and sha256 in text, (notice, name)


def test_the_version_arg_comes_after_the_dependency_wheels():
    # Every RUN after an ARG sees it as an environment variable, and CI passes a new version on every build, so
    # declared any earlier it would miss the dependency wheel cache (Layer A) every time.
    stages = _stages()
    builder = stages["builder"]
    assert builder.index("pip3 wheel --wheel-dir=/wheels --no-cache-dir . &&") < builder.index(
        "ARG SETUPTOOLS_SCM_PRETEND_VERSION"
    )
    assert "SETUPTOOLS_SCM_PRETEND_VERSION" not in stages["toolchain"] + stages["model"]


def _wheel(model: bytes) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        z.writestr(fetch.MODEL_MEMBER, model)
    return buffer.getvalue()


def _script_url(name: str) -> str:
    return fetch.REC_URL.rsplit("/", 1)[0] + "/" + name


def _serve(monkeypatch, *, broken: str | None = None) -> tuple[bytes, bytes, list[str]]:
    """Pin a fake wheel and recognition models (one hash wrong when ``broken`` names it: wheel, model, rec or script)
    and serve them by URL; returns the two main models and the URLs asked for."""
    model, rec, script = b"model-bytes", b"rec-model-bytes", b"script-model-bytes"
    wheel = _wheel(model)
    asked: list[str] = []

    def pin(name: str, data: bytes) -> str:
        return "0" * 64 if broken == name else hashlib.sha256(data).hexdigest()

    monkeypatch.setattr(fetch, "WHEEL_SHA256", pin("wheel", wheel))
    monkeypatch.setattr(fetch, "MODEL_SHA256", pin("model", model))
    monkeypatch.setattr(fetch, "MODEL_SIZE", len(model))
    monkeypatch.setattr(fetch, "REC_SHA256", pin("rec", rec))
    monkeypatch.setattr(fetch, "REC_SIZE", len(rec))
    names = ("ch_PP-OCRv5_rec_mobile.onnx", "korean_PP-OCRv5_rec_mobile.onnx")
    monkeypatch.setattr(fetch, "SCRIPT_MODELS", tuple((name, pin("script", script), len(script)) for name in names))
    served = {fetch.WHEEL_URL: wheel, fetch.REC_URL: rec} | {_script_url(name): script for name in names}
    monkeypatch.setattr(fetch, "_download", lambda url: asked.append(url) or served[url])
    return model, rec, asked


def test_verified_wheel_and_models_are_written(tmp_path, monkeypatch):
    model, rec, asked = _serve(monkeypatch)
    assert fetch.main(["--out", str(tmp_path)]) == 0
    assert asked == [fetch.WHEEL_URL, fetch.REC_URL] + [_script_url(name) for name, _, _ in fetch.SCRIPT_MODELS]
    assert (tmp_path / "ch_PP-OCRv4_det_infer.onnx").read_bytes() == model
    assert (tmp_path / "latin_PP-OCRv5_rec_mobile.onnx").read_bytes() == rec
    assert (tmp_path / "ch_PP-OCRv5_rec_mobile.onnx").read_bytes() == b"script-model-bytes"
    assert (tmp_path / "korean_PP-OCRv5_rec_mobile.onnx").read_bytes() == b"script-model-bytes"


@pytest.mark.parametrize("broken", ["wheel", "model", "rec", "script"])
def test_a_hash_mismatch_fails_the_build_and_writes_neither_model(tmp_path, monkeypatch, broken):
    _serve(monkeypatch, broken=broken)
    with pytest.raises(SystemExit, match="sha256"):
        fetch.main(["--out", str(tmp_path)])
    assert not (tmp_path / "ch_PP-OCRv4_det_infer.onnx").exists()
    assert not (tmp_path / "latin_PP-OCRv5_rec_mobile.onnx").exists()
    assert not (tmp_path / "ch_PP-OCRv5_rec_mobile.onnx").exists()


def test_print_env_names_the_variables_the_helper_reads_and_downloads_nothing(tmp_path, monkeypatch, capsys):
    from media_preview_generator.markers.credits import textdet_helper

    downloads: list[str] = []
    monkeypatch.setattr(fetch, "_download", downloads.append)
    assert fetch.main(["--out", str(tmp_path), "--print-env"]) == 0
    printed = dict(line.split("=", 1) for line in capsys.readouterr().out.splitlines())
    # Each variable points where the image's default does, with --out in place of /app/models.
    assert printed == {
        textdet_helper.MODEL_ENV: str(tmp_path / Path(textdet_helper.DEFAULT_MODEL_PATH).name),
        textdet_helper.REC_MODEL_ENV: str(tmp_path / Path(textdet_helper.DEFAULT_REC_MODEL_PATH).name),
        textdet_helper.SCRIPT_DIR_ENV: str(tmp_path),
    }
    assert downloads == []


def test_models_already_in_out_are_kept_and_only_the_rest_downloaded(tmp_path, monkeypatch):
    model, rec, asked = _serve(monkeypatch)
    (tmp_path / "ch_PP-OCRv4_det_infer.onnx").write_bytes(model)
    (tmp_path / "ch_PP-OCRv5_rec_mobile.onnx").write_bytes(b"script-model-bytes")
    # A file with the right name but other bytes is a model the release changed: it is downloaded again.
    (tmp_path / "latin_PP-OCRv5_rec_mobile.onnx").write_bytes(b"an older model")
    assert fetch.main(["--out", str(tmp_path)]) == 0
    assert asked == [fetch.REC_URL, _script_url("korean_PP-OCRv5_rec_mobile.onnx")]
    assert (tmp_path / "latin_PP-OCRv5_rec_mobile.onnx").read_bytes() == rec
    assert (tmp_path / "korean_PP-OCRv5_rec_mobile.onnx").read_bytes() == b"script-model-bytes"


def test_models_are_written_through_a_temp_file(tmp_path, monkeypatch):
    import os

    _serve(monkeypatch)
    replaced = []
    real_replace = os.replace
    monkeypatch.setattr(
        fetch.os, "replace", lambda src, dst: (replaced.append((str(src), str(dst))), real_replace(src, dst))
    )
    assert fetch.main(["--out", str(tmp_path)]) == 0
    assert len(replaced) == 4
    assert all(src == dst + ".tmp" for src, dst in replaced)
    assert {Path(dst).name for _, dst in replaced} == {
        "ch_PP-OCRv4_det_infer.onnx",
        "latin_PP-OCRv5_rec_mobile.onnx",
        "ch_PP-OCRv5_rec_mobile.onnx",
        "korean_PP-OCRv5_rec_mobile.onnx",
    }
    assert list(tmp_path.glob("*.tmp")) == []


def test_a_failed_write_leaves_no_tmp_file(tmp_path, monkeypatch):
    def fail(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(fetch.os, "replace", fail)
    target = tmp_path / "model.onnx"
    with pytest.raises(OSError, match="disk full"):
        fetch._write_atomic(target, b"data")
    assert list(tmp_path.iterdir()) == []


def test_a_good_write_replaces_the_file_and_leaves_no_tmp_file(tmp_path):
    target = tmp_path / "model.onnx"
    fetch._write_atomic(target, b"data")
    assert [p.name for p in tmp_path.iterdir()] == ["model.onnx"]
    assert target.read_bytes() == b"data"
