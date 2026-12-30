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
from urllib.parse import urlparse

import pytest
from flask import Flask
from flask.testing import FlaskClient
from playwright.sync_api import BrowserContext, Page, Route, expect

from media_preview_generator.library_health.store import HealthStore
from tests.helpers.sign_in import sign_in
from tests.loudness.conftest import lifecycle as lifecycle

from ._backend import TOKEN
from ._helpers import (
    _LIBRARIES,
    _MANUAL_SERVERS,
    _SERVERS,
    _serve_file_lists,
    _serve_jobs,
    open_settings,
)
from ._mocks import _fulfill_json, mock_dashboard_defaults, mock_media_servers_status, mock_worker_groups
from ._overlays import overlay_page as overlay_page

# app_boot_payload: tests/test_e2e_dotenv_isolation.py takes it from here.
from .app_harness import app_boot_payload as app_boot_payload
from .app_harness import complete_setup, login_cookie, reset_app, running_app

# ---------------------------------------------------------------------------
# App subprocesses
# ---------------------------------------------------------------------------


@contextmanager
def e2e_app(config_dir: str | Path, extra_env: dict[str, str] | None = None) -> Iterator[str]:
    """Run the app on a free port for the length of a ``with`` block, signed in to with ``TOKEN`` and resettable."""
    with running_app(config_dir, TOKEN, allow_reset=True, extra_env=extra_env) as url:
        yield url


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Refuse a browser test without the e2e mark: it would run with the unit tests, which have no browser."""
    unmarked = [
        item.nodeid
        for item in items
        if Path(__file__).parent in item.path.parents
        and "browser" in getattr(item, "fixturenames", ())
        and item.get_closest_marker("e2e") is None
    ]
    if unmarked:
        raise pytest.UsageError("browser tests without @pytest.mark.e2e: " + ", ".join(unmarked))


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
def own_session_page(page: Page, context: BrowserContext, app_url: str) -> Page:
    """``authed_page`` with a session of its own, for a test that signs out: that ends the session, whoever holds it."""
    context.add_cookies([_capture_session_cookie(app_url)])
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


def accept_app_confirm(page: Page, timeout: int = 3000, *, button: str = "#appConfirmModalOkBtn") -> None:
    """Click the in-app ``appConfirm`` Bootstrap modal's OK button, or its other ``button``.

    The app uses a custom modal (``#appConfirmModal``) instead of the
    native ``window.confirm()`` dialog, so ``page.on('dialog', ...)`` is
    a no-op for those flows. Tests that trigger a confirm-required
    action must call this helper after the click that opens the modal.
    """
    btn = page.locator(button)
    btn.wait_for(state="visible", timeout=timeout)
    # Bootstrap ignores a close asked for while the dialog is still fading in.
    page.wait_for_function(
        "() => !bootstrap.Modal.getInstance(document.getElementById('appConfirmModal'))?._isTransitioning"
    )
    btn.click()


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
    """Authenticated page for ``shared_backend_app``, its API unmocked but for What's new."""
    context.add_cookies([_shared_backend_cookie])
    # What's new comes from GitHub: when that answers, its dialog opens over the page at any moment and takes clicks.
    page.route("**/api/system/whats-new", lambda route: route.fulfill(json={"has_new": False, "entries": []}))
    return page


# ---------------------------------------------------------------------------
# The app inside the test process, for tests that patch what it talks to
# ---------------------------------------------------------------------------


def _reset_app_singletons() -> None:
    """Forget the settings, jobs, schedules and caches an app built in this process leaves behind."""
    from media_preview_generator.gpu.cache import clear_gpu_cache
    from media_preview_generator.markers.store import reset_marker_store
    from media_preview_generator.web import jobs, scheduler
    from media_preview_generator.web.routes import api_inspector
    from media_preview_generator.web.settings_manager import reset_settings_manager

    reset_settings_manager()
    reset_marker_store()
    with jobs.job_lock:
        jobs.job_manager = None
    with scheduler.schedule_lock:
        if scheduler.schedule_manager is not None:
            scheduler.schedule_manager.stop()
            scheduler.schedule_manager = None
    clear_gpu_cache()
    with api_inspector._known_lock:
        api_inspector._known_paths.clear()


@pytest.fixture
def served_app(tmp_path, monkeypatch) -> Iterator[Flask]:
    """The app built in the test process with setup complete. Serve it with ``_helpers.serve_flask``."""
    from media_preview_generator.web.app import create_app
    from media_preview_generator.web.routes._helpers import limiter

    _reset_app_singletons()
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "settings.json").write_text(json.dumps({"setup_complete": True}))
    monkeypatch.setenv("CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("WEB_AUTH_TOKEN", TOKEN)
    app = create_app(config_dir=str(config_dir))
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    # The rate limits count across apps in one process; each test starts with none used.
    limiter.reset()
    yield app
    _reset_app_singletons()


@pytest.fixture
def signed_in_client(served_app: Flask) -> FlaskClient:
    """A test client of ``served_app`` whose session is signed in; ``_helpers.sign_in`` hands it to the browser."""
    client = served_app.test_client()
    sign_in(client)
    return client


# ---------------------------------------------------------------------------
# Fixtures several test files share
# ---------------------------------------------------------------------------


@pytest.fixture
def dashboard(authed_page: Page, app_url: str):
    """Dashboard with two servers' libraries, and a ``load(jobs, processing_paused=False, file_lists=None)`` helper."""
    mock_dashboard_defaults(authed_page)
    mock_media_servers_status(authed_page, servers=_SERVERS)
    authed_page.route("**/api/libraries", lambda r: _fulfill_json(r, {"libraries": _LIBRARIES}))
    jobs_ref: dict = {"jobs": []}
    state = {"paused": False}
    file_lists: dict = {}
    asked: list[str] = []
    _serve_jobs(authed_page, jobs_ref)
    _serve_file_lists(authed_page, file_lists, asked)
    authed_page.route("**/api/processing/state", lambda r: _fulfill_json(r, {"paused": state["paused"]}))

    def load(
        jobs: list[dict] | None = None, processing_paused: bool = False, file_lists_by_id: dict | None = None
    ) -> Page:
        jobs_ref["jobs"] = list(jobs or [])
        state["paused"] = processing_paused
        file_lists.clear()
        file_lists.update(file_lists_by_id or {})
        authed_page.goto(f"{app_url}/")
        authed_page.wait_for_load_state("domcontentloaded")
        if any(job["status"] not in {"pending", "running"} for job in jobs_ref["jobs"]):
            authed_page.locator("#jobStatusFilter").select_option(label="All jobs and history")
        return authed_page

    load.jobs_ref = jobs_ref  # type: ignore[attr-defined]
    load.file_lists_asked = asked  # type: ignore[attr-defined]
    return load


@pytest.fixture
def creation_page(authed_page: Page, app_url: str) -> tuple[Page, list[dict]]:
    page = authed_page
    mock_dashboard_defaults(page)
    mock_media_servers_status(page, servers=_MANUAL_SERVERS)
    page.route("**/api/servers", lambda route: _fulfill_json(route, {"servers": _MANUAL_SERVERS}))
    page.route(
        "**/api/libraries**",
        lambda route: _fulfill_json(
            route,
            {"libraries": [{"id": "1", "name": "Movies", "type": "movie", "server_id": "plex-1"}]},
        ),
    )
    writes: list[dict] = []

    def capture_write(route: Route) -> None:
        if route.request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            writes.append({"path": urlparse(route.request.url).path, "body": route.request.post_data_json})
            _fulfill_json(route, {"id": "sample-created-job", "status": "pending"})
        else:
            route.fallback()

    page.route("**/api/**", capture_write)
    page.goto(f"{app_url}/")
    expect(page.get_by_role("button", name="Process a file or folder", exact=True)).to_be_visible()
    return page, writes


@pytest.fixture
def group_api(authed_page: Page) -> dict:
    state = {
        "groups": [
            {
                "id": "cpu-night",
                "name": "Overnight loudness",
                "enabled": True,
                "members": [{"id": "m-cpu", "resource": "cpu", "device": None, "count": 2, "job_types": ["loudness"]}],
                "availability": {"mode": "scheduled", "windows": [{"days": [0], "start": "23:00", "end": "07:00"}]},
            },
            {
                "id": "gpu-video",
                "name": 'Video <img src=x onerror="window.injected=1">',
                "enabled": True,
                "members": [
                    {
                        "id": "m-gpu",
                        "resource": "gpu",
                        "device": "nvidia0",
                        "count": 2,
                        "job_types": ["previews", "intro_credits"],
                    }
                ],
                "availability": {"mode": "always", "windows": []},
            },
        ],
        "revision": 7,
        "timezone": "Australia/Sydney",
        "limits": {"cpu": 64, "gpu": 64},
        "hardware": [{"device": "nvidia0", "name": "NVIDIA card", "type": "nvidia", "status": "ok"}],
        "capacity": {
            "groups": [
                {
                    "id": "cpu-night",
                    "desired": 2,
                    "available": 0,
                    "busy": 2,
                    "finishing": 0,
                    "state": "active",
                    "next_available_at": None,
                    "members": [
                        {
                            "id": "m-cpu",
                            "resource": "cpu",
                            "device": None,
                            "desired": 2,
                            "target": 2,
                            "available": 0,
                            "busy": 2,
                        }
                    ],
                },
                {
                    "id": "gpu-video",
                    "desired": 2,
                    "available": 1,
                    "busy": 1,
                    "finishing": 0,
                    "state": "active",
                    "next_available_at": None,
                    "members": [
                        {
                            "id": "m-gpu",
                            "resource": "gpu",
                            "device": "nvidia0",
                            "desired": 2,
                            "target": 2,
                            "available": 1,
                            "busy": 1,
                        }
                    ],
                },
            ]
        },
        "warnings": [],
    }
    return mock_worker_groups(authed_page, state=state)


@pytest.fixture
def settings_page(authed_page: Page, app_url: str) -> Page:
    """/settings on mocked data, filled in. See ``open_settings``."""
    return open_settings(authed_page, app_url)


@pytest.fixture
def health_store(tmp_path_factory) -> Generator[HealthStore, None, None]:
    """The running app's Library Health results; what a test puts there is removed after it."""
    config_dir = next(tmp_path_factory.getbasetemp().glob("config_main*"))
    store = HealthStore(str(config_dir / "library_health.db"))
    yield store
    store.remove_missing_servers(set())
