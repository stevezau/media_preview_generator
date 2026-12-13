"""
Pytest configuration and shared fixtures for test suite.

Provides common test fixtures including mock configs, Plex responses,
temporary directories, and helper functions for mocking FFmpeg and Plex.
"""

import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from tests import module_app
from tests.helpers.vcr_scrub import _scrub_request_uri, _scrub_response_body
from tests.module_app import module_flask_app, shared_flask_app  # noqa: F401

# ---------------------------------------------------------------------------
# tmp_path and pytest's own base temp dir default to /tmp. On this host /tmp is
# ext4 on a loop device (~11.7ms per fsync), and the suite's sqlite-heavy
# fixtures fsync a few thousand times, so /tmp adds minutes of pure disk-sync
# wait. /dev/shm is tmpfs (RAM, no fsync cost). Redirect pytest's temp root
# there when it looks safe: a run writes ~1.3GB, so require some headroom, and
# never override an explicit PYTEST_DEBUG_TEMPROOT (e.g. CI or low-/dev/shm
# hosts opting out). This must run before any tmp_path fixture is created.
# ---------------------------------------------------------------------------
if "PYTEST_DEBUG_TEMPROOT" not in os.environ and os.path.isdir("/dev/shm"):
    _shm_usage = shutil.disk_usage("/dev/shm")
    if _shm_usage.free >= 4 * 1024**3:
        os.environ["PYTEST_DEBUG_TEMPROOT"] = "/dev/shm"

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

    def shared_compile_builder(self: Rule, append_unknown: bool = True):  # noqa: ANN202 - Werkzeug's private signature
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
def _reset_process_state():
    """Forget the process-wide state a test can leave behind, before and after every test.

    - GPU failure streaks: worker tests feed the real tracker, and five unrelated fallback cases could otherwise
      create a notification in a later API test on that worker.
    - The shutdown flag, the frame-cache singleton (its ``base_dir`` lock trips the "already initialised with a
      different base_dir" guard), the Plex and Jellyfin refresh throttles (tests reuse the same folders and URL) and
      the trusted Plex database file and schema checks.
    - The text-detection pool's CPU limit source: a node's credits op sizes the pool by its own tasks, the app's tests
      by the settings. Looked up, not imported: most tests never load text detection.
    """
    from media_preview_generator import plex_client, shutdown
    from media_preview_generator.jobs.gpu_fallback import get_gpu_fallback_tracker
    from media_preview_generator.markers.publishers import plex_db
    from media_preview_generator.servers import jellyfin

    try:
        from media_preview_generator.processing.frame_cache import reset_frame_cache
    except Exception:  # noqa: BLE001 - a broken import must not stop every test
        reset_frame_cache = None

    def reset() -> None:
        get_gpu_fallback_tracker().reset()
        shutdown._shutting_down = False
        if reset_frame_cache is not None:
            reset_frame_cache()
        plex_client._partial_scan_sent_at.clear()
        jellyfin._full_refresh_sent_at.clear()
        plex_db._ready_file_checks.clear()
        plex_db._schema_read_ok_at.clear()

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


def pytest_configure(config: pytest.Config) -> None:
    """Collect each folder of the command line's test paths once (see ``_grouped_by_folder``)."""
    config.args[:] = _grouped_by_folder(list(config.args), config.invocation_params.dir)


# ---------------------------------------------------------------------------
# Session-wide: swap APScheduler's SQLAlchemyJobStore for MemoryJobStore.
#
# ScheduleManager.__init__ instantiates SQLAlchemyJobStore(url=...) which
# creates a sqlite DB per test (hot path in the Flask-app suites that
# re-create the app per test). MemoryJobStore is a drop-in for our tests
# because no test exercises cross-restart jobstore persistence — schedule
# metadata is persisted via schedules.json, not the APScheduler jobstore.
#
# We replace the class reference at import time (before any test runs) so
# the swap is in effect for every subsequent import of web.scheduler.
# A small wrapper absorbs the ``url=...`` kwarg that MemoryJobStore
# doesn't accept.
# ---------------------------------------------------------------------------
try:
    from apscheduler.jobstores.memory import MemoryJobStore as _MemoryJobStore

    import media_preview_generator.web.scheduler as _sched_mod

    class _TestMemoryJobStore(_MemoryJobStore):
        def __init__(self, *args, **kwargs):  # noqa: D401
            super().__init__()

    _sched_mod.SQLAlchemyJobStore = _TestMemoryJobStore
except ImportError:  # pragma: no cover
    pass


def _fail_unmocked_network_fast() -> None:
    """Make an unmocked outbound connection fail instantly instead of stalling.

    Several tests reach vendor code paths (``check_plugin_installed``, ``test_connection``, ``trigger_refresh``) that
    were never stubbed. They still pass, because the app is tolerant of an unreachable server, but each spends ~5 s
    in DNS and connect before giving up, which made them the first to blow the per-test timeout on a busy machine.

    Resolving anything but loopback raises at once, so the same code takes the same branch at the same speed every
    time. Installed once at import, so no test pays for it; a test that patches ``socket.getaddrinfo`` itself gets
    its patch undone back to this guard. Tests that WANT a network call must mock it.
    """
    import socket

    real_getaddrinfo = socket.getaddrinfo
    loopback = {"localhost", "localhost.localdomain", "127.0.0.1", "0.0.0.0", "::1", "", None}

    def guarded_getaddrinfo(host, port, *args, **kwargs):
        if host in loopback:
            return real_getaddrinfo(host, port, *args, **kwargs)
        raise socket.gaierror(socket.EAI_NONAME, f"[test sandbox] refusing to resolve {host!r}")

    socket.getaddrinfo = guarded_getaddrinfo


_fail_unmocked_network_fast()


@pytest.fixture(scope="session", autouse=True)
def _isolate_dotenv_from_tests():
    """Prevent the developer's local ``.env`` from leaking into the test suite.

    Production ``load_config()`` calls ``dotenv.load_dotenv()`` unconditionally,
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
    """
    import media_preview_generator.config as _config_mod
    from media_preview_generator.upgrade import _DEPRECATED_ENV_VARS, _ENV_MIGRATION_MAP

    original_load_dotenv = _config_mod.load_dotenv
    _config_mod.load_dotenv = lambda *a, **kw: None

    keys_to_clean = [env_name for env_name, *_ in _ENV_MIGRATION_MAP] + list(_DEPRECATED_ENV_VARS)
    saved = {k: os.environ.pop(k, None) for k in keys_to_clean}

    try:
        yield
    finally:
        _config_mod.load_dotenv = original_load_dotenv
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v


@pytest.fixture(scope="session", autouse=True)
def _no_real_vulkan_check():
    """The per-GPU Vulkan check runs the Vulkan probe (FFmpeg) and reads /dev/dri; no test wants the host's answer.
    Tests of the check itself call ``check_gpus`` or import ``get_vulkan_checks`` before this patch applies."""
    from media_preview_generator.gpu import vulkan_check
    from media_preview_generator.web.routes import api_vulkan

    def no_checks(gpus, nvidia_diag=None):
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
    path, *, frames: int | None = None, multiplier_ms: int = 10_000, timestamps: list[int] | None = None
) -> str:
    """Write a minimal BIF with one tiny JPEG per index entry.

    Args:
        path: Destination file; parent directories are created.
        frames: Frame count (default: ``len(timestamps)``).
        multiplier_ms: Header interval multiplier in milliseconds.
        timestamps: Index timestamps (default: ``0, 1, 2, ...``).

    Returns:
        The path as a string.
    """
    import struct

    from media_preview_generator.bif_reader import BIF_MAGIC

    if timestamps is None:
        timestamps = list(range(frames or 0))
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
def mock_auth_config(tmp_path, monkeypatch):
    """Point the auth module and settings singleton at ``tmp_path``."""
    monkeypatch.setattr("media_preview_generator.web.auth.AUTH_FILE", str(tmp_path / "auth.json"))
    monkeypatch.setattr("media_preview_generator.web.auth.get_config_dir", lambda: str(tmp_path))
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
def auth_headers():
    """Valid ``X-Auth-Token`` header for the app built on ``mock_auth_config``."""
    from media_preview_generator.web.auth import get_auth_token

    return {"X-Auth-Token": get_auth_token()}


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
def mock_config():
    """Create a mock Config object with sensible defaults."""
    config = MagicMock()
    config.plex_url = "http://localhost:32400"
    config.plex_token = "test_token_12345"
    config.plex_timeout = 60
    config.plex_libraries = []
    config.plex_config_folder = "/config/plex"
    config.plex_local_videos_path_mapping = ""
    config.plex_videos_path_mapping = ""
    config.path_mappings = []
    config.plex_bif_frame_interval = 5
    config.thumbnail_quality = 4
    config.regenerate_thumbnails = False
    config.gpu_threads = 1
    config.cpu_threads = 1
    config.gpu_config = []
    config.tmp_folder = "/tmp/media_preview_generator"
    config.tmp_folder_created_by_us = False
    config.ffmpeg_path = "/usr/bin/ffmpeg"
    config.ffmpeg_threads = 2
    config.tonemap_algorithm = "hable"
    config.routing_rules = {"dolby_vision": False, "hdr": False}  # tests that route files switch rules on
    config.log_level = "INFO"
    config.worker_pool_timeout = 30
    # None so libraries are filtered by plex_libraries (titles), not by ID
    config.plex_library_ids = None
    return config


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
def temp_dir():
    """Create a temporary directory for tests that is cleaned up afterwards."""
    with tempfile.TemporaryDirectory() as tmpdir:
        yield tmpdir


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
    """
    try:
        import media_preview_generator.logging_config as lc_mod
        import media_preview_generator.web.app as app_mod
        from media_preview_generator.nodes import registry as registry_mod
    except ImportError:
        yield
        return
    noop = lambda *a, **kw: None  # noqa: E731
    monkeypatch.setattr(app_mod, "_prewarm_caches", noop)
    monkeypatch.setattr(app_mod, "_start_node_registry", noop)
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
    try:
        from media_preview_generator.jobs.dispatcher import reset_dispatcher
        from media_preview_generator.web.job_gate import reset_job_gate
    except ImportError:
        yield
        return
    reset_dispatcher()
    reset_job_gate()
    yield
    reset_dispatcher()
    reset_job_gate()


@pytest.fixture(autouse=True)
def _close_job_managers(monkeypatch):
    """Close every JobManager a test creates, directly or through ``create_app`` / ``get_job_manager``.

    Each JobManager holds jobs.db open (3 fds with its WAL and shared-memory files) and an hourly retention timer
    whose thread holds the manager, so a test that just drops one leaks both for the rest of the xdist worker's
    run. A few hundred of those pushed a worker past fd 1024, where ``select.select`` raises ValueError.
    """
    try:
        from media_preview_generator.web import jobs as jobs_mod
    except ImportError:
        yield
        return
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
    with jobs_mod._job_lock:
        if any(jobs_mod._job_manager is manager for manager in created):
            jobs_mod._job_manager = None


@pytest.fixture(autouse=True)
def _neutralize_real_world_calls(request, monkeypatch):
    """Stub out the network / hardware calls that ``run_job`` would
    otherwise make on a developer's laptop or on an unsandboxed CI runner.

    With the sync shim below, ``POST /api/jobs`` route handlers run
    ``run_job`` inline. That path calls ``plex_server(config)`` and
    ``_ensure_gpu_cache()`` *before* the mocked ``run_processing``. On a
    developer box with ``PLEX_URL`` set this would connect to the user's
    real Plex library (we observed ``Retrieved 9949 media files from
    library 'Movies'`` in a 34 s test run). On CI it would hang on the
    default ``requests`` timeout until ``pytest-timeout`` killed the
    worker — taking the worker's coverage data with it.

    Tests that want the real call (the vendor-API cassette tests and the
    integration suite) opt out by marking themselves ``real_plex_server`` or
    ``real_gpu_detection``.
    """
    from media_preview_generator.gpu import ffmpeg_capabilities

    # The ``tonemap_cuda`` and ``tonemap_videotoolbox`` probes run FFmpeg; no test wants the host's answer. Every test
    # starts with both "not available", so NVIDIA Dolby Vision Profile 5 takes the libplacebo path unless the test
    # patches ``ffmpeg_has_tonemap_cuda_dovi``, Apple's fails unless it patches ``ffmpeg_has_tonemap_videotoolbox_dovi``,
    # and the once-only INFO line about the NVIDIA path counts as logged. Tests of the probe itself call
    # ``_reset_tonemap_cuda_dovi_cache`` first.
    monkeypatch.setattr(ffmpeg_capabilities, "_TONEMAP_CUDA_DOVI", False)
    monkeypatch.setattr(ffmpeg_capabilities, "_TONEMAP_VIDEOTOOLBOX_DOVI", False)
    monkeypatch.setattr(ffmpeg_capabilities, "_NVIDIA_DV5_PATH_LOGGED", True)

    if request.node.get_closest_marker("real_plex_server") is None:
        try:
            import media_preview_generator.plex_client as pc_mod

            mock_server = MagicMock()
            mock_server.library.sections.return_value = []
            monkeypatch.setattr(pc_mod, "plex_server", lambda *a, **kw: mock_server, raising=True)
        except ImportError:
            pass

    if request.node.get_closest_marker("real_gpu_detection") is None:
        # Replace ``detect_all_gpus`` at its source so every lazy import
        # site (``_ensure_gpu_cache``, ``gpu_detection_extended`` tests)
        # picks up the stub. Patching the cache isn't enough: module-
        # scoped reset fixtures (e.g. ``test_routes.py::_reset_singletons``
        # → ``clear_gpu_cache``) wipe the cache before our value can be
        # read, which sends ``_ensure_gpu_cache`` back to the real ffmpeg
        # subprocess probes.
        try:
            import media_preview_generator.gpu.detect as gd_mod

            monkeypatch.setattr(gd_mod, "detect_all_gpus", lambda *a, **kw: [], raising=True)
        except ImportError:
            pass


@pytest.fixture(autouse=True)
def _sync_start_job_async(request, monkeypatch):
    """Run ``_start_job_async`` synchronously (no daemon thread) by default.

    Route handlers (``POST /api/jobs``, webhook endpoints, settings resume, …)
    normally spawn a daemon ``run_job`` thread via
    ``media_preview_generator.web.routes.job_runner._start_job_async``. That
    thread escapes the test's ``with patch(...)`` scope and keeps running
    after teardown — enumerating the real Plex library (if ``PLEX_URL`` is
    set), probing real GPUs, and flooding stderr with ``I/O operation on
    closed file`` once the per-job loguru handler is removed. On CI the
    surviving threads pile up in a single xdist worker and stall progress
    for ~10 minutes before the last batch drains.

    Replacing ``threading.Thread`` (only inside the ``job_runner`` module)
    with a synchronous shim means ``run_job`` runs to completion *before*
    the route handler returns. Patches on ``run_processing`` /
    ``load_config`` / etc. are still in effect, coverage of ``run_job`` /
    ``worker.py`` is preserved, and no daemon thread survives teardown.

    Tests that genuinely need asynchronous dispatch (e.g.
    ``test_routes.py::TestJobConfigPathMappings`` which asserts that
    ``run_processing`` is invoked on a separate thread within 2 s, or
    ``test_job_dispatcher.py::TestInflightJobGuard`` which spies on
    ``threading.Thread`` directly) opt out with
    ``@pytest.mark.real_job_async``.
    """
    if request.node.get_closest_marker("real_job_async"):
        return
    try:
        import media_preview_generator.web.routes.job_runner as jr_mod
    except ImportError:
        return

    import threading as _real_threading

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

    monkeypatch.setattr(jr_mod, "threading", _ThreadingShim(), raising=True)
    try:
        import media_preview_generator.markers.job_runner as markers_jr
    except ImportError:
        markers_jr = None
    if markers_jr is not None:
        monkeypatch.setattr(markers_jr, "threading", _ThreadingShim(), raising=True)


# ---------------------------------------------------------------------------
# Shared helpers for the unified ProcessableItem dispatch path.
#
# Six test modules historically duplicated the same _pi/_pi_list/
# _pi_list_or_passthrough/_ms helper trio. They now live here and are
# imported by name from this conftest. Keep the signatures stable —
# changing them ripples across the whole worker test surface.
# ---------------------------------------------------------------------------


def _pi(key="test_key", title="Test", media_type=None, canonical_path=None, server_id="plex-1"):
    """Build a ``ProcessableItem`` matching what the tests used to assemble as a tuple.

    ``media_type`` is accepted for backward compat with the legacy 3-tuple
    callsites but is intentionally ignored — :class:`ProcessableItem` has
    no media-type field; vendor processors derive that from the path.

    D31 guardrail: refuse a Plex item key in the ``/library/metadata/<id>``
    URL form. The bug we shipped silently for days came from production
    code accidentally storing the URL form here, then downstream code
    building ``f"/library/metadata/{item_id}/tree"`` and doubling the
    prefix. Tests that need to exercise the legacy URL-form input path
    (e.g. defensive normalisation tests) must pass it directly to the
    target API, not through this builder. Without this guardrail, the
    ``conftest._pi`` helper made it cheap to author new D31-shape tests
    that pass while production silently fails.
    """
    from media_preview_generator.processing.types import ProcessableItem

    del media_type  # see docstring — accepted but unused
    if isinstance(key, str) and key.startswith("/library/metadata/"):
        raise ValueError(
            f"D31 guardrail: _pi(key={key!r}) is the URL form. Production stores "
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


def _pi_list(triples, *, server_id="plex-1"):
    """Bulk version: convert ``[(key, title, media_type?)]`` tuples to ``ProcessableItem`` instances."""
    out = []
    for entry in triples:
        if not entry:
            continue
        key = entry[0]
        title = entry[1] if len(entry) > 1 else "Test"
        # tuple's optional third slot (media_type) is dropped; see _pi docstring.
        out.append(_pi(key, title=title, server_id=server_id))
    return out


def _pi_list_or_passthrough(items):
    """Pass through a list of ``ProcessableItem`` instances untouched, or convert tuples on the fly."""
    from media_preview_generator.processing.types import ProcessableItem

    if not items:
        return []
    if isinstance(items[0], ProcessableItem):
        return items
    return _pi_list(items)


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
    "_pi_list",
    "_pi_list_or_passthrough",
]


# ---------------------------------------------------------------------------
# VCR / pytest-recording fixtures for vendor-API contract tests.
#
# Cassettes live under ``tests/cassettes/<test_module>/<test_name>.yaml`` and
# are committed to the repo so CI replays them without needing live
# Plex/Emby/Jellyfin servers. Re-record by deleting a cassette and running
# the test with ``--record-mode=once`` against a live server; environment
# variables ``PLEX_URL`` / ``PLEX_TOKEN`` / ``EMBY_URL`` / ``EMBY_TOKEN`` /
# ``EMBY_USER_ID`` / ``JELLYFIN_URL`` / ``JELLYFIN_TOKEN`` are consumed by
# the contract-test fixtures only when recording.
#
# Why this exists: the production "Plex 500s when ``type=`` is omitted" bug
# shipped because the unit test mocked ``plex.fetchItems`` and asserted on
# a substring of the URL. Cassettes capture the exact API contract — Plex's
# real response shape, status codes, and parameter requirements — so any
# future change that strays from the recorded shape fails fast.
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
        # ``Private-Network-Access-*`` are added by Emby's CORS handling
        # and embed the server's identifier + container hostname.
        "filter_headers": [
            ("X-Plex-Token", "FAKE_PLEX_TOKEN"),
            ("X-Emby-Token", "FAKE_EMBY_TOKEN"),
            ("Authorization", "FAKE_AUTH"),
            ("Cookie", "FAKE_COOKIE"),
            ("Set-Cookie", "FAKE_SET_COOKIE"),
            ("Private-Network-Access-Id", "FAKE_PNA_ID"),
            ("Private-Network-Access-Name", "FAKE_PNA_NAME"),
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
        # Match on URL shape only (method + path + query) — NOT host or
        # port. Cassettes must be portable across recording environment
        # (Steve's LAN Plex at 172.16.10.240) and CI (no live server),
        # which means matching on the host the request was originally
        # sent to would always fail. The cassette's role is to pin the
        # API contract (path / query / method / response shape), not to
        # tie the test to a specific server instance.
        "match_on": ["method", "path", "query"],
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
