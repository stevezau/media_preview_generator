"""The helper process and its supervisor, with a fake ffmpeg and a fake model session."""

from __future__ import annotations

import io
import json
import os
import stat
import sys
import time
from unittest.mock import MagicMock

import numpy as np
import pytest

from media_preview_generator.media import ffprobe as probe_module
from media_preview_generator.media.ffprobe import MediaProbe, ProbeError, ProbeStalledError, ProbeTimeoutError
from media_preview_generator.subprocesses.freeze import Freeze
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


def _audio_ffmpeg(tmp_path, *segments: tuple[float, int], before: str = "", after: bytes = b"") -> str:
    """A fake ffmpeg that writes 8 kHz s24le: each ``(seconds, level)`` segment at a constant 24-bit ``level``.

    The script generates the audio a second at a time, so it stays small however long the audio is. ``before`` is a
    statement it runs first and ``after`` is bytes it writes last.
    """
    body = (
        f"{before}\n"
        f"for seconds, level in {list(segments)!r}:\n"
        "    sample = level.to_bytes(3, 'little', signed=True)\n"
        "    left = round(seconds * 8000)\n"
        "    while left:\n"
        "        n = min(left, 8000)\n"
        "        sys.stdout.buffer.write(sample * n)\n"
        "        left -= n\n"
        f"sys.stdout.buffer.write({after!r})"
    )
    return _fake_ffmpeg(tmp_path, body)


LOUD = 1 << 20
loud_if_loud = lambda w: 0.9 if float(np.abs(w).max()) > 0.01 else 0.0  # noqa: E731


def _run(monkeypatch, capsys, ffmpeg, seconds, session):
    monkeypatch.setattr(detector, "load_session", lambda path=None: session)
    code = helper.main(["--ffmpeg", ffmpeg, "--path", "/m/x.mkv", "--index", "1", "--seconds", str(seconds)])
    return code, capsys.readouterr()


def test_streams_and_prints_bits(tmp_path, monkeypatch, capsys):
    # 2 s of silence, 2 s of loud audio, 1 s of silence: the windows either side of the loud part count too.
    ffmpeg = _audio_ffmpeg(tmp_path, (2, 0), (2, LOUD), (1, 0))
    code, out = _run(monkeypatch, capsys, ffmpeg, 5, FakeSession(loud_if_loud))
    assert code == 0
    result = json.loads(out.out)
    assert result["bits"] == "01110"
    assert result["audio_s"] == 5.0


def test_partial_window_dropped(tmp_path, monkeypatch, capsys):
    session = FakeSession(lambda w: 0.0)
    # Three windows, 100 samples of a fourth and one byte of a sample.
    ffmpeg = _audio_ffmpeg(tmp_path, ((512 * 3 + 100) / 8000, 0), after=b"\x01")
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


@pytest.mark.parametrize("code", [251, 127])
def test_an_ffmpeg_exit_that_isnt_the_files_is_told_apart(tmp_path, monkeypatch, capsys, code):
    ffmpeg = _fake_ffmpeg(tmp_path, f"sys.exit({code})")
    exit_code, _out = _run(monkeypatch, capsys, ffmpeg, 5, FakeSession(lambda w: 0.0))
    assert exit_code == helper.EXIT_FFMPEG_NOT_RUN


@pytest.mark.parametrize(
    ("code", "raised_type"),
    [
        (helper.EXIT_FFMPEG, analyze.VoiceUnanalysable),
        (helper.EXIT_MODEL, analyze.VoiceError),
        (helper.EXIT_FFMPEG_NOT_RUN, analyze.VoiceError),
        (-9, analyze.VoiceError),
    ],
)
def test_only_the_helpers_ffmpeg_exit_says_the_file_cant_be_analysed(tmp_path, monkeypatch, code, raised_type):
    body = "import os; os.kill(os.getpid(), 9)" if code < 0 else f"sys.exit({code})"
    with pytest.raises(analyze.VoiceError) as raised:
        _run_fake(monkeypatch, tmp_path, body)
    assert type(raised.value) is raised_type


@pytest.mark.parametrize(("audio_s", "expected_code"), [(10, helper.EXIT_FFMPEG), (92, helper.EXIT_FFMPEG), (93, 0)])
def test_truncated_audio_is_an_ffmpeg_failure(tmp_path, monkeypatch, capsys, audio_s, expected_code):
    # A file ffmpeg decodes to its end with exit 0 but far short of Plex's duration gets no map: 100 s is expected, so
    # the limit is 100 * 0.95 - 2 = 93 s of audio.
    ffmpeg = _audio_ffmpeg(tmp_path, (audio_s, 0))
    code, out = _run(monkeypatch, capsys, ffmpeg, 100, FakeSession(lambda w: 0.0))
    assert code == expected_code
    if expected_code:
        assert out.out == ""
        assert "only" in out.err and "100" in out.err


@pytest.fixture(autouse=True)
def _no_real_ffprobe(monkeypatch):
    """No test reaches a real ffprobe: the default probe fails, so the length Plex lists decides."""

    def fail(path, *, ffprobe, timeout_s=60.0):
        raise ProbeError("no ffprobe in tests")

    monkeypatch.setattr(probe_module, "probe_media", fail)


def _stub_probe(monkeypatch, duration_ms):
    calls = []

    def fake(path, *, ffprobe, timeout_s=60.0):
        calls.append({"path": path, "ffprobe": ffprobe, "timeout_s": timeout_s})
        return MediaProbe(duration_ms=duration_ms, chapters=())

    monkeypatch.setattr(probe_module, "probe_media", fake)
    return calls


@pytest.mark.parametrize(
    ("plex_s", "probe_s", "audio_s", "expected_code"),
    [
        (184, 143, 142.9, 0),  # a subtitle track makes the container longer than the picture and sound
        (93 * 2 + 10, 93, 92, 0),  # a stacked item lists its parts' sum
        (136, 136, 0.9, helper.EXIT_FFMPEG),  # really truncated
        (136, 136, 0, helper.EXIT_FFMPEG),
        (140, 140, 120, helper.EXIT_FFMPEG),  # no stream lengths: the probe returns the container
        (140, None, 120, helper.EXIT_FFMPEG),  # no probe duration: Plex's length decides
        (140, 0, 120, helper.EXIT_FFMPEG),
    ],
)
def test_short_audio_is_judged_against_what_the_file_runs(
    tmp_path, monkeypatch, capsys, plex_s, probe_s, audio_s, expected_code
):
    _stub_probe(monkeypatch, None if probe_s is None else int(probe_s * 1000))
    ffmpeg = _audio_ffmpeg(tmp_path, (audio_s, 0))
    code, out = _run(monkeypatch, capsys, ffmpeg, plex_s, FakeSession(lambda w: 0.0))
    assert code == expected_code
    if expected_code == 0:
        assert len(json.loads(out.out)["bits"]) == plex_s
    else:
        assert out.out == ""


def test_the_probe_gets_the_file_and_the_ffprobe_next_to_ffmpeg(tmp_path, monkeypatch, capsys):
    calls = _stub_probe(monkeypatch, 50_000)
    ffmpeg = _audio_ffmpeg(tmp_path, (10, 0))
    _run(monkeypatch, capsys, ffmpeg, 100, FakeSession(lambda w: 0.0))
    assert len(calls) == 1
    assert calls[0]["path"] == "/m/x.mkv"
    assert calls[0]["ffprobe"] == probe_module.ffprobe_path_for(ffmpeg)
    assert 0 < calls[0]["timeout_s"] <= 30


@pytest.mark.parametrize("error", [ProbeError("x"), ProbeTimeoutError("x"), ProbeStalledError("x")])
@pytest.mark.parametrize(("audio_s", "expected_code"), [(50, helper.EXIT_FFMPEG), (100, 0)])
def test_a_failed_probe_leaves_plexs_length_to_decide(tmp_path, monkeypatch, capsys, error, audio_s, expected_code):
    def fail(path, *, ffprobe, timeout_s=60.0):
        raise error

    monkeypatch.setattr(probe_module, "probe_media", fail)
    ffmpeg = _audio_ffmpeg(tmp_path, (audio_s, 0))
    code, out = _run(monkeypatch, capsys, ffmpeg, 100, FakeSession(lambda w: 0.0))
    assert code == expected_code
    if expected_code:
        assert (
            "the audio has only 50.0 s of the 100 s the file should run; "
            "the file may be truncated, so replace it if it stops early"
        ) in out.err


def test_audio_that_covers_plexs_length_never_probes(tmp_path, monkeypatch, capsys):
    calls = _stub_probe(monkeypatch, 1000)
    ffmpeg = _audio_ffmpeg(tmp_path, (100, 0))
    code, _ = _run(monkeypatch, capsys, ffmpeg, 100, FakeSession(lambda w: 0.0))
    assert code == 0
    assert calls == []


def test_a_truncated_file_says_how_long_the_file_runs(tmp_path, monkeypatch, capsys):
    _stub_probe(monkeypatch, 1363_000)
    ffmpeg = _audio_ffmpeg(tmp_path, (0.9, 0))
    code, out = _run(monkeypatch, capsys, ffmpeg, 1848, FakeSession(lambda w: 0.0))
    assert code == helper.EXIT_FFMPEG
    assert (
        "the audio has only 0.9 s of the 1363 s the file should run; the file may be truncated, so replace it if it stops early"
        in out.err
    )


def test_part_of_a_file_is_judged_against_what_is_left_after_its_start(tmp_path, monkeypatch, capsys):
    _stub_probe(monkeypatch, 1300_000)
    ffmpeg = _audio_ffmpeg(
        tmp_path,
        (38, 0),
        before="assert sys.argv[sys.argv.index('-ss') + 1] == '1262.000' and sys.argv[sys.argv.index('-t') + 1] == '60.000'",
    )
    monkeypatch.setattr(detector, "load_session", lambda: FakeSession(lambda w: 1.0))
    code = helper.main(["--ffmpeg", ffmpeg, "--path", "/m/x.mkv", "--index", "1", "--seconds", "60", "--start", "1262"])
    assert code == 0
    # The last second's trailing partial window is dropped.
    assert json.loads(capsys.readouterr().out)["bits"] == "1" * 37 + "0" * 23


def test_analyze_passes_the_start_on_only_when_there_is_one():
    whole = analyze._helper_command("ffmpeg", "/m/x.mkv", 1, 30, 0.0)
    assert "--start" not in whole
    assert analyze._helper_command("ffmpeg", "/m/x.mkv", 1, 30, 1262.0) == [*whole, "--start", "1262.000"]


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


def test_analyze_reads_the_progress_the_helper_prints(tmp_path, monkeypatch, capsys):
    ffmpeg = _audio_ffmpeg(tmp_path, (40, 0))
    code, out = _run(monkeypatch, capsys, ffmpeg, 40, FakeSession(lambda w: 0.0))
    assert code == 0
    seen: list[float] = []
    tail: list[str] = []
    analyze._read_progress(io.BytesIO(out.err.encode()), seen.append, tail)
    # One line per two 8.2 s reads, the first point past each 10 s; none is left over as an error line.
    assert seen == [16.4, 32.8]
    assert tail == []


def test_analyze_failure_carries_message(tmp_path, monkeypatch):
    body = "print('ffmpeg exited 1: no such stream', file=sys.stderr); sys.exit(2)"
    with pytest.raises(analyze.VoiceError, match="no such stream"):
        _run_fake(monkeypatch, tmp_path, body)


def test_cancel_kills_helper(tmp_path, monkeypatch):
    pidfile = tmp_path / "pid"
    # Written aside and renamed, so the pid file never exists half written.
    body = (
        f"import os; open({str(pidfile)!r} + '.tmp', 'w').write(str(os.getpid()))\n"
        f"os.replace({str(pidfile)!r} + '.tmp', {str(pidfile)!r})\ntime.sleep(60)"
    )

    def cancel():
        return pidfile.exists()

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


def _ticking_body(marker, ticks, n_ticks):
    """A helper that says it started, then appends a tick every 20 ms, then prints its bits."""
    return (
        f"open({str(marker)!r}, 'w').close()\n"
        f"for _ in range({n_ticks}):\n"
        f"    open({str(ticks)!r}, 'a').write('.')\n"
        "    time.sleep(0.02)\n"
        "print(json.dumps({'bits': '101', 'audio_s': 3}))"
    )


def _pause_once_started(marker, ticks, pause_s):
    """A freeze that pauses for ``pause_s`` once the helper has started, noting the ticks seen while paused."""
    state = {"from": None, "seen": []}

    def paused():
        if not marker.exists():
            return False
        if state["from"] is None:
            state["from"] = time.monotonic()
        if time.monotonic() - state["from"] < pause_s:
            state["seen"].append(len(ticks.read_text()) if ticks.exists() else 0)
            return True
        return False

    return Freeze(paused, poll_s=0.02), state["seen"]


def test_a_pause_stops_the_running_helper_then_the_bits_return(tmp_path, monkeypatch):
    monkeypatch.setattr(analyze, "_POLL_S", 0.02)
    marker, ticks = tmp_path / "started", tmp_path / "ticks"
    freeze, seen = _pause_once_started(marker, ticks, pause_s=0.4)
    bits = _run_fake(monkeypatch, tmp_path, _ticking_body(marker, ticks, 30), pause_check=freeze)
    assert bits == [True, False, True]
    # The first answer comes just before the stop; every later one sees the helper where it stopped.
    assert len(seen) >= 5
    assert len(set(seen[1:])) == 1
    assert len(ticks.read_text()) == 30


def test_paused_time_does_not_count_toward_the_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr(analyze, "_POLL_S", 0.02)
    marker, ticks = tmp_path / "started", tmp_path / "ticks"
    # 0.3 s of work inside a 2 s limit, with a 3 s pause after the helper starts: wall time alone would time out.
    freeze, seen = _pause_once_started(marker, ticks, pause_s=3.0)
    body = _ticking_body(marker, ticks, 15)
    assert _run_fake(monkeypatch, tmp_path, body, pause_check=freeze, timeout_s=2) == [True, False, True]
    assert seen


@pytest.mark.parametrize("setpriv", ["/usr/bin/setpriv", None])
def test_the_helpers_ffmpeg_dies_with_the_helper(tmp_path, monkeypatch, capsys, setpriv):
    """A helper killed while a pause holds its ffmpeg would otherwise leave that ffmpeg stopped for good."""
    started: list[list[str]] = []
    real_popen = helper.subprocess.Popen

    def popen(args, **kwargs):
        started.append(list(args))
        return real_popen(args[4:] if args[0] == "/usr/bin/setpriv" else args, **kwargs)

    monkeypatch.setattr(helper.subprocess, "Popen", popen)
    monkeypatch.setattr(helper.utils, "_setpriv", lambda: setpriv)
    monkeypatch.setattr(helper.utils.sys, "platform", "linux")
    ffmpeg = _audio_ffmpeg(tmp_path, (1, 0))
    code, _ = _run(monkeypatch, capsys, ffmpeg, 1, FakeSession(lambda w: 0.0))
    assert code == 0
    if setpriv:
        assert started[0][:4] == ["/usr/bin/setpriv", "--pdeathsig", "KILL", "--"]
        assert started[0][4] == ffmpeg
    else:
        assert started[0][0] == ffmpeg


def test_a_helper_that_dies_takes_its_ffmpeg_with_it(tmp_path, monkeypatch):
    pidfile = tmp_path / "child"
    body = (
        "import os, signal, subprocess\n"
        # Like the real ffmpeg: its output is a pipe to the helper and its errors go to a file, never the helper's
        # stderr.
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], stdout=subprocess.PIPE,"
        " stderr=subprocess.DEVNULL)\n"
        f"open({str(pidfile)!r}, 'w').write(str(child.pid))\n"
        "os.kill(os.getpid(), signal.SIGKILL)"
    )
    monkeypatch.setattr(analyze, "_POLL_S", 0.05)
    with pytest.raises(analyze.VoiceError):
        _run_fake(monkeypatch, tmp_path, body)
    pid = int(pidfile.read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            with open(f"/proc/{pid}/stat", encoding="ascii") as handle:
                if handle.read().rsplit(")", 1)[1].split()[0] == "Z":  # dead, waiting for its new parent to reap it
                    break
        except OSError:
            break
        time.sleep(0.05)
    else:
        os.kill(pid, 9)
        pytest.fail("the helper's child outlived it")
