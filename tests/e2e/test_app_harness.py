"""The helpers that run the app for the browser tests and the screenshot scripts. No browser needed."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from . import app_harness

pytestmark = pytest.mark.tooling

TOKEN = "harness-test-token"


def _boot_prefix() -> str:
    """Everything the app's process does before it imports the app."""
    return app_harness.app_boot_payload(1234).split("from media_preview_generator")[0]


def _run_python(source: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-c", source], capture_output=True, text=True, timeout=30, check=False)


def test_the_boot_prefix_runs_on_a_mac() -> None:
    mac = (
        "import ctypes, sys\n"
        "def no_such_library(name): raise OSError(name)\n"
        "ctypes.CDLL = no_such_library\n"
        "sys.platform = 'darwin'\n"
    )

    result = _run_python(mac + _boot_prefix())

    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(sys.platform != "linux", reason="parent-death signals are Linux only")
def test_on_linux_the_app_is_killed_with_its_parent() -> None:
    read_back = "sig = ctypes.c_int(); ctypes.CDLL('libc.so.6').prctl(2, ctypes.byref(sig)); print(sig.value)"

    result = _run_python(_boot_prefix() + read_back)

    assert result.stdout.strip() == "9", result.stderr


def test_an_app_that_never_listens_is_stopped_and_its_output_shown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    stuck = "import os, time; print('stuck pid', os.getpid(), flush=True); time.sleep(60)"
    monkeypatch.setattr(app_harness, "app_boot_payload", lambda _port: stuck)
    monkeypatch.setattr(app_harness, "BOOT_TIMEOUT_S", 3)

    with pytest.raises(RuntimeError, match=r"stuck pid \d+") as failure:
        app_harness.start_app(config_dir, app_harness.get_free_port(), TOKEN)

    pid = int(re.search(r"stuck pid (\d+)", str(failure.value)).group(1))
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_the_real_app_boots_finishes_setup_signs_in_resets_and_stops(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()

    with app_harness.running_app(config_dir, TOKEN, allow_reset=True) as url:
        cookie = app_harness.login_cookie(url, TOKEN)

        def setup_is_complete() -> bool:
            request = urllib.request.Request(
                f"{url}/api/setup/status", headers={"Cookie": f"{cookie['name']}={cookie['value']}"}
            )
            with urllib.request.urlopen(request, timeout=10) as resp:
                return json.load(resp)["setup_complete"]

        assert setup_is_complete() is False
        app_harness.complete_setup(url, TOKEN)
        assert setup_is_complete() is True
        app_harness.reset_app(url, TOKEN)
        assert setup_is_complete() is False
        app_harness.reset_app(url, TOKEN, {"setup_complete": True})
        assert setup_is_complete() is True

    with pytest.raises(urllib.error.URLError):
        urllib.request.urlopen(f"{url}/login", timeout=2)


def test_a_reset_that_leaves_state_behind_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    answer = {"ok": True, "cleared": ["SettingsManager"], "errors": ["JobManager: OSError: jobs.db is locked"]}
    monkeypatch.setattr(app_harness, "_post_json", lambda *_args, **_kwargs: answer)

    with pytest.raises(RuntimeError, match=r"jobs\.db is locked"):
        app_harness.reset_app("http://localhost:1", TOKEN)
