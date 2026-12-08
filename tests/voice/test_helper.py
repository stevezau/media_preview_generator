"""The helper process and its supervisor, with a fake ffmpeg and a fake model session."""

from __future__ import annotations

import json
import os
import stat
import sys
import time
from unittest.mock import MagicMock

import numpy as np
import pytest

from media_preview_generator.voice import analyze, detector, helper


class FakeSession:
    """Calls ``prob(window samples)`` for each window and returns it as the output."""

    def __init__(self, prob):
        self.prob = prob
        self.windows = 0

    def run(self, _outputs, feeds):
        self.windows += 1
        p = self.prob(feeds["input"][0])
        return [np.array([[p]], dtype=np.float32), feeds["h"], feeds["c"]]


def _fake_ffmpeg(tmp_path, body: str) -> str:
    path = tmp_path / "ffmpeg"
    path.write_text(f"#!{sys.executable}\nimport sys\n{body}\n")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


def _pcm(seconds: float, level: int) -> bytes:
    """``seconds`` of 8 kHz s24le at a constant ``level`` (24-bit)."""
    return level.to_bytes(3, "little", signed=True) * int(seconds * 8000)


LOUD = 1 << 20
loud_if_loud = lambda w: 0.9 if float(np.abs(w).max()) > 0.01 else 0.0  # noqa: E731


def _run(monkeypatch, capsys, ffmpeg, seconds, session):
    monkeypatch.setattr(detector, "load_session", lambda path=None: session)
    code = helper.main(["--ffmpeg", ffmpeg, "--path", "/m/x.mkv", "--index", "1", "--seconds", str(seconds)])
    return code, capsys.readouterr()


def test_streams_and_prints_bits(tmp_path, monkeypatch, capsys):
    # 2 s of silence, 2 s of loud audio, 1 s of silence: the windows either side of the loud part count too.
    data = _pcm(2, 0) + _pcm(2, LOUD) + _pcm(1, 0)
    ffmpeg = _fake_ffmpeg(tmp_path, f"sys.stdout.buffer.write({data!r})")
    code, out = _run(monkeypatch, capsys, ffmpeg, 5, FakeSession(loud_if_loud))
    assert code == 0
    result = json.loads(out.out)
    assert result["bits"] == "01110"
    assert result["audio_s"] == 5.0


def test_partial_window_dropped(tmp_path, monkeypatch, capsys):
    session = FakeSession(lambda w: 0.0)
    data = _pcm(0, 0) + b"\x00\x00\x00" * (512 * 3 + 100) + b"\x01"
    ffmpeg = _fake_ffmpeg(tmp_path, f"sys.stdout.buffer.write({data!r})")
    code, out = _run(monkeypatch, capsys, ffmpeg, 1, session)
    assert code == 0
    assert session.windows == 3
    assert json.loads(out.out)["bits"] == "0"


def test_ffmpeg_failure_is_voice_error(tmp_path, monkeypatch, capsys):
    ffmpeg = _fake_ffmpeg(tmp_path, "sys.stderr.write('Stream map 0:9 matches no streams\\n'); sys.exit(1)")
    code, out = _run(monkeypatch, capsys, ffmpeg, 5, FakeSession(lambda w: 0.0))
    assert code == helper.EXIT_FFMPEG
    assert "matches no streams" in out.err
    assert out.out == ""


@pytest.mark.parametrize(("audio_s", "expected_code"), [(10, helper.EXIT_FFMPEG), (92, helper.EXIT_FFMPEG), (93, 0)])
def test_truncated_audio_is_an_ffmpeg_failure(tmp_path, monkeypatch, capsys, audio_s, expected_code):
    # A file ffmpeg decodes to its end with exit 0 but far short of Plex's duration gets no map: 100 s is expected, so
    # the limit is 100 * 0.95 - 2 = 93 s of audio.
    data = _pcm(audio_s, 0)
    ffmpeg = _fake_ffmpeg(tmp_path, f"sys.stdout.buffer.write({data!r})")
    code, out = _run(monkeypatch, capsys, ffmpeg, 100, FakeSession(lambda w: 0.0))
    assert code == expected_code
    if expected_code:
        assert out.out == ""
        assert "only" in out.err and "100" in out.err


def test_truncated_audio_fails_analyze_with_the_message(tmp_path, monkeypatch):
    body = "print('the audio has only 10.0 s of 100 s', file=sys.stderr); sys.exit(2)"
    with pytest.raises(analyze.VoiceError, match="only 10.0 s of 100 s"):
        _run_fake(monkeypatch, tmp_path, body)


def test_missing_model_message_names_env(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(detector.MODEL_ENV, str(tmp_path / "nope.onnx"))
    monkeypatch.setattr(detector, "_sessions", {})
    code = helper.main(["--ffmpeg", "x", "--path", "/m/x.mkv", "--index", "1", "--seconds", "5"])
    err = capsys.readouterr().err
    assert code == helper.EXIT_MODEL
    assert detector.MODEL_ENV in err and "nope.onnx" in err


def _helper_script(tmp_path, body: str) -> list[str]:
    path = tmp_path / "fake_helper.py"
    path.write_text("import sys, time, json\n" + body)
    return [sys.executable, str(path)]


def _run_fake(monkeypatch, tmp_path, body, **kwargs):
    monkeypatch.setattr(analyze, "_helper_command", lambda *a: _helper_script(tmp_path, body))
    return analyze.run("ffmpeg", "/m/x.mkv", 1, 3, nice_level=0, **kwargs)


def test_analyze_returns_bits_and_progress(tmp_path, monkeypatch):
    seen: list[float] = []
    body = "print('progress 12.5', file=sys.stderr, flush=True)\nprint(json.dumps({'bits': '101', 'audio_s': 3}))"
    assert _run_fake(monkeypatch, tmp_path, body, on_progress=seen.append) == [True, False, True]
    assert seen == [12.5]


def test_analyze_failure_carries_message(tmp_path, monkeypatch):
    body = "print('ffmpeg exited 1: no such stream', file=sys.stderr); sys.exit(2)"
    with pytest.raises(analyze.VoiceError, match="no such stream"):
        _run_fake(monkeypatch, tmp_path, body)


def test_cancel_kills_helper(tmp_path, monkeypatch):
    pidfile = tmp_path / "pid"
    body = f"import os; open({str(pidfile)!r}, 'w').write(str(os.getpid()))\ntime.sleep(60)"
    calls = {"n": 0}

    def cancel():
        calls["n"] += 1
        return calls["n"] > 2

    monkeypatch.setattr(analyze, "_POLL_S", 0.05)
    start = time.monotonic()
    with pytest.raises(analyze.VoiceCancelled):
        _run_fake(monkeypatch, tmp_path, body, cancel_check=cancel)
    assert time.monotonic() - start < 10
    pid = int(pidfile.read_text())
    time.sleep(0.2)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr(analyze, "_POLL_S", 0.05)
    with pytest.raises(analyze.VoiceTimeout):
        _run_fake(monkeypatch, tmp_path, "time.sleep(60)", timeout_s=0.3)


def test_timeout_for_bounds():
    assert analyze.timeout_for(None) == analyze.MIN_TIMEOUT_S
    assert analyze.timeout_for(3600 * 1000) == 3 * 3600
    assert analyze.timeout_for(10**9) == analyze.MAX_TIMEOUT_S


def test_a_job_cancelled_while_paused_never_starts_the_helper(monkeypatch):
    launch = MagicMock()
    monkeypatch.setattr(analyze.subprocess, "Popen", launch)
    monkeypatch.setattr(analyze, "_helper_command", lambda *a: ["helper"])
    asked = []

    def pause():
        asked.append(1)
        return True

    # The cancel arrives while the job is held: it is False until the pause has been asked about.
    with pytest.raises(analyze.VoiceCancelled):
        analyze.run("ffmpeg", "/m/x.mkv", 1, 3, cancel_check=lambda: bool(asked), pause_check=pause)
    launch.assert_not_called()


def test_already_cancelled_unpaused_job_never_launches_the_helper(monkeypatch):
    launch = MagicMock()
    monkeypatch.setattr(analyze.subprocess, "Popen", launch)
    with pytest.raises(analyze.VoiceCancelled):
        analyze.run("ffmpeg", "/m/x.mkv", 1, 3, cancel_check=lambda: True)
    launch.assert_not_called()


def test_a_pause_window_holds_the_helper_then_the_bits_return(tmp_path, monkeypatch):
    monkeypatch.setattr(analyze, "_POLL_S", 0.05)
    resume_at = time.monotonic() + 0.3
    body = "time.sleep(0.1)\nprint(json.dumps({'bits': '101', 'audio_s': 3}))"
    started = time.monotonic()
    bits = _run_fake(monkeypatch, tmp_path, body, pause_check=lambda: time.monotonic() < resume_at)
    assert bits == [True, False, True]
    assert time.monotonic() - started >= 0.25


def test_paused_time_does_not_count_toward_the_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr(analyze, "_POLL_S", 0.05)
    start = time.monotonic()
    # Paused 0.4 s of a 0.3 s limit, after the helper has started; the helper itself needs 0.2 s.
    body = "time.sleep(0.2)\nprint(json.dumps({'bits': '1', 'audio_s': 1}))"
    paused = lambda: start + 0.1 < time.monotonic() < start + 0.5  # noqa: E731
    assert _run_fake(monkeypatch, tmp_path, body, pause_check=paused, timeout_s=0.3) == [True]
