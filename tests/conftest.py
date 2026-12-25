"""
Pytest configuration and shared fixtures for test suite.

Provides common test fixtures including mock configs, Plex responses,
temporary directories, and helper functions for mocking FFmpeg and Plex.
"""

import atexit
import functools
import io
import os
import shutil
import socket
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from tests import module_app
from tests.docs_toolchain import DOCS_BUILD_TIMEOUT_S, build_site
from tests.helpers.app_state import reset_app_state
from tests.helpers.ram_temp import ram_temp_root
from tests.helpers.sign_in import sign_in
from tests.helpers.vcr_scrub import _scrub_request_uri, _scrub_response_body
from tests.module_app import module_flask_app, shared_flask_app  # noqa: F401

# Their bare asserts keep pytest's value output. The fixtures below import them inside their bodies: the Windows job
# loads this file, and the FFmpeg harness names signals Windows doesn't have.
pytest.register_assert_rewrite("tests.helpers.chapters", "tests.helpers.ffmpeg_runs")

# ---------------------------------------------------------------------------
# tmp_path and pytest's own base temp dir default to /tmp. The suite's
# sqlite-heavy fixtures fsync a few thousand times, so a /tmp on a slow disk
# adds minutes of pure disk-sync wait; tmpfs has no fsync cost. An explicit
# PYTEST_DEBUG_TEMPROOT wins. This must run before any tmp_path is created.
# ---------------------------------------------------------------------------
if "PYTEST_DEBUG_TEMPROOT" not in os.environ and (_ram_root := ram_temp_root()):
    os.environ["PYTEST_DEBUG_TEMPROOT"] = _ram_root

# ---------------------------------------------------------------------------
# Every default config location (webhook history, jobs.db, markers.db, ffmpeg
# failure logs, auth.json) falls back to /config when CONFIG_DIR is unset, and
# on a Docker host /config can hold other services' live configs. Point it at
# a throwaway folder per test process, before anything imports the package:
# auth.py reads CONFIG_DIR at import time. Tests that need their own folder
# still set CONFIG_DIR themselves.
# ---------------------------------------------------------------------------
_TEST_CONFIG_DIR = tempfile.mkdtemp(prefix="mpg-test-config-")
os.environ["CONFIG_DIR"] = _TEST_CONFIG_DIR
atexit.register(shutil.rmtree, _TEST_CONFIG_DIR, ignore_errors=True)


def _container_markers() -> tuple[str, ...]:
    """The app's container marker files, read before ``_outside_docker`` blanks them for a test."""
    from media_preview_generator import utils

    return utils._CONTAINER_MARKERS


def _share_werkzeug_url_builders() -> None:
    """Compile each distinct route's URL builder once per test process instead of once per app.

    About 2,100 tests build the Flask app, and each build registers ~170 routes. Werkzeug generates and compiles two
    Python builder functions per route, which is ~70% of ``create_app``. A builder depends only on the route's pattern,
    its default keys and ``append_unknown``; it reaches the converters through the rule it is bound to. So one function
    per key serves every app. Routes whose defaults fill a URL part are compiled as usual. If Werkzeug's internals
    change shape, nothing is patched and builds just run at full cost.
    """
    from werkzeug.routing.rules import Rule

    compile_builder = getattr(Rule, "_compile_builder", None)
    if compile_builder is None:
        return
    builders: dict[tuple, object] = {}

    def shared_compile_builder(self: Rule, append_unknown: bool = True):  # Werkzeug's private signature
        trace = getattr(self, "_trace", None)
        defaults = self.defaults or {}
        if trace is None or any(is_dynamic and part in defaults for is_dynamic, part in trace):
            return compile_builder(self, append_unknown)
        key = (self.rule, tuple(trace), tuple(str(name) for name in defaults), append_unknown)
        builder = builders.get(key)
        if builder is None:
            builder = builders[key] = compile_builder(self, append_unknown)
        return builder

    Rule._compile_builder = shared_compile_builder


_share_werkzeug_url_builders()
_CONTAINER_MARKERS = _container_markers()


if sys.platform == "darwin":
    # Defined only on a Mac, so no other platform pays for them in every test.

    @pytest.fixture(autouse=True)
    def _plex_folders_are_linux_plex(monkeypatch):
        """The fixtures build Linux Plex folders, Preferences.xml beside the database. On a Mac, read them as that
        rather than as a Linux Plex shared into macOS, which the publisher refuses (``plex_db._linux_plex_on_a_mac``).
        tests/nodes/test_plex_db_macos.py switches it back on where it tests the Mac's own Plex."""
        from media_preview_generator.markers.publishers import plex_db

        monkeypatch.setattr(plex_db, "_PLEX_PREFS_IN_PLIST", False)

    @pytest.fixture(autouse=True)
    def _profile_5_off_a_mac(monkeypatch):
        """Run the Profile 5 and Vulkan-probe tests as on Linux, also when the suite runs on a Mac. The tests of the
        Mac branches set ``utils.is_macos`` back to True themselves."""
        from media_preview_generator import utils

        monkeypatch.setattr(utils, "is_macos", lambda: False)


@pytest.fixture(autouse=True)
def _outside_docker(monkeypatch):
    """Every test starts outside Docker, whatever the host is, so the suite takes the same branches on a developer
    machine, in CI and inside the app image. ``in_docker`` turns Docker on."""
    from media_preview_generator import utils

    monkeypatch.setattr(utils, "_CONTAINER_MARKERS", ())
    monkeypatch.delenv("container", raising=False)
    monkeypatch.delenv("DOCKER_CONTAINER", raising=False)
    # The answer to "can this setpriv set a parent death signal" is kept per process; a test may have faked it.
    utils._setpriv_checked.cache_clear()
    yield
    utils._setpriv_checked.cache_clear()


@pytest.fixture
def in_docker(monkeypatch):
    """Run as the app does in Docker, where FFmpeg and the analysis helpers start behind ``setpriv``."""
    monkeypatch.setenv("DOCKER_CONTAINER", "true")


@pytest.fixture
def real_container_markers(monkeypatch):
    """The marker files ``is_docker_environment`` looks for, for the tests of that detection itself."""
    monkeypatch.setattr("media_preview_generator.utils._CONTAINER_MARKERS", _CONTAINER_MARKERS)


@pytest.fixture(autouse=True)
def _reset_app_state(request):
    """Start and end every test without the web app's singletons (``reset_app_state``).

    A module with ``SHARED_FLASK_APP`` keeps its app, and those with it, for the whole module; ``tests/module_app.py``
    puts it back between tests.
    """
    if getattr(request.module, "SHARED_FLASK_APP", False):
        yield
        return
    reset_app_state()
    yield
    reset_app_state()


@pytest.fixture(autouse=True)
def _reset_process_state():
    """Forget the process-wide state a test can leave behind, before and after every test.

    - GPU failure streaks: worker tests feed the real tracker, and five unrelated fallback cases could otherwise
      create a notification in a later API test on that worker.
    - The shutdown flag, the frame-cache singleton (its ``base_dir`` lock trips the "already initialised with a
      different base_dir" guard), the Plex and Jellyfin refresh throttles (tests reuse the same folders and URL) and
      the trusted Plex database file and schema checks.
    - What was learned about a server at the tests' shared addresses: that it is unreachable, that its certificate
      went unchecked (both logged once) and its scheduled-jobs settings; and the Inspector's servers resting after a
      timeout.
    - The Vulkan probe's answer, so one test's fake device isn't the next one's.
    - A ``settings.json`` saved in the per-process config folder by a test that set no folder of its own: the next
      test's first settings read would load it, and log that it did.
    - The text-detection pool's CPU limit source: a node's credits op sizes the pool by its own tasks, the app's tests
      by the settings. Looked up, not imported: most tests never load text detection.
    """
    from media_preview_generator import plex_client, shutdown
    from media_preview_generator.gpu import vulkan_probe
    from media_preview_generator.inspector import lookups
    from media_preview_generator.jobs.gpu_fallback import get_gpu_fallback_tracker
    from media_preview_generator.markers.publishers import plex_db
    from media_preview_generator.processing.frame_cache import reset_frame_cache
    from media_preview_generator.servers import jellyfin, plex_scheduled_jobs

    def reset() -> None:
        get_gpu_fallback_tracker().reset()
        shutdown._shutting_down = False
        reset_frame_cache()
        plex_client._partial_scan_sent_at.clear()
        plex_client._plex_outages.clear()
        plex_client._unchecked_certificate_warned.clear()
        plex_scheduled_jobs._cache.clear()
        lookups._silent.clear()
        vulkan_probe._reset_vulkan_device_cache()
        jellyfin._full_refresh_sent_at.clear()
        jellyfin._timeouts.clear()
        plex_db._ready_file_checks.clear()
        plex_db._schema_read_ok_at.clear()
        # Unlinked by name, without looking first: a test's stand-in for os.stat can still be in place here.
        Path(_TEST_CONFIG_DIR, "settings.json").unlink(missing_ok=True)

    reset()
    yield
    reset()
    set_limit_source = getattr(
        sys.modules.get("media_preview_generator.markers.credits.textdet_helper"), "set_cpu_limit_source", None
    )
    if callable(set_limit_source):
        set_limit_source(None)


def _grouped_by_folder(args: list[str], invocation_dir: Path) -> list[str]:
    """The command line's test paths with each folder's paths together, folders and paths in first-seen order.

    pytest 9 binds a conftest's fixtures to the first collector of its folder. A folder named twice with another
    folder's path between (``tests/markers/a.py tests/test_jobs.py tests/markers/b.py``) gets a second collector, and
    the second group's tests lose that conftest's fixtures (``client``) and autouse fixtures.

    Args:
        args: Paths or node ids (``path::Class::test``), relative to ``invocation_dir`` or absolute.
        invocation_dir: The folder pytest ran in.

    Returns:
        The same args, regrouped; a path's own node ids keep their order.
    """
    first_seen: dict[Path, int] = {}
    chains = []
    for arg in args:
        path = Path(os.path.normpath(invocation_dir / arg.split("::", 1)[0]))
        chain = [path, *path.parents][::-1]
        chains.append([first_seen.setdefault(part, len(first_seen)) for part in chain])
    order = sorted(range(len(args)), key=lambda i: chains[i])
    return [args[i] for i in order]


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Give every test that needs the built docs site the time a Jekyll build may take.

    The build runs inside whichever test asks first (the ``site`` fixture), and a Docker build installs
    the gems first; under the 30 s default a slow one ends the whole run.
    """
    for item in items:
        if "site" in getattr(item, "fixturenames", ()) and item.get_closest_marker("timeout") is None:
            item.add_marker(pytest.mark.timeout(DOCS_BUILD_TIMEOUT_S))


def pytest_configure(config: pytest.Config) -> None:
    """Collect each folder of the command line's test paths once (see ``_grouped_by_folder``)."""
    config.args[:] = _grouped_by_folder(list(config.args), config.invocation_params.dir)


def _keep_scheduler_jobs_in_memory() -> None:
    """Swap the scheduler's SQLite job store for APScheduler's in-memory one, for the whole run.

    Every ``ScheduleManager`` would otherwise create a SQLite database, in each of the tests that build the Flask app.
    No test restarts a scheduler on a saved job store: schedules persist in ``schedules.json``.
    """
    from apscheduler.jobstores.memory import MemoryJobStore

    from media_preview_generator.web import scheduler

    class UrlIgnoringMemoryJobStore(MemoryJobStore):
        def __init__(self, url: str) -> None:
            super().__init__()

    scheduler.SQLAlchemyJobStore = UrlIgnoringMemoryJobStore


_keep_scheduler_jobs_in_memory()


_real_getaddrinfo = socket.getaddrinfo


def _fail_unmocked_network_fast() -> None:
    """Make an unmocked outbound connection fail instantly instead of stalling.

    Several tests reach vendor code paths (``check_plugin_installed``, ``test_connection``, ``trigger_refresh``) that
    were never stubbed. They still pass, because the app is tolerant of an unreachable server, but each spends ~5 s
    in DNS and connect before giving up, which made them the first to blow the per-test timeout on a busy machine.

    Resolving anything but loopback raises at once, so the same code takes the same branch at the same speed every
    time. Installed once at import, so no test pays for it; a test that patches ``socket.getaddrinfo`` itself gets
    its patch undone back to this guard. Tests that WANT a network call must mock it; only a test whose cassette is
    being recorded gets through (``_reach_the_server_being_recorded``).
    """
    loopback = {"localhost", "localhost.localdomain", "127.0.0.1", "0.0.0.0", "::1", "", None}

    def guarded_getaddrinfo(host, port, *args, **kwargs):
        if host in loopback:
            return _real_getaddrinfo(host, port, *args, **kwargs)
        raise socket.gaierror(socket.EAI_NONAME, f"[test sandbox] refusing to resolve {host!r}")

    socket.getaddrinfo = guarded_getaddrinfo


_fail_unmocked_network_fast()


@pytest.fixture
def set_frame_interval(monkeypatch):
    """Give the whole app this thumbnail interval for one test, as saving it in Settings would."""

    def _set(seconds: int) -> None:
        monkeypatch.setattr("media_preview_generator.config.global_frame_interval", lambda read: seconds)

    return _set


@pytest.fixture(scope="session", autouse=True)
def _isolate_dotenv_from_tests():
    """Prevent the developer's local ``.env`` from leaking into the test suite.

    Production ``upgrade._migrate_env_vars()`` calls ``dotenv.load_dotenv()``,
    which reads the repo-root ``.env`` into ``os.environ``. On a dev machine
    that file holds real ``PLEX_URL`` / ``PLEX_TOKEN`` values; once they land in
    ``os.environ`` they survive ``reset_settings_manager()`` and every
    subsequent ``create_app()`` runs ``upgrade._migrate_env_vars()`` against the
    still-poisoned env — writing real credentials into per-test temp
    ``settings.json`` and breaking ~35 tests that assert on the absence of
    ``plex_url`` / ``plex_token`` / ``setup_complete``.

    Fix: (a) replace ``load_dotenv`` with a no-op for the test session, and
    (b) pre-clean ``os.environ`` of every migration key (plus the deprecated
    ones, in case a developer shell still sets them).

    Yields the values taken out of the environment, by name.
    """
    import media_preview_generator.upgrade as _upgrade_mod
    from media_preview_generator.upgrade import _ENV_MIGRATION_MAP, _IGNORED_ENV_VARS, _SEEDED_GPU_ENV_VARS

    original_load_dotenv = _upgrade_mod.load_dotenv
    _upgrade_mod.load_dotenv = lambda *a, **kw: None

    keys_to_clean = [env_name for env_name, *_ in _ENV_MIGRATION_MAP]
    keys_to_clean += [*_SEEDED_GPU_ENV_VARS, "PLEX_LIBRARIES", *_IGNORED_ENV_VARS]
    saved = {k: os.environ.pop(k) for k in keys_to_clean if k in os.environ}

    try:
        yield saved
    finally:
        _upgrade_mod.load_dotenv = original_load_dotenv
        os.environ.update(saved)


@pytest.fixture(autouse=True)
def _reach_the_server_being_recorded(request, monkeypatch, _isolate_dotenv_from_tests):
    """With ``--record-mode``, give a ``vcr`` test the real resolver and the shell's Plex address and token back."""
    if request.node.get_closest_marker("vcr") is None or request.getfixturevalue("record_mode") == "none":
        return
    monkeypatch.setattr(socket, "getaddrinfo", _real_getaddrinfo)
    for name in ("PLEX_URL", "PLEX_TOKEN"):
        if name in _isolate_dotenv_from_tests:
            monkeypatch.setenv(name, _isolate_dotenv_from_tests[name])


@pytest.fixture(scope="session", autouse=True)
def _no_real_vulkan_check():
    """The per-GPU Vulkan check runs the Vulkan probe (FFmpeg) and reads /dev/dri; no test wants the host's answer.
    Tests of the check itself call ``check_gpus`` or import ``get_vulkan_checks`` before this patch applies."""
    from media_preview_generator.gpu import vulkan_check
    from media_preview_generator.web.routes import api_vulkan

    def no_checks(gpus):
        return [None] * len(gpus)

    with pytest.MonkeyPatch.context() as session_patch:
        session_patch.setattr(vulkan_check, "get_vulkan_checks", no_checks)
        session_patch.setattr(api_vulkan, "get_vulkan_checks", no_checks)
        yield


@pytest.fixture
def fixtures_dir():
    """Return path to fixtures directory."""
    return Path(__file__).parent / "fixtures"


def write_bif(
    path,
    *,
    frames: int | None = None,
    multiplier_ms: int = 10_000,
    timestamps: list[int] | None = None,
    jpegs: list[bytes] | None = None,
) -> str:
    """Write a minimal BIF with one JPEG per index entry.

    Args:
        path: Destination file; parent directories are created.
        frames: Frame count (default: ``len(timestamps)`` or ``len(jpegs)``).
        multiplier_ms: Header interval multiplier in milliseconds.
        timestamps: Index timestamps (default: ``0, 1, 2, ...``).
        jpegs: The frames' bytes, for a test that reads the pictures back (default: tiny stand-ins).

    Returns:
        The path as a string.
    """
    import struct

    from media_preview_generator.bif_reader import BIF_MAGIC

    if timestamps is None:
        timestamps = list(range(len(jpegs) if jpegs is not None else frames or 0))
    if jpegs is None:
        jpegs = [b"\xff\xd8\xff" + bytes([i % 256]) * 10 for i in range(len(timestamps))]
    header = BIF_MAGIC + struct.pack("<III", 0, len(jpegs), multiplier_ms) + b"\x00" * 44
    offset = len(header) + 8 * (len(jpegs) + 1)
    index = b""
    for ts, jpeg in zip(timestamps, jpegs, strict=True):
        index += struct.pack("<II", ts, offset)
        offset += len(jpeg)
    index += struct.pack("<II", 0xFFFFFFFF, offset)
    os.makedirs(os.path.dirname(str(path)), exist_ok=True)
    with open(path, "wb") as f:
        f.write(header + index + b"".join(jpegs))
    return str(path)


def page_token(client, path: str = "/logs", headers: dict | None = None) -> str:
    """The CSRF token a page of the app hands its scripts (base.html's meta tag)."""
    import re

    html = client.get(path, headers=headers).get_data(as_text=True)
    match = re.search(r'<meta name="csrf-token" content="([^"]+)"', html)
    assert match, f"{path} has no csrf-token meta tag"
    return match.group(1)


# Metadata-only changes: an *arr re-import that re-hardlinks the file, a chmod, a touch that keeps its times.
CTIME_ONLY_CHANGES = ("hard_link", "chmod", "same_times")
# Real changes to the file a preview was made from.
SOURCE_CHANGES = ("mtime", "size", "inode")
# The real changes a fingerprint saved by an earlier run still catches: a new inode alone is a move or remount (#414).
RECORDED_SOURCE_CHANGES = ("mtime", "size")


def change_ctime_only(path, how: str) -> None:
    """Move ``path``'s change time while its device, inode, size and modification time stay the same.

    Args:
        path: An existing regular file.
        how: One of ``CTIME_ONLY_CHANGES``.
    """
    import time

    before = os.stat(path)
    for _ in range(200):
        if how == "hard_link":
            link = f"{path}.link"
            os.link(path, link)
            os.unlink(link)
        elif how == "chmod":
            os.chmod(path, before.st_mode)
        else:
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = os.stat(path)
        if after.st_ctime_ns != before.st_ctime_ns:
            break
        time.sleep(0.005)  # a coarse filesystem clock may not have ticked yet
    assert after.st_ctime_ns != before.st_ctime_ns
    assert (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) == (
        before.st_dev,
        before.st_ino,
        before.st_size,
        before.st_mtime_ns,
    )


def change_source(path, how: str) -> None:
    """Change ``path`` the way a re-encode or replacement does, keeping every other identity field where it can.

    Args:
        path: An existing regular file.
        how: One of ``SOURCE_CHANGES``: a new modification time, a new size at the old time, or the same bytes and
            time under a new inode (a replaced file).
    """
    before = os.stat(path)
    if how == "mtime":
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
    elif how == "size":
        with open(path, "ab") as f:
            f.write(b"more")
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    else:
        replacement = f"{path}.replacement"
        shutil.copyfile(path, replacement)
        os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
        os.replace(replacement, path)
        assert os.stat(path).st_ino != before.st_ino


@pytest.fixture
def previews_on_for_every_path(monkeypatch):
    """For tests of webhook batching and delays: every path gets a preview job. Which files get one is covered in
    tests/journeys/test_journey_webhook_jobs_per_feature.py."""
    monkeypatch.setattr("media_preview_generator.web.webhooks._previews_wanted", lambda path, pin: True)


@pytest.fixture
def mock_auth_config(tmp_path, monkeypatch):
    """Point the auth module and settings singleton at ``tmp_path``."""
    monkeypatch.setattr("media_preview_generator.web.auth.AUTH_FILE", str(tmp_path / "auth.json"))
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    from media_preview_generator.web.routes import clear_gpu_cache
    from media_preview_generator.web.settings_manager import reset_settings_manager

    reset_settings_manager()
    clear_gpu_cache()
    return str(tmp_path)


@pytest.fixture
def flask_app(request):
    """Flask app (setup not complete) rooted at ``tmp_path``.

    A module that sets ``SHARED_FLASK_APP`` gets the app built once for the module instead (``tests/module_app.py``).
    """
    if getattr(request.module, "SHARED_FLASK_APP", False):
        return request.getfixturevalue("shared_flask_app")
    from media_preview_generator.web.app import create_app

    tmp_path = request.getfixturevalue("tmp_path")
    request.getfixturevalue("mock_auth_config")
    app = create_app(config_dir=str(tmp_path))
    app.config["TESTING"] = True
    return app


@pytest.fixture
def client(flask_app):
    """Flask test client for ``flask_app``."""
    return flask_app.test_client()


@pytest.fixture
def job_runner_app(tmp_path, monkeypatch):
    """A set-up app with one Plex server, for tests that drive real preview jobs through ``start_job_async``."""
    from tests.journeys.conftest import build_journey_app, make_plex_config_folder

    return build_journey_app(
        tmp_path,
        monkeypatch,
        {
            "setup_complete": True,
            "webhook_enabled": True,
            "media_servers": [
                {
                    "id": "plex-1",
                    "type": "plex",
                    "name": "Plex Main",
                    "enabled": True,
                    "url": "http://plex:32400",
                    "auth": {"token": "tok"},
                    "libraries": [{"id": "1", "name": "Movies", "enabled": True}],
                    "output": {"adapter": "plex_bundle", "plex_config_folder": make_plex_config_folder(tmp_path)},
                }
            ],
        },
    )


@pytest.fixture
def authenticated_client(flask_app, client):
    """``client`` on a set-up app, signed in, with CSRF off."""
    from media_preview_generator.web.settings_manager import get_settings_manager

    get_settings_manager().complete_setup()
    flask_app.config["WTF_CSRF_ENABLED"] = False
    sign_in(client)
    return client


@pytest.fixture
def auth_headers():
    """Valid ``X-Auth-Token`` header for the app built on ``mock_auth_config``."""
    from media_preview_generator.web.auth import get_auth_token

    return {"X-Auth-Token": get_auth_token()}


@pytest.fixture
def two_cpu_worker_app(request):
    """The module's app (``SHARED_FLASK_APP``), with one disabled GPU and two CPU workers and nothing paused."""
    from media_preview_generator.web.settings_manager import get_settings_manager

    app = request.getfixturevalue("shared_flask_app")
    disabled_gpu = {"device": "cuda:0", "name": "GPU", "enabled": False, "workers": 0, "ffmpeg_threads": 2}
    with app.app_context():
        settings = get_settings_manager()
        settings.update({"gpu_config": [disabled_gpu], "cpu_threads": 2})
        settings.processing_paused = False
    return app


@pytest.fixture
def loguru_caplog(caplog):
    """Forward loguru records (DEBUG and up) into pytest's ``caplog``."""
    import logging

    from loguru import logger

    class _PropagateHandler(logging.Handler):
        def emit(self, record):  # pragma: no cover - handler glue
            logging.getLogger(record.name).handle(record)

    handler_id = logger.add(_PropagateHandler(), level="DEBUG", format="{message}")
    caplog.set_level(logging.DEBUG)
    try:
        yield caplog
    finally:
        logger.remove(handler_id)


@pytest.fixture
def mock_config(tmp_path):
    """A real ``Config`` with test values and temp folders under ``tmp_path``; assign to a field to override it.

    Not a mock: every field nobody sets has the default a real run would see, and a name ``Config`` doesn't have fails.
    The temp folders aren't created, so ``tmp_path`` starts empty.
    """
    from media_preview_generator.config import Config

    return Config(
        plex_url="http://localhost:32400",
        plex_token="test_token_12345",
        plex_timeout=60,
        plex_verify_ssl=True,
        plex_libraries=[],
        plex_config_folder="/config/plex",
        plex_local_videos_path_mapping="",
        plex_videos_path_mapping="",
        path_mappings=[],
        plex_bif_frame_interval=5,
        thumbnail_quality=4,
        regenerate_thumbnails=False,
        sort_by=None,
        gpu_threads=1,
        cpu_threads=1,
        ffmpeg_threads=2,
        tmp_folder=str(tmp_path / "tmp"),
        ffmpeg_path="/usr/bin/ffmpeg",
        log_level="INFO",
        routing_rules={"dolby_vision": False, "hdr": False},  # tests that route files switch rules on
        working_tmp_folder=str(tmp_path / "tmp"),
    )


@pytest.fixture
def mock_config_for_processing(mock_config, tmp_path):
    """``mock_config`` with a working folder under ``tmp_path``."""
    mock_config.working_tmp_folder = str(tmp_path / "tmp")
    return mock_config


@pytest.fixture
def ffmpeg_run(mock_config, tmp_path):
    """Preview one file with FFmpeg replaced by a script of attempts; see ``tests/helpers/ffmpeg_runs.py``."""
    from tests.helpers.ffmpeg_runs import make_ffmpeg_run

    return make_ffmpeg_run(mock_config, tmp_path)


@pytest.fixture
def chapter_config():
    """The settings a chapter run reads."""
    from tests.helpers.chapters import make_chapter_config

    return make_chapter_config()


@pytest.fixture
def chapter_plan(tmp_path):
    """A prepared two-chapter plan for a stable file."""
    from tests.helpers.chapters import make_chapter_plan

    return make_chapter_plan(tmp_path)


@pytest.fixture
def chapter_extraction(monkeypatch):
    """``(extract, register)``: the mocks standing in for the frame grab and the Plex registration."""
    from tests.helpers.chapters import make_chapter_extraction

    return make_chapter_extraction(monkeypatch)


def plex_server_config(config):
    """The saved Plex server the Plex settings of ``config`` (the ``mock_config`` fixture) describe."""
    from media_preview_generator.servers.base import Library, ServerConfig, ServerType

    return ServerConfig(
        id="plex-test",
        type=ServerType.PLEX,
        name="Test Plex",
        enabled=True,
        url=config.plex_url,
        auth={"token": config.plex_token},
        verify_ssl=config.plex_verify_ssl,
        timeout=config.plex_timeout,
        libraries=[Library(id=key, name=key, remote_paths=(), enabled=True) for key in config.plex_library_ids or []],
        path_mappings=list(config.path_mappings),
        output={"plex_config_folder": config.plex_config_folder},
    )


@pytest.fixture(scope="session")
def video_mediainfo_cant_read(tmp_path_factory) -> str:
    """A real 4 s video whose title holds U+FFFF: MediaInfo copies the tag into its XML as it is, so pymediainfo can't
    read that XML (``ParseError``), while FFmpeg reads the file fine."""
    import subprocess
    import xml.etree.ElementTree as ET

    from pymediainfo import MediaInfo

    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        pytest.skip("needs ffmpeg")
    path = tmp_path_factory.mktemp("mediainfo-cant-read") / "Tagged (2020).mkv"
    subprocess.run(
        [ffmpeg, "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=d=4:s=64x36:r=5", "-c:v", "mpeg4",
         "-metadata", "title=q￿r", str(path)],
        check=True,
        capture_output=True,
        timeout=60,
    )  # fmt: skip
    try:
        MediaInfo.parse(str(path))
    except ET.ParseError:
        return str(path)
    pytest.skip("this MediaInfo writes the tag into XML pymediainfo can read")


@pytest.fixture(scope="session")
def hdr10_video_mediainfo_cant_read(tmp_path_factory) -> str:
    """Like ``video_mediainfo_cant_read``, but an HDR10 (PQ) clip: only FFmpeg and ffprobe can say it is HDR."""
    import subprocess
    import xml.etree.ElementTree as ET

    from pymediainfo import MediaInfo

    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None or shutil.which("ffprobe") is None:
        pytest.skip("needs ffmpeg and ffprobe")
    path = tmp_path_factory.mktemp("mediainfo-cant-read-hdr") / "Tagged HDR (2020).mkv"
    result = subprocess.run(
        [ffmpeg, "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=d=4:s=64x36:r=5",
         "-vf", "setparams=color_trc=smpte2084:colorspace=bt2020nc:color_primaries=bt2020",
         "-c:v", "libx264", "-metadata", "title=q￿r", str(path)],
        capture_output=True,
        timeout=60,
    )  # fmt: skip
    if result.returncode != 0:
        pytest.skip("needs ffmpeg with libx264")
    try:
        MediaInfo.parse(str(path))
    except ET.ParseError:
        return str(path)
    pytest.skip("this MediaInfo writes the tag into XML pymediainfo can read")


@pytest.fixture
def mock_plex_server():
    """Create a mock Plex server with common methods."""
    plex = MagicMock()
    plex.library = MagicMock()
    plex.query = MagicMock()
    return plex


@pytest.fixture
def mock_plex_movie():
    """Create a mock Plex movie item."""
    movie = MagicMock()
    movie.key = "/library/metadata/54321"
    movie.ratingKey = 54321
    movie.title = "Test Movie"
    movie.locations = ["/data/movies/Test Movie (2024)/Test Movie (2024).mkv"]
    return movie


@pytest.fixture
def mock_plex_episode():
    """Create a mock Plex episode item."""
    episode = MagicMock()
    episode.key = "/library/metadata/12345"
    episode.ratingKey = 12345
    episode.title = "Pilot"
    episode.grandparentTitle = "Test Show"
    episode.seasonEpisode = "s01e01"
    episode.locations = ["/data/tv/Test Show/Season 01/Test Show - S01E01 - Pilot.mkv"]
    return episode


@pytest.fixture
def reference_bif(fixtures_dir):
    """Return path to reference BIF fixture."""
    return str(fixtures_dir / "reference.bif")


@pytest.fixture(autouse=True)
def _neutralize_create_app(monkeypatch):
    """Keep ``create_app()`` from starting what outlives a test, and drop the node registry singleton after each one.

    - ``_prewarm_caches`` spawns two daemon threads on every call, a major slowdown in the Flask suites that
      re-create the app per test.
    - ``setup_logging`` adds three loguru handlers (each ``enqueue=True`` with its own writer thread); re-creating the
      app per test piled up ~800 add/removes whose flushes raced pytest's stdout capture.
    - ``_start_node_registry`` starts the nodes' health loop, a daemon thread that would read whichever settings
      manager the next test builds. Tests of the registry build their own ``NodeRegistry`` and start it themselves.
    - ``_start_plex_webhook_secret_move`` would ask plex.tv about any Plex webhook a test's settings hold.
    """
    import media_preview_generator.logging_config as lc_mod
    import media_preview_generator.web.app as app_mod
    from media_preview_generator.nodes import registry as registry_mod

    noop = lambda *a, **kw: None  # noqa: E731
    monkeypatch.setattr(app_mod, "_prewarm_caches", noop)
    monkeypatch.setattr(app_mod, "_start_node_registry", noop)
    monkeypatch.setattr(app_mod, "_start_plex_webhook_secret_move", noop)
    monkeypatch.setattr(lc_mod, "setup_logging", noop)
    monkeypatch.setattr(app_mod, "setup_logging", noop, raising=False)
    registry_mod.set_registry(None)
    yield
    registry_mod.set_registry(None)


@pytest.fixture(autouse=True)
def _reset_shared_dispatcher():
    """Tear down the singleton JobDispatcher around every test.

    Webhooks, single-Plex scans AND (since #243) multi-vendor scans all feed
    one shared ``JobDispatcher`` singleton with a long-lived background loop
    thread and a tracker map. A test that submits to it and doesn't reset
    leaves that loop running inside the xdist worker — its trackers, threads
    and registered callbacks then bleed into unrelated tests on the same
    worker (observed: ``test_processing_multi_server`` flaking only under the
    full parallel run, green in isolation). Resetting before and after each
    test keeps the singleton from crossing test boundaries. No-op when no
    dispatcher was created.

    Admission also retains named requests and their manager callbacks; reset
    its singleton after dispatch has stopped so mocked startup runners cannot
    leave reservations referring to another test's jobs.
    """
    from media_preview_generator.jobs.dispatcher import reset_dispatcher
    from media_preview_generator.web.job_gate import reset_job_gate

    reset_dispatcher()
    reset_job_gate()
    yield
    reset_dispatcher()
    reset_job_gate()


@pytest.fixture(autouse=True)
def _shut_down_dispatchers(monkeypatch):
    """Stop the dispatch loop of every ``JobDispatcher`` a test builds and leaves running, pass or fail.

    ``_reset_shared_dispatcher`` only knows the singleton; a test that builds its own and fails before
    ``shutdown()`` would leave the loop thread running for the rest of the xdist worker.
    """
    import threading

    from media_preview_generator.jobs import dispatcher as dispatcher_mod

    created = []
    real_init = dispatcher_mod.JobDispatcher.__init__

    def recording_init(self, *args, **kwargs):
        real_init(self, *args, **kwargs)
        created.append(self)

    monkeypatch.setattr(dispatcher_mod.JobDispatcher, "__init__", recording_init)
    yield
    for dispatcher in created:
        # A test of the start-up itself leaves a stand-in thread here, which there is nothing to stop.
        thread = dispatcher._dispatch_thread
        if isinstance(thread, threading.Thread) and thread.is_alive():
            dispatcher.shutdown()


@pytest.fixture(autouse=True)
def _close_job_managers(monkeypatch):
    """Close every JobManager a test creates, directly or through ``create_app`` / ``get_job_manager``.

    Each JobManager holds jobs.db open (3 fds with its WAL and shared-memory files) and an hourly retention timer
    whose thread holds the manager, so a test that just drops one leaks both for the rest of the xdist worker's
    run. A few hundred of those pushed a worker past fd 1024, where ``select.select`` raises ValueError.
    """
    from media_preview_generator.web import jobs as jobs_mod

    created = []
    real_init = jobs_mod.JobManager.__init__

    def recording_init(self, *args, **kwargs):
        real_init(self, *args, **kwargs)
        if not module_app.building_shared_app:
            created.append(self)

    monkeypatch.setattr(jobs_mod.JobManager, "__init__", recording_init)
    yield
    for manager in created:
        manager.close()
    with jobs_mod.job_lock:
        if any(jobs_mod.job_manager is manager for manager in created):
            jobs_mod.job_manager = None


@pytest.fixture(autouse=True)
def _neutralize_real_world_calls(request, monkeypatch):
    """Stub out the network / hardware calls that ``run_job`` would
    otherwise make on a developer's laptop or on an unsandboxed CI runner.

    With the sync shim below, ``POST /api/jobs`` route handlers run
    ``run_job`` inline. That path calls ``plex_server(url, token, ...)`` and
    ``ensure_gpu_cache()`` *before* the mocked ``run_processing``. On a
    developer box with ``PLEX_URL`` set this would connect to the user's
    real Plex library (we observed ``Retrieved 9949 media files from
    library 'Movies'`` in a 34 s test run). On CI it would hang on the
    default ``requests`` timeout until ``pytest-timeout`` killed the
    worker — taking the worker's coverage data with it.

    Tests that want the real call (the vendor-API cassette tests and the
    integration suite) opt out by marking themselves ``real_plex_server`` or
    ``real_gpu_detection``. Asking for ``plex_credentials`` (the live test
    server) keeps the real ``plex_server`` too, so a forgotten marker can't
    let a live-server test pass against the stand-in.
    """
    from media_preview_generator import plex_client
    from media_preview_generator.gpu import detect, ffmpeg_capabilities

    # The ``tonemap_cuda`` and ``tonemap_videotoolbox`` probes run FFmpeg; no test wants the host's answer. Every test
    # starts with both "not available", so NVIDIA Dolby Vision Profile 5 takes the libplacebo path unless the test
    # patches ``ffmpeg_has_tonemap_cuda_dovi``, Apple's fails unless it patches
    # ``ffmpeg_has_tonemap_videotoolbox_dovi``, and the once-only INFO line about the NVIDIA path counts as logged.
    # Tests of the probe itself call ``_reset_tonemap_cuda_dovi_cache`` first.
    monkeypatch.setattr(ffmpeg_capabilities, "_TONEMAP_CUDA_DOVI", False)
    monkeypatch.setattr(ffmpeg_capabilities, "_TONEMAP_VIDEOTOOLBOX_DOVI", False)
    monkeypatch.setattr(ffmpeg_capabilities, "_NVIDIA_DV5_PATH_LOGGED", True)

    if request.node.get_closest_marker("real_plex_server") is None and "plex_credentials" not in request.fixturenames:
        mock_server = MagicMock()
        mock_server.library.sections.return_value = []
        monkeypatch.setattr(plex_client, "plex_server", lambda *a, **kw: mock_server)

    if request.node.get_closest_marker("real_gpu_detection") is None:
        # Replace ``detect_all_gpus`` at its source so every lazy import
        # site (``ensure_gpu_cache``, ``gpu_detection_extended`` tests)
        # picks up the stub. Patching the cache isn't enough: module-
        # scoped reset fixtures (``_reset_app_state`` → ``clear_gpu_cache``) wipe the cache before our value can be
        # read, which sends ``ensure_gpu_cache`` back to the real ffmpeg
        # subprocess probes.
        monkeypatch.setattr(detect, "detect_all_gpus", lambda *a, **kw: [])


@pytest.fixture(autouse=True)
def _sync_start_job_async(request, monkeypatch):
    """Run ``start_job_async`` synchronously (no daemon thread) by default.

    Route handlers (``POST /api/jobs``, webhook endpoints, settings resume, …)
    normally spawn a daemon ``run_job`` thread: previews in
    ``web/routes/job_runner``, Intro & Credits in ``markers/job_runner``,
    loudness and voice activity in ``audio_jobs/runner``. That
    thread escapes the test's ``with patch(...)`` scope and keeps running
    after teardown — enumerating the real Plex library (if ``PLEX_URL`` is
    set), probing real GPUs, and flooding stderr with ``I/O operation on
    closed file`` once the per-job loguru handler is removed. On CI the
    surviving threads pile up in a single xdist worker and stall progress
    for ~10 minutes before the last batch drains.

    Replacing ``threading.Thread`` (only inside those three modules)
    with a synchronous shim means ``run_job`` runs to completion *before*
    the route handler returns. Patches on ``run_processing`` /
    ``load_config`` / etc. are still in effect, coverage of ``run_job`` /
    ``worker.py`` is preserved, and no daemon thread survives teardown.

    Tests that need the real thread (one that looks it up by name and waits
    for it, or one that needs the request to return while the job still runs)
    opt out with ``@pytest.mark.real_job_async``.
    """
    if request.node.get_closest_marker("real_job_async"):
        return

    import threading as _real_threading

    from media_preview_generator.audio_jobs import runner as audio_job_runner
    from media_preview_generator.jobs import admission
    from media_preview_generator.markers import job_runner as markers_job_runner
    from media_preview_generator.web.routes import job_runner

    class _SyncThread:
        """Drop-in for ``threading.Thread`` that runs ``target`` inline."""

        def __init__(self, *args, target=None, **kwargs):
            self._target = target
            self._args = kwargs.get("args", ())
            self._kwargs = kwargs.get("kwargs", {})
            self.daemon = kwargs.get("daemon", False)
            self.name = kwargs.get("name", "SyncThread")

        def start(self):
            if self._target is not None:
                self._target(*self._args, **self._kwargs)

        def is_alive(self):
            return False

        def join(self, timeout=None):
            return

    # Shim: only the ``Thread`` attribute is overridden; everything else
    # (Lock, Event, current_thread, …) delegates to the real threading
    # module so worker-pool code keeps working.
    class _ThreadingShim:
        Thread = _SyncThread

        def __getattr__(self, name):
            return getattr(_real_threading, name)

    for module in (job_runner, markers_job_runner, audio_job_runner):
        monkeypatch.setattr(module, "threading", _ThreadingShim())

    # ``start_job_thread`` starts every kind's runner: previews, Intro & Credits, loudness and voice run inline.
    def _start_runner(*args, name="", **kwargs):
        inline = name.startswith(("run_job_previews_", "run_job_intro_credits_", "run_job_loudness_", "run_job_voice_"))
        return (_SyncThread if inline else _real_threading.Thread)(*args, name=name, **kwargs)

    class _AdmissionThreading(_ThreadingShim):
        Thread = staticmethod(_start_runner)

    monkeypatch.setattr(admission, "threading", _AdmissionThreading())


# ---------------------------------------------------------------------------
# Shared helpers for the unified ProcessableItem dispatch path.
#
# Imported by name from this conftest.
# ---------------------------------------------------------------------------


def _pi(key="test_key", title="Test", canonical_path=None, server_id="plex-1"):
    """Build a ``ProcessableItem`` matching what the tests used to assemble as a tuple.

    Guardrail: refuse a Plex item key in the ``/library/metadata/<id>``
    URL form. The bug we shipped silently for days came from production
    code accidentally storing the URL form here, then downstream code
    building ``f"/library/metadata/{item_id}/tree"`` and doubling the
    prefix. Tests that need to exercise the legacy URL-form input path
    (e.g. defensive normalisation tests) must pass it directly to the
    target API, not through this builder. Without this guardrail, the
    ``conftest._pi`` helper made it cheap to author new tests with the wrong shape
    that pass while production silently fails.
    """
    from media_preview_generator.processing.types import ProcessableItem

    if isinstance(key, str) and key.startswith("/library/metadata/"):
        raise ValueError(
            f"_pi(key={key!r}) is the URL form. Production stores "
            "the bare ratingKey here (e.g. '54321'). If you intentionally need "
            "the URL form to test defensive normalisation, build the ProcessableItem "
            "directly with item_id_by_server=... rather than via this helper."
        )
    return ProcessableItem(
        canonical_path=canonical_path or f"/data/{key.replace('/', '_').strip('_') or 'item'}.mkv",
        server_id=server_id,
        item_id_by_server={server_id: key} if key else {},
        title=title,
        library_id="lib-1",
    )


def _ms(status="generated", canonical_path="/data/test.mkv", message=""):
    """Build a ``MultiServerResult`` whose status maps back to a specific ``ProcessingResult``."""
    from media_preview_generator.processing.multi_server import MultiServerResult, MultiServerStatus

    status_map = {
        "generated": MultiServerStatus.PUBLISHED,
        "published": MultiServerStatus.PUBLISHED,
        "skipped_bif_exists": MultiServerStatus.SKIPPED,
        "skipped": MultiServerStatus.SKIPPED,
        "skipped_not_indexed": MultiServerStatus.SKIPPED_NOT_INDEXED,
        "skipped_file_not_found": MultiServerStatus.SKIPPED_FILE_NOT_FOUND,
        "skipped_source_gone": MultiServerStatus.SKIPPED_SOURCE_GONE,
        "no_media_parts": MultiServerStatus.NO_OWNERS,
        "no_owners": MultiServerStatus.NO_OWNERS,
        "failed": MultiServerStatus.FAILED,
    }
    return MultiServerResult(
        canonical_path=canonical_path,
        status=status_map.get(status, MultiServerStatus.PUBLISHED),
        message=message,
    )


# Export helper functions so tests can use them
__all__ = [
    "_ms",
    "_pi",
]


# ---------------------------------------------------------------------------
# VCR / pytest-recording fixtures for vendor-API contract tests.
#
# CI replays the cassettes in ``tests/cassettes/``. Its README.md says why
# they exist, how to record one and which variables each class needs.
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def vcr_config():
    """Default VCR config applied to every ``@pytest.mark.vcr`` test.

    Scrubs every credential-bearing header AND aggressively scrubs
    response bodies (server identifiers, library/item titles) so
    cassettes are safe to commit to a public repo. Replays
    once-recorded interactions; in CI no network calls happen at all
    (record_mode='none' set per-test or via the project's pytest
    invocation).
    """
    return {
        # Scrub vendor auth headers — these MUST never land in committed
        # cassettes. Each vendor uses one of these; we strip them all.
        # Only requests: ``_scrub_response_body`` does an answer's headers.
        "filter_headers": [
            ("X-Plex-Token", "FAKE_PLEX_TOKEN"),
            ("X-Emby-Token", "FAKE_EMBY_TOKEN"),
            ("Authorization", "FAKE_AUTH"),
            ("Cookie", "FAKE_COOKIE"),
        ],
        # Plex passes the token in a query string too. Scrub it.
        "filter_query_parameters": [
            ("X-Plex-Token", "FAKE_PLEX_TOKEN"),
            ("api_key", "FAKE_API_KEY"),
        ],
        # Aggressive request-URI scrubbing — strips LAN IPs and
        # Plex direct cert hostnames (which encode machineIdentifier)
        # so cassettes don't leak network topology.
        "before_record_request": _scrub_request_uri,
        # Aggressive response-body scrubbing — server identifiers,
        # library names, item titles all become FAKE_* before hitting
        # disk.
        "before_record_response": _scrub_response_body,
        # The whole request except host and port: those are the recording
        # server's. The body counts too (vcrpy compares JSON as JSON):
        # Emby and Jellyfin answer 204 to a refresh whose fields they
        # don't know, so only the match shows a renamed field.
        "match_on": ["method", "path", "query", "body"],
        # Don't barf on the unknown 'urllib3' transport plexapi uses.
        "decode_compressed_response": True,
        # NOTE: ``record_mode`` is intentionally NOT set here so the
        # ``--record-mode=once`` CLI flag drives it during recording.
        # Default behaviour without the flag is 'none' (replay-only) —
        # missing cassette → strict failure → exactly the "fail
        # loudly when cassette missing" contract the user asked for.
    }


@pytest.fixture(autouse=True)
def queued_plex_refresh(monkeypatch):
    """Keep daemon notifications inside their dedicated queue tests.

    Pipeline tests can inspect this boundary to verify the exact server,
    path and item hint without letting HTTP outlive fixture teardown.
    """
    from unittest.mock import Mock

    from media_preview_generator.processing import multi_server

    enqueue = Mock(spec=multi_server.enqueue_plex_refresh, return_value=True)
    monkeypatch.setattr(multi_server, "enqueue_plex_refresh", enqueue)
    return enqueue


@pytest.fixture
def make_gate(monkeypatch):
    """Build a ``JobGate`` with a chosen number of start-up slots (the production size is a fixed constant)."""
    from media_preview_generator.web import job_gate

    def build(slots: int = 3, kind_capacity_provider=None):
        monkeypatch.setattr(job_gate, "STARTUP_SLOTS", slots)
        return job_gate.JobGate(kind_capacity_provider)

    return build


@pytest.fixture(autouse=True)
def _no_seek_index_subprocess(monkeypatch):
    """``publish_chapters`` checks the video's seek index in a new Python process (5 s limit); on a test's stand-in
    file the answer is "nothing wrong" anyway. ``tests/test_chapter_recovery.py`` covers the real function, under its
    own name in ``chapter_recovery``."""
    from media_preview_generator.processing import chapters

    monkeypatch.setattr(chapters, "inspect_seek_index", lambda *args, **kwargs: None)


@functools.cache
def _chapter_jpeg(color: str) -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (1280, 720), color).save(buffer, "JPEG")
    return buffer.getvalue()


def write_chapter_image(path, color: str = "red") -> None:
    """Write a 1280x720 JPEG of one colour, the size of a chapter thumbnail."""
    Path(path).write_bytes(_chapter_jpeg(color))


@pytest.fixture(scope="session")
def site(tmp_path_factory: pytest.TempPathFactory, worker_id: str) -> Path:
    """The docs site, built once per test run and shared by every xdist worker (tooling tests of docs/)."""
    from filelock import FileLock

    shared = tmp_path_factory.getbasetemp()
    if worker_id != "master":
        shared = shared.parent  # one folder for every xdist worker, so the site is built once
    out = shared / "docs-site"
    log = shared / "docs-site.log"
    with FileLock(str(shared / "docs-site.lock")):
        if not log.exists():
            result = build_site(out)
            log.write_text(result.stdout + result.stderr, encoding="utf-8")
            if result.returncode != 0:
                pytest.fail(f"jekyll build failed:\n{result.stdout}\n{result.stderr}")
        elif not (out / "index.html").is_file():
            pytest.fail(f"an earlier jekyll build failed; its output is in {log}")
    return out


@pytest.fixture(scope="session")
def build_output(site: Path) -> str:
    return (site.parent / "docs-site.log").read_text(encoding="utf-8")


def tls_error(handshake_message: str, *, verify_message: str | None = None):
    """The ``requests.exceptions.SSLError`` requests raises for a failed TLS handshake, wrapped the way urllib3 wraps
    it. With ``verify_message`` the handshake error is a refused certificate (``ssl.SSLCertVerificationError``)."""
    import ssl

    import requests
    from urllib3.exceptions import MaxRetryError
    from urllib3.exceptions import SSLError as Urllib3SSLError

    if verify_message is None:
        handshake = ssl.SSLError(1, handshake_message)
    else:
        handshake = ssl.SSLCertVerificationError(1, handshake_message)
        handshake.verify_message = verify_message
    return requests.exceptions.SSLError(MaxRetryError(None, "/", reason=Urllib3SSLError(handshake)))


@pytest.fixture
def start_scheduler_manager(tmp_path, monkeypatch):
    """Factory: build and start a ScheduleManager as the global singleton; stops it after the test.

    A factory rather than an instance so a test can patch the clock or timezone first.
    """
    from media_preview_generator.web.scheduler import ScheduleManager

    config_dir = str(tmp_path / "config")
    os.makedirs(config_dir, exist_ok=True)
    started: list = []

    def _start():
        manager = ScheduleManager(config_dir=config_dir, run_job_callback=None)
        # Make this the global singleton so execute_scheduled_job uses it
        monkeypatch.setattr("media_preview_generator.web.scheduler.schedule_manager", manager)
        manager.start()
        started.append(manager)
        return manager

    yield _start

    for manager in started:
        manager.stop()


@pytest.fixture
def scheduler_manager(start_scheduler_manager):
    """Create and start a ScheduleManager, set as global singleton, clean up after."""
    return start_scheduler_manager()
