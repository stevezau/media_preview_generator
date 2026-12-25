"""The two model fetch scripts carry the same write and download code; each copy is held to the same behaviour.

The code is repeated because each script is run on its own (``python -I`` by the macOS worker installer,
``runpy.run_path`` in CI), so neither can import a shared module from its folder.
"""

from __future__ import annotations

import importlib.util
import io
import urllib.error
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, ROOT / f"scripts/{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(params=["fetch_textdet_model", "fetch_voice_model"])
def fetch(request) -> ModuleType:
    return _load(request.param)


def test_a_good_write_replaces_the_file_and_leaves_no_tmp_file(fetch, tmp_path):
    target = tmp_path / "model.onnx"
    target.write_bytes(b"older")
    fetch._write_atomic(target, b"data")
    assert [p.name for p in tmp_path.iterdir()] == ["model.onnx"]
    assert target.read_bytes() == b"data"


def test_a_failed_write_keeps_the_old_file_and_leaves_no_tmp_file(fetch, tmp_path, monkeypatch):
    def fail(*_args, **_kwargs):
        raise OSError("disk full")

    target = tmp_path / "model.onnx"
    target.write_bytes(b"older")
    monkeypatch.setattr(fetch.os, "replace", fail)
    with pytest.raises(OSError, match="disk full"):
        fetch._write_atomic(target, b"data")
    assert [p.name for p in tmp_path.iterdir()] == ["model.onnx"]
    assert target.read_bytes() == b"older"


def _serve(fetch: ModuleType, monkeypatch, *, failures: int) -> list[int]:
    """Make the first ``failures`` requests fail; returns the waits the script asked for."""
    waits: list[int] = []
    left = [failures]

    def urlopen(url, timeout):
        if left[0]:
            left[0] -= 1
            raise urllib.error.URLError("connection reset")
        return io.BytesIO(b"body")

    monkeypatch.setattr(fetch.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(fetch.time, "sleep", waits.append)
    return waits


def test_a_download_that_fails_is_tried_again(fetch, monkeypatch):
    waits = _serve(fetch, monkeypatch, failures=1)
    assert fetch._download("https://example.invalid/model") == b"body"
    assert waits == [3]


def test_a_download_that_fails_five_times_gives_up(fetch, monkeypatch):
    waits = _serve(fetch, monkeypatch, failures=5)
    with pytest.raises(urllib.error.URLError, match="connection reset"):
        fetch._download("https://example.invalid/model")
    assert waits == [3, 6, 9, 12]
