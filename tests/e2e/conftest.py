"""Playwright E2E test configuration and fixtures.

Two app subprocesses are exposed:

* ``app_url`` — session-scoped, used by every test that needs the app
  in its "setup complete" state (dashboard, settings, servers, etc.).
  The fixture finishes setup itself, so a test only has to ask for it.
  Wizard tests do NOT use this fixture.
* ``app_url_wizard`` — session-scoped, separate CONFIG_DIR, never
  marked complete. Used exclusively by ``tests/e2e/test_wizard_*``.
  Stays at first-run state because every writeable endpoint the
  wizard hits is mocked client-side via ``page.route()`` — the
  Python-side ``setup_complete`` flag never flips.

Auth bypass: both subprocesses run with ``WEB_AUTH_TOKEN`` set to ``TOKEN``;
each session captures the Flask session cookie via a real form POST and
replays it into Playwright contexts via the ``session_cookie`` /
``session_cookie_wizard`` fixtures.
"""

from __future__ import annotations

import json
import os
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from playwright.sync_api import BrowserContext, Page, expect

# app_boot_payload: tests/test_e2e_dotenv_isolation.py takes it from here.
from .app_harness import app_boot_payload as app_boot_payload
from .app_harness import complete_setup, login_cookie, reset_app, running_app

TOKEN = "e2e-test-token"


# ---------------------------------------------------------------------------
# App subprocesses
# ---------------------------------------------------------------------------


@contextmanager
def e2e_app(config_dir: str | Path, extra_env: dict[str, str] | None = None) -> Iterator[str]:
    """Run the app on a free port for the length of a ``with`` block, signed in to with ``TOKEN`` and resettable."""
    with running_app(config_dir, TOKEN, allow_reset=True, extra_env=extra_env) as url:
        yield url


@pytest.fixture(scope="session")
def app_url(tmp_path_factory) -> Generator[str, None, None]:
    """Main app with setup complete (used by non-wizard tests)."""
    with e2e_app(tmp_path_factory.mktemp("config_main")) as url:
        complete_setup(url, TOKEN)
        yield url


@pytest.fixture(scope="session")
def app_url_wizard(tmp_path_factory, worker_id) -> Generator[str, None, None]:
    """Session-scoped Flask subprocess for wizard tests, per xdist worker.

    Standard pytest-xdist pattern: each worker gets ONE long-lived
    Flask subprocess that all the worker's wizard tests share, because
    a boot takes seconds.
    Without xdist, ``worker_id`` is "master"; under xdist it's
    "gw0", "gw1", ... so concurrent workers don't share state.

    ``_reset_wizard_state`` below puts the app back to first run
    before each wizard test.
    """
    with e2e_app(tmp_path_factory.mktemp(f"config_wizard_{worker_id}")) as url:
        yield url


@pytest.fixture(autouse=True)
def _reset_wizard_state(request) -> None:
    """Put the wizard app back to first run before each test that uses it; does nothing for the others."""
    if "app_url_wizard" in request.fixturenames:
        reset_app(request.getfixturevalue("app_url_wizard"), TOKEN)


# ---------------------------------------------------------------------------
# Auth bypass (real /login form POST → captured Flask session cookie)
# ---------------------------------------------------------------------------


@pytest.fixture
def auth_token() -> str:
    return TOKEN


def _capture_session_cookie(target_url: str) -> dict:
    """Sign in to an ``e2e_app`` through the real login form + return the session cookie as a Playwright dict."""
    return login_cookie(target_url, TOKEN)


@pytest.fixture(scope="session")
def session_cookie(app_url: str) -> dict:
    return _capture_session_cookie(app_url)


@pytest.fixture(scope="session")
def session_cookie_wizard(app_url_wizard: str) -> dict:
    """Session-scoped — matches ``app_url_wizard``'s scope.

    Function-scoped here would POST /login per test, and Flask-Limiter's
    rate limit on /login fires after ~5 logins in a short window
    (HTTP 429). The Flask session cookie is signed with the secret key
    (which doesn't change across resets) so a single capture remains
    valid for the whole session.
    """
    return _capture_session_cookie(app_url_wizard)


@pytest.fixture
def authed_page(page: Page, context: BrowserContext, app_url: str, session_cookie: dict) -> Page:
    """Page on the main app with the session cookie injected. Caller `page.goto(...)` to navigate."""
    context.add_cookies([session_cookie])
    return page


@pytest.fixture
def wizard_page(page: Page, context: BrowserContext, app_url_wizard: str, session_cookie_wizard: dict) -> Page:
    """Page on the wizard app with session cookie injected.

    Auto-mocks GET+POST /api/setup/state so a previous test's walk
    (which actually persists `current_step` to setup_state.json) doesn't
    auto-resume mid-wizard in the next test. Caller `page.goto(app_url_wizard + '/setup')`.
    """
    from ._mocks import mock_setup_state

    context.add_cookies([session_cookie_wizard])
    mock_setup_state(page, current_step=1)
    return page


# ---------------------------------------------------------------------------
# UI helpers
# ---------------------------------------------------------------------------


def accept_app_confirm(page: Page, timeout: int = 3000) -> None:
    """Click the in-app ``appConfirm`` Bootstrap modal's OK button.

    The app uses a custom modal (``#appConfirmModal``) instead of the
    native ``window.confirm()`` dialog, so ``page.on('dialog', ...)`` is
    a no-op for those flows. Tests that trigger a confirm-required
    action must call this helper after the click that opens the modal.
    """
    btn = page.locator("#appConfirmModalOkBtn")
    btn.wait_for(state="visible", timeout=timeout)
    btn.click()


def watch_modal_shown(page: Page, modal_id: str) -> None:
    """Start listening for a Bootstrap modal's ``shown.bs.modal`` before the click that opens it.

    Bootstrap ignores a close (its ✕, a ``data-bs-dismiss`` button, Escape, ``hide()``) while a dialog is still opening
    (until its ``.modal-dialog`` has slid in, after the fade), and Playwright's "visible" is true from the fade's first
    frame, so a test that closes a dialog it just opened pairs this with :func:`expect_modal_shown`. The listener is on
    the document (Bootstrap's events bubble), so it also catches a dialog the click creates (the folder picker).
    """
    page.evaluate(
        "(id) => { const el = document.getElementById(id); if (el) delete el.dataset.e2eShown;"
        " const mark = (event) => { if (event.target.id !== id) return; event.target.dataset.e2eShown = '1';"
        " document.removeEventListener('shown.bs.modal', mark); };"
        " document.addEventListener('shown.bs.modal', mark); }",
        modal_id,
    )


def expect_modal_shown(page: Page, modal_id: str, timeout: int = 5000) -> None:
    """Wait until the modal :func:`watch_modal_shown` armed has finished opening."""
    expect(page.locator(f'#{modal_id}[data-e2e-shown="1"]')).to_be_attached(timeout=timeout)


def touch_edit_form(page: Page) -> None:
    """Mark the open Edit Server dialog as edited without changing a value.

    Save stays disabled until the form is edited, so a test that saves exactly what was loaded first re-enters one
    field the way a user retyping it would (an ``input`` event on the display name). Works from any tab.
    """
    page.evaluate(
        "() => document.getElementById('editServerDisplayName').dispatchEvent(new Event('input', { bubbles: true }))"
    )


# ---------------------------------------------------------------------------
# Browser config
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def browser_context_args(browser_context_args):
    return {
        **browser_context_args,
        "viewport": {"width": 1280, "height": 720},
        "ignore_https_errors": True,
    }


# ---------------------------------------------------------------------------
# Backend-real fixtures
# ---------------------------------------------------------------------------
#
# Unlike ``app_url`` (which is paired with ``page.route()`` mocks at the
# HTTP boundary), these fixtures stand up a Flask subprocess where:
#
#   * GET /api/* responses come from the real Flask routes
#   * SocketIO events are emitted by the real JobManager
#   * Real APScheduler is running in-process
#   * Real WorkerPool runs jobs (FFmpeg shimmed via PATH override)
#
# Tests should NOT register ``page.route()`` mocks against API endpoints
# they care about — the whole point is to drive the real backend.


def _complete_settings(settings_overrides: dict | None = None) -> dict:
    """Settings that mark setup complete, so the dashboard loads without a wizard walk."""
    settings = {
        "setup_complete": True,
        "cpu_threads": 0,
        "gpu_threads": 0,
        "thumbnail_interval": 5,
        "thumbnail_quality": 4,
        "tonemap_algorithm": "hable",
        "log_level": "INFO",
        "log_rotation_size": "10 MB",
        "log_retention_count": 5,
        "job_history_days": 30,
        "gpu_config": [],
        "path_mappings": [],
        "exclude_paths": [],
        "media_servers": [],
        "plex_verify_ssl": True,
        "auto_requeue_on_restart": False,
        "webhook_delay": 1,
    }
    if settings_overrides:
        settings.update(settings_overrides)
    return settings


def _seed_settings_complete(config_dir: str, settings_overrides: dict | None = None) -> None:
    """Pre-write a settings.json that marks setup complete before the subprocess boots."""
    Path(config_dir).mkdir(parents=True, exist_ok=True)
    (Path(config_dir) / "settings.json").write_text(json.dumps(_complete_settings(settings_overrides)))


def _build_fake_ffmpeg_path(tmp_dir: str) -> str:
    """Create a directory with a fake ``ffmpeg`` + ``ffprobe`` shim.

    The shim is a no-op shell script that prints minimal stderr so the
    FFmpeg progress parser doesn't choke. Tests that hit code paths
    actually invoking FFmpeg should override the script per-test.
    """
    bin_dir = Path(tmp_dir) / "fake_bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name in ("ffmpeg", "ffprobe"):
        script = bin_dir / name
        script.write_text("#!/bin/sh\nexit 0\n")
        script.chmod(0o755)
    return str(bin_dir)


@pytest.fixture(scope="module")
def _shared_backend_process(tmp_path_factory, request) -> Generator[tuple[str, str], None, None]:
    """One Flask subprocess per test module, seeded as a setup-complete app with a fake FFmpeg on PATH.

    A module that needs boot-time environment variables (read once at start) sets ``SHARED_BACKEND_ENV`` to a dict of
    them, which is still one boot per module.
    """
    config_dir = tmp_path_factory.mktemp("backend_real_shared_config")
    _seed_settings_complete(str(config_dir))
    extra_env = {
        "PATH": _build_fake_ffmpeg_path(str(config_dir)) + os.pathsep + os.environ.get("PATH", ""),
        "CORS_ORIGINS": "*",
        **getattr(request.module, "SHARED_BACKEND_ENV", {}),
    }
    with e2e_app(config_dir, extra_env) as url:
        yield (url, str(config_dir))


def reset_shared_backend(url: str, settings_overrides: dict | None = None) -> None:
    """Reset the module's shared backend to a clean state holding the seeded settings, in one call."""
    reset_app(url, TOKEN, _complete_settings(settings_overrides))


@pytest.fixture
def shared_backend_app(_shared_backend_process, request) -> tuple[str, str]:
    """The module's subprocess, reset and re-seeded for each test.

    Yields ``(app_url, config_dir)``. ``request.param`` (indirect parametrize) is a dict of settings overrides.
    """
    url, config_dir = _shared_backend_process
    reset_shared_backend(url, dict(getattr(request, "param", None) or {}))
    return (url, config_dir)


@pytest.fixture(scope="module")
def _shared_backend_cookie(_shared_backend_process) -> dict:
    return _capture_session_cookie(_shared_backend_process[0])


@pytest.fixture
def shared_backend_page(page: Page, context: BrowserContext, shared_backend_app, _shared_backend_cookie) -> Page:
    """Authenticated page for ``shared_backend_app``, no API mocks installed."""
    context.add_cookies([_shared_backend_cookie])
    return page
