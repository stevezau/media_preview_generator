"""scripts/model_fetch.py: the download, atomic write and keep-if-pinned test behind both model fetch scripts."""

from __future__ import annotations

import hashlib
import http.client
import importlib.util
import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.tooling

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("model_fetch_under_test", ROOT / "scripts/model_fetch.py")
model_fetch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(model_fetch)

URL = "https://example.test/model.onnx"
CUT_SHORT = [
    pytest.param(http.client.RemoteDisconnected("closed before the answer"), id="closed before the answer"),
    pytest.param(TimeoutError("read timed out"), id="read timeout"),
    pytest.param(http.client.IncompleteRead(b"half"), id="body cut short"),
]


class _Response:
    def __init__(self, outcome: bytes | Exception) -> None:
        self.outcome = outcome

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def read(self) -> bytes:
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def _network(monkeypatch, outcomes: list[bytes | Exception]) -> list[float]:
    """Play back one outcome of ``read()`` per request; returns the sleeps between them."""
    sleeps: list[float] = []
    monkeypatch.setattr(model_fetch.urllib.request, "urlopen", lambda url, timeout: _Response(outcomes.pop(0)))
    monkeypatch.setattr(model_fetch.time, "sleep", sleeps.append)
    return sleeps


@pytest.mark.parametrize("error", CUT_SHORT)
def test_a_download_that_breaks_is_tried_again(monkeypatch, error):
    sleeps = _network(monkeypatch, [error, b"model"])
    assert model_fetch.download(URL) == b"model"
    assert sleeps == [3]


@pytest.mark.parametrize("error", CUT_SHORT)
def test_the_fifth_broken_download_is_raised(monkeypatch, error):
    sleeps = _network(monkeypatch, [error] * 5)
    with pytest.raises(type(error)):
        model_fetch.download(URL)
    assert sleeps == [3, 6, 9, 12]


def test_a_file_is_kept_only_with_the_pinned_size_and_hash(tmp_path):
    path = tmp_path / "model.onnx"
    sha256 = hashlib.sha256(b"model").hexdigest()
    assert not model_fetch.kept(path, 5, sha256)
    path.write_bytes(b"model")
    assert model_fetch.kept(path, 5, sha256)
    assert not model_fetch.kept(path, 4, sha256)
    path.write_bytes(b"other")
    assert not model_fetch.kept(path, 5, sha256)


def test_a_write_goes_through_a_temp_file_and_leaves_none(tmp_path, monkeypatch):
    replaced = []
    real_replace = os.replace
    monkeypatch.setattr(
        model_fetch.os, "replace", lambda src, dst: (replaced.append((str(src), str(dst))), real_replace(src, dst))
    )
    target = tmp_path / "model.onnx"
    model_fetch.write_atomic(target, b"data")
    assert replaced == [(f"{target}.tmp", str(target))]
    assert [p.name for p in tmp_path.iterdir()] == ["model.onnx"]
    assert target.read_bytes() == b"data"


def test_a_failed_write_keeps_the_old_file_and_leaves_no_tmp_file(tmp_path, monkeypatch):
    def fail(*_args, **_kwargs):
        raise OSError("disk full")

    target = tmp_path / "model.onnx"
    target.write_bytes(b"older")
    monkeypatch.setattr(model_fetch.os, "replace", fail)
    with pytest.raises(OSError, match="disk full"):
        model_fetch.write_atomic(target, b"data")
    assert [p.name for p in tmp_path.iterdir()] == ["model.onnx"]
    assert target.read_bytes() == b"older"
