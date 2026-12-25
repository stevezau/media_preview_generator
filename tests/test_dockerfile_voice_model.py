"""The image gets the pinned voice activity model where the app looks for it, verified by sha256 at build."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("fetch_voice_model", ROOT / "scripts/fetch_voice_model.py")
fetch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fetch)

pytestmark = pytest.mark.tooling


def _stages() -> dict[str, str]:
    """Each build stage's instructions (comments left out) by stage name (``""`` for the unnamed final stage)."""
    stages = {}
    for block in re.split(r"(?m)^FROM ", (ROOT / "Dockerfile").read_text())[1:]:
        header, _, body = block.partition("\n")
        instructions = "\n".join(line for line in body.splitlines() if not line.lstrip().startswith("#"))
        stages[header.split(" AS ", 1)[1].strip() if " AS " in header else ""] = instructions
    return stages


def test_stage_fetches_pinned_model():
    stages = _stages()
    assert "COPY scripts/model_fetch.py /tmp/model_fetch.py" in stages["voice-model"]
    assert "COPY scripts/fetch_voice_model.py /tmp/fetch_voice_model.py" in stages["voice-model"]
    assert "RUN python3 /tmp/fetch_voice_model.py --out /models" in stages["voice-model"]
    # An edit to the fetch script must not invalidate the dependency wheel cache the builder's Layer A keeps.
    assert "fetch_voice_model" not in stages["toolchain"] + stages["builder"] + stages["model"]
    assert fetch.MODEL_URL.startswith("https://") and "/raw/v4.0/" in fetch.MODEL_URL


def test_runtime_copies_the_fetched_folder_to_app_models():
    runtime = _stages()[""]
    assert "COPY --from=voice-model /models/ /app/models/" in runtime


def test_pins_match_detector_constants():
    from media_preview_generator.voice import detector

    assert fetch.MODEL_SHA256 == detector.MODEL_SHA256
    assert fetch.MODEL_SIZE == detector.MODEL_SIZE
    assert re.fullmatch(r"[0-9a-f]{64}", fetch.MODEL_SHA256)
    assert detector.DEFAULT_MODEL_PATH == "/app/models/silero_vad_v4.onnx"
    # The script writes the name the app looks for, so the image copies its folder unchanged.
    assert detector.DEFAULT_MODEL_PATH == f"/app/models/{fetch.MODEL_FILE}"


def test_print_env_names_the_variable_the_detector_reads_and_downloads_nothing(tmp_path, monkeypatch, capsys):
    from media_preview_generator.voice import detector

    assert fetch.ENV_FILES == {detector.MODEL_ENV: fetch.MODEL_FILE}
    downloads: list[str] = []
    monkeypatch.setattr(fetch, "download", downloads.append)
    assert fetch.main(["--out", str(tmp_path), "--print-env"]) == 0
    assert capsys.readouterr().out.splitlines() == [f"{detector.MODEL_ENV}={tmp_path / fetch.MODEL_FILE}"]
    assert downloads == []


def test_mismatch_fails_and_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch, "download", lambda url: b"not the model")
    with pytest.raises(SystemExit, match="sha256"):
        fetch.main(["--out", str(tmp_path)])
    assert list(tmp_path.iterdir()) == []


def test_verified_model_is_written(tmp_path, monkeypatch):
    import hashlib

    data = b"model-bytes"
    monkeypatch.setattr(fetch, "MODEL_SHA256", hashlib.sha256(data).hexdigest())
    monkeypatch.setattr(fetch, "MODEL_SIZE", len(data))
    monkeypatch.setattr(fetch, "download", lambda url: data)
    assert fetch.main(["--out", str(tmp_path)]) == 0
    assert (tmp_path / "silero_vad_v4.onnx").read_bytes() == data


def test_dockerignore_keeps_every_script_the_dockerfile_copies() -> None:
    """A Dockerfile ``COPY scripts/...`` fails the build when .dockerignore excludes that script."""
    root = Path(__file__).resolve().parent.parent
    copied = set(re.findall(r"COPY\s+(scripts/\S+)", (root / "Dockerfile").read_text()))
    kept = {
        line[1:].strip() for line in (root / ".dockerignore").read_text().splitlines() if line.startswith("!scripts/")
    }
    assert copied, "expected the Dockerfile to copy at least one script"
    assert copied <= kept, f"excluded by .dockerignore: {sorted(copied - kept)}"


def test_a_model_already_in_out_is_kept_and_another_replaced(tmp_path, monkeypatch):
    import hashlib

    data = b"model-bytes"
    monkeypatch.setattr(fetch, "MODEL_SHA256", hashlib.sha256(data).hexdigest())
    monkeypatch.setattr(fetch, "MODEL_SIZE", len(data))
    downloads: list[str] = []
    monkeypatch.setattr(fetch, "download", lambda url: downloads.append(url) or data)
    (tmp_path / fetch.MODEL_FILE).write_bytes(data)
    assert fetch.main(["--out", str(tmp_path)]) == 0
    assert downloads == []
    # Other bytes under the same name: a model the release changed, downloaded again.
    (tmp_path / fetch.MODEL_FILE).write_bytes(b"older-bytes")
    assert fetch.main(["--out", str(tmp_path)]) == 0
    assert downloads == [fetch.MODEL_URL]
    assert (tmp_path / fetch.MODEL_FILE).read_bytes() == data


def test_the_model_is_written_atomically(tmp_path, monkeypatch):
    import hashlib

    data = b"model-bytes"
    monkeypatch.setattr(fetch, "MODEL_SHA256", hashlib.sha256(data).hexdigest())
    monkeypatch.setattr(fetch, "MODEL_SIZE", len(data))
    monkeypatch.setattr(fetch, "download", lambda url: data)
    written: list[tuple[Path, bytes]] = []
    monkeypatch.setattr(fetch, "write_atomic", lambda path, content: written.append((path, content)))
    assert fetch.main(["--out", str(tmp_path)]) == 0
    assert written == [(tmp_path / fetch.MODEL_FILE, data)]


def test_ci_compares_the_speech_map_with_plex_on_every_pull_request():
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    [step] = [step for step in jobs["typecheck"]["steps"] if "tests/voice" in step.get("run", "")]
    assert "-m integration" in step["run"]
    assert step["env"]["MPG_REQUIRE_VOICE_MODEL"] == "1"
    assert "typecheck" in jobs["test"]["needs"]
