"""Start the app in a subprocess, finish its setup, sign in to it and stop it.

Used by the browser-test fixtures (``conftest.py``) and the screenshot scripts (``snapshots/``), so it depends on
neither the test runner nor Playwright.
"""

from __future__ import annotations

import http.cookiejar
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
# A boot takes 2-3 s on an idle host. Up to 8 test workers boot at once and share its cores, so leave plenty of room.
BOOT_TIMEOUT_S = 60


def wait_for_port(port: int, timeout: float = 10.0, proc: subprocess.Popen | None = None) -> bool:
    """Wait for a TCP port to become connectable; give up early if ``proc`` has exited."""
    start = time.time()
    while time.time() - start < timeout:
        if proc is not None and proc.poll() is not None:
            return False
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("localhost", port)) == 0:
                return True
        time.sleep(0.1)
    return False


def get_free_port() -> int:
    """Return a localhost port nothing listens on."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def app_boot_payload(port: int, host: str = "127.0.0.1") -> str:
    """``python -c`` source that boots the app with dotenv disabled.

    ``tests/conftest.py::_isolate_dotenv_from_tests`` neuters ``load_dotenv``
    inside the pytest process, but the e2e app runs in a *subprocess* and so
    escapes it. A developer's untracked repo-root ``.env`` then reaches
    ``upgrade.load_dotenv()`` and injects real PLEX_URL/PLEX_TOKEN: config
    validation starts passing instead of failing, and jobs these tests expect
    to fail fast become 60s retry chains. CI never saw it — runners have no
    ``.env`` — so it presented as "passes in CI, fails locally".

    Patching ``dotenv.load_dotenv`` here rather than relying on cwd is
    deliberate: ``find_dotenv()`` only consults ``os.getcwd()`` because
    ``python -c`` leaves ``__main__`` without a ``__file__``. Under any other
    launcher it walks up from ``upgrade.py`` instead, which under the
    editable install lives *inside* the repo — so a cwd-only fix would go
    silently decorative the moment this becomes ``python -m``. The patch runs
    before ``upgrade`` is imported, so its ``from dotenv import load_dotenv``
    binds the no-op.
    """
    # PR_SET_PDEATHSIG=SIGKILL (Linux only): a parent that is killed (timeout, OOM, Ctrl-C twice) never stops the app,
    # which left hundreds of orphaned servers holding gigabytes of RAM.
    return (
        "import dotenv; dotenv.load_dotenv = lambda *a, **k: None; "
        "import ctypes, signal, sys; "
        # An expression, not an ``if``: a statement like that can't follow a semicolon.
        "sys.platform == 'linux' and ctypes.CDLL('libc.so.6').prctl(1, signal.SIGKILL); "
        "from media_preview_generator.web.app import run_server; "
        f"run_server(host='{host}', port={port})"
    )


def start_app(
    config_dir: str | Path, port: int, token: str, *, allow_reset: bool = False, extra_env: dict[str, str] | None = None
) -> subprocess.Popen:
    """Boot the app on ``port`` and return once it accepts connections.

    Args:
        config_dir: The app's config folder. The app's output goes to ``app-<port>.log`` beside it.
        port: Where it listens, on localhost.
        token: Its access token.
        allow_reset: Turn on ``/api/__test/reset``, which ``reset_app`` needs. Never set outside tests.
        extra_env: Environment variables on top of this process's own.

    Raises:
        RuntimeError: The app exited or never listened; its output is in the message.
    """
    env = {
        **os.environ,
        "WEB_PORT": str(port),
        "CONFIG_DIR": str(config_dir),
        "WEB_AUTH_TOKEN": token,
        **({"MPG_TEST_RESET": "1"} if allow_reset else {}),
        **(extra_env or {}),
        # This checkout first, then what the test run itself was given, such as a newer library to try.
        "PYTHONPATH": os.pathsep.join(filter(None, [_REPO_ROOT, os.environ.get("PYTHONPATH")])),
    }
    # Output goes to a file: an undrained PIPE fills up and blocks the server mid-run.
    log_path = Path(config_dir).parent / f"app-{port}.log"
    with open(log_path, "wb") as log_file:
        proc = subprocess.Popen(
            [sys.executable, "-c", app_boot_payload(port)],
            env=env,
            # Defence in depth behind ``app_boot_payload``'s dotenv patch: a cwd with no ``.env`` in it.
            cwd=config_dir,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
    if not wait_for_port(port, timeout=BOOT_TIMEOUT_S, proc=proc):
        proc.kill()
        proc.wait(timeout=5)
        raise RuntimeError(f"App failed to start on port {port}.\n{log_path.read_text(errors='replace')}")
    return proc


def stop_app(proc: subprocess.Popen) -> None:
    """Ask the app to stop, and kill it when it hasn't within 5 seconds."""
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


@contextmanager
def running_app(
    config_dir: str | Path, token: str, *, allow_reset: bool = False, extra_env: dict[str, str] | None = None
) -> Iterator[str]:
    """Run the app on a free port for the length of a ``with`` block and give its URL. See ``start_app``."""
    port = get_free_port()
    proc = start_app(config_dir, port, token, allow_reset=allow_reset, extra_env=extra_env)
    try:
        yield f"http://localhost:{port}"
    finally:
        stop_app(proc)


def _post_json(url: str, token: str, body: dict, timeout: float) -> dict:
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        method="POST",
        headers={"X-Auth-Token": token, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as resp:
        return json.load(resp)


def complete_setup(app_url: str, token: str) -> None:
    """Finish first-run setup, so every page loads instead of sending the browser to the wizard."""
    _post_json(f"{app_url}/api/setup/complete", token, {}, timeout=10)


def reset_app(app_url: str, token: str, settings: dict | None = None) -> None:
    """Put a running app back to a clean state, holding ``settings`` when given and at first run otherwise.

    The app must have been started with ``allow_reset``. The endpoint restarts the scheduler and the job manager (wired
    to SocketIO), drops the webhook debounce state and the on-disk state, and writes the settings, in one call.

    Raises:
        RuntimeError: Part of the state couldn't be reset. The endpoint answers 200 either way and lists what failed.
    """
    body = {} if settings is None else {"settings": settings}
    errors = _post_json(f"{app_url}/api/__test/reset", token, body, timeout=30).get("errors")
    if errors:
        raise RuntimeError(f"The app at {app_url} couldn't be reset: {errors}")


def login_form_csrf_token(opener: urllib.request.OpenerDirector, app_url: str) -> str:
    """GET /login through ``opener`` (which keeps the session cookie) and return the form's CSRF token."""
    with opener.open(f"{app_url}/login", timeout=10) as resp:
        html = resp.read().decode()
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    if not match:
        raise RuntimeError("The login page has no csrf_token field")
    return match.group(1)


def login_cookie(app_url: str, token: str) -> dict:
    """Sign in through the real login form and return the session cookie in the form Playwright's contexts take."""
    cookie_jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookie_jar))
    form = {"token": token, "csrf_token": login_form_csrf_token(opener, app_url)}
    opener.open(f"{app_url}/login", data=urllib.parse.urlencode(form).encode(), timeout=10).close()
    for cookie in cookie_jar:
        if cookie.name == "session":
            return {
                "name": "session",
                "value": cookie.value,
                "domain": urllib.parse.urlparse(app_url).hostname or "localhost",
                "path": "/",
                "httpOnly": True,
                "secure": False,
                "sameSite": "Lax",
            }
    raise RuntimeError("Login form returned no session cookie. Did POST /login fail?")
