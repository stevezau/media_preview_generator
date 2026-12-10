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


@pytest.fixture(autouse=True)
def _plex_folders_are_linux_plex(monkeypatch):
    """The fixtures build Linux Plex folders, Preferences.xml beside the database. On a Mac, read them as that rather
    than as a Linux Plex shared into macOS, which the publisher refuses (``plex_db._linux_plex_on_a_mac``).
    tests/nodes/test_plex_db_macos.py switches it back on where it tests the Mac's own Plex."""
    if sys.platform == "darwin":
        from media_preview_generator.markers.publishers import plex_db

        monkeypatch.setattr(plex_db, "_PLEX_PREFS_IN_PLIST", False)


@pytest.fixture(autouse=True)
def _profile_5_off_a_mac(monkeypatch):
    """Run the Profile 5 and Vulkan-probe tests as on Linux, also when the suite runs on a Mac. The tests of the Mac
    branches set ``_ON_MACOS`` back to True themselves."""
    if sys.platform == "darwin":
        from media_preview_generator.gpu import vulkan_probe
        from media_preview_generator.processing import generator

        monkeypatch.setattr(generator, "_ON_MACOS", False)
        monkeypatch.setattr(vulkan_probe, "_ON_MACOS", False)


@pytest.fixture(autouse=True)
def _reset_gpu_fallback_history():
    """Keep process-wide GPU failure streaks inside the test that produces them.

    Worker tests feed the real tracker. Without a shared reset, five unrelated
    fallback cases can create a notification in a later API test on that worker.
    """
    from media_preview_generator.jobs.gpu_fallback import get_gpu_fallback_tracker

    get_gpu_fallback_tracker().reset()
    yield
    get_gpu_fallback_tracker().reset()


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


@pytest.fixture(autouse=True)
def _clear_shutdown_flag():
    """The process-wide shutdown flag must never leak from a test that set it into the next one."""
    from media_preview_generator import shutdown

    shutdown._shutting_down = False
    yield
    shutdown._shutting_down = False


@pytest.fixture(autouse=True)
def _fail_unmocked_network_fast(monkeypatch):
    """Make an unmocked outbound connection fail instantly instead of stalling.

    Several tests reach vendor code paths (``check_plugin_installed``,
    ``test_connection``, ``trigger_refresh``) that were never stubbed. They
    still PASS — the app is tolerant of an unreachable server — but each one
    spends ~5s in DNS/connect before giving up. That made a handful of unit
    tests 25-50x slower than the rest of the suite and, more importantly,
    put them first in line to blow the 30s per-test timeout whenever the
    machine was busy, turning them into intermittent CI failures that pass
    on every rerun.

    Resolving anything but loopback now raises immediately, so the same code
    paths take the same branch at the same speed every time. Tests that WANT
    a network call must mock it, which is the rule this project already has.
    """
    import socket

    real_getaddrinfo = socket.getaddrinfo
    loopback = {"localhost", "localhost.localdomain", "127.0.0.1", "0.0.0.0", "::1", "", None}

    def guarded_getaddrinfo(host, port, *args, **kwargs):
        if host in loopback:
            return real_getaddrinfo(host, port, *args, **kwargs)
        raise socket.gaierror(socket.EAI_NONAME, f"[test sandbox] refusing to resolve {host!r}")

    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)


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


@pytest.fixture(autouse=True)
def _reset_frame_cache_between_tests():
    """Drop the frame-cache singleton before AND after every test.

    The cache is a module-level singleton with a ``base_dir`` lock —
    tests that construct it with different ``base_dir`` values (often
    via MagicMock-derived paths) would otherwise trip the
    "already initialised with a different base_dir" guard. Resetting
    keeps tests independent without each one needing to remember to
    do this in setup.
    """
    try:
        from media_preview_generator.processing.frame_cache import reset_frame_cache
    except Exception:
        yield
        return
    reset_frame_cache()
    yield
    reset_frame_cache()


@pytest.fixture(autouse=True)
def _reset_textdet_cpu_limit_source():
    """A node's credits op sizes the process text-detection pool by its own tasks; the app's tests size it by the
    settings. Looked up, not imported: most tests never load text detection (and some put a stand-in there)."""
    yield
    reset = getattr(
        sys.modules.get("media_preview_generator.markers.credits.textdet_helper"), "set_cpu_limit_source", None
    )
    if callable(reset):
        reset(None)


@pytest.fixture(autouse=True)
def _no_real_vulkan_check(monkeypatch):
    """The per-GPU Vulkan check runs the Vulkan probe (FFmpeg) and reads /dev/dri; no test wants the host's answer.
    Tests of the check itself call ``check_gpus`` or import ``get_vulkan_checks`` before this patch applies."""
    from media_preview_generator.gpu import vulkan_check
    from media_preview_generator.web.routes import api_vulkan

    def no_checks(gpus, nvidia_diag=None):
        return [None] * len(gpus)

    monkeypatch.setattr(vulkan_check, "get_vulkan_checks", no_checks)
    monkeypatch.setattr(api_vulkan, "get_vulkan_checks", no_checks)
    yield


@pytest.fixture(autouse=True)
def _no_real_tonemap_cuda_probe(monkeypatch):
    """The ``tonemap_cuda`` and ``tonemap_videotoolbox`` probes run FFmpeg; no test wants the host's answer. Every test
    starts with both answered "not available", so NVIDIA Dolby Vision Profile 5 takes the libplacebo path unless the
    test patches ``ffmpeg_has_tonemap_cuda_dovi``, Apple's fails unless it patches
    ``ffmpeg_has_tonemap_videotoolbox_dovi``, and the once-only INFO line about the NVIDIA path counts as logged. Tests of the
    probe itself call ``_reset_tonemap_cuda_dovi_cache`` first."""
    from media_preview_generator.gpu import ffmpeg_capabilities

    monkeypatch.setattr(ffmpeg_capabilities, "_TONEMAP_CUDA_DOVI", False)
    monkeypatch.setattr(ffmpeg_capabilities, "_TONEMAP_VIDEOTOOLBOX_DOVI", False)
    monkeypatch.setattr(ffmpeg_capabilities, "_NVIDIA_DV5_PATH_LOGGED", True)
    yield


@pytest.fixture(autouse=True)
def _reset_plex_partial_scan_throttle():
    """Forget which Plex folders were just scanned: the throttle is process-wide and tests reuse the same folders."""
    from media_preview_generator import plex_client

    plex_client._partial_scan_sent_at.clear()
    yield


@pytest.fixture(autouse=True)
def _reset_jellyfin_full_refresh_throttle():
    """Forget which Jellyfin servers were just refreshed: the throttle is process-wide and tests reuse one URL."""
    from media_preview_generator.servers import jellyfin

    jellyfin._full_refresh_sent_at.clear()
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
def flask_app(tmp_path, mock_auth_config):
    """Flask app (setup not complete) rooted at ``tmp_path``."""
    from media_preview_generator.web.app import create_app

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
    # None so get_library_sections filters by plex_libraries (titles), not by ID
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


@pytest.fixture
def plex_xml_movie_tree(fixtures_dir):
    """Load movie tree XML fixture."""
    xml_path = fixtures_dir / "plex_responses" / "movie_tree.xml"
    with open(xml_path, encoding="utf-8") as f:
        return f.read()


def create_mock_ffmpeg_process(returncode=0, duration=60.0, create_images=True, output_dir=None):
    """
    Helper function to create a mock FFmpeg process for testing.

    Args:
        returncode: Exit code for the process (0 = success)
        duration: Video duration in seconds for progress simulation
        create_images: Whether to create actual image files in output_dir
        output_dir: Directory to create test images in

    Returns:
        MagicMock: Mocked subprocess.Popen object
    """
    mock_proc = MagicMock()
    mock_proc.returncode = returncode

    # Simulate progress by returning None (running) then returncode (done)
    poll_count = [0]

    def mock_poll():
        poll_count[0] += 1
        if poll_count[0] > 2:  # Return done after 2 polls
            return returncode
        return None

    mock_proc.poll = mock_poll

    # If requested, create test images
    if create_images and output_dir and returncode == 0:
        os.makedirs(output_dir, exist_ok=True)
        # Create some test images
        for i in range(1, 4):
            img_path = os.path.join(output_dir, f"img-{i:06d}.jpg")
            with open(img_path, "wb") as f:
                f.write(b"\xff\xd8\xff")  # Minimal JPEG

    return mock_proc


def create_mock_mediainfo(has_hdr=False, hdr_format_override=None, duration=60.0, transfer_characteristics=None):
    """
    Helper function to create a mock MediaInfo object.

    Args:
        has_hdr: Whether video has HDR format (sets ``"HDR10"`` if True)
        hdr_format_override: Explicit ``hdr_format`` string.  When provided,
            this value is used verbatim and *has_hdr* is ignored.  Useful for
            testing Dolby Vision variants, e.g. ``"Dolby Vision"`` or
            ``"Dolby Vision / SMPTE ST 2086"``.
        duration: Video duration in seconds
        transfer_characteristics: Declared transfer curve, e.g. ``"PQ"``.
            Dolby Vision without a PQ or HLG transfer takes the Profile 5 path.

    Returns:
        MagicMock: Mocked MediaInfo object
    """
    mock_info = MagicMock()

    # Video track
    video_track = MagicMock()
    if hdr_format_override is not None:
        video_track.hdr_format = hdr_format_override
    else:
        video_track.hdr_format = "HDR10" if has_hdr else None
    video_track.transfer_characteristics = transfer_characteristics
    video_track.maximum_content_light_level = None  # MaxCLL — override in tests as needed
    video_track.duration = duration * 1000  # milliseconds
    video_track.width = 1920
    video_track.height = 1080
    video_track.frame_rate = 24.0

    mock_info.video_tracks = [video_track]
    mock_info.audio_tracks = []
    mock_info.general_tracks = []

    return mock_info


@pytest.fixture(autouse=True)
def _neutralize_prewarm_caches(request, monkeypatch):
    """Replace ``_prewarm_caches`` with a no-op for every test by default.

    The real function spawns two daemon threads on every ``create_app()``
    call — benign in production, but a major slowdown in the Flask test
    suites that re-create the app per test. Opt back into the real
    implementation by marking a test ``@pytest.mark.real_prewarm``.
    """
    if request.node.get_closest_marker("real_prewarm"):
        return
    try:
        import media_preview_generator.web.app as app_mod
    except ImportError:
        return
    monkeypatch.setattr(app_mod, "_prewarm_caches", lambda: None)


@pytest.fixture(autouse=True)
def _neutralize_node_registry(monkeypatch):
    """Keep ``create_app()`` from starting the nodes' health loop, and drop the registry singleton after each test.

    The loop is a daemon thread that would outlive the test and read whichever settings manager the next test
    builds. Tests of the registry build their own ``NodeRegistry`` and start it themselves.
    """
    try:
        import media_preview_generator.web.app as app_mod
        from media_preview_generator.nodes import registry as registry_mod
    except ImportError:
        yield
        return
    monkeypatch.setattr(app_mod, "_start_node_registry", lambda: None)
    registry_mod.set_registry(None)
    yield
    registry_mod.set_registry(None)


@pytest.fixture(autouse=True)
def _neutralize_setup_logging(request, monkeypatch):
    """Replace ``setup_logging`` with a no-op for every test by default.

    Every ``create_app()`` call runs ``setup_logging()`` which adds three
    loguru handlers (each with ``enqueue=True``, each spawning a background
    writer thread). In a Flask suite that re-creates the app per test
    this accumulates ~800 handler add/removes and flushes at teardown
    racing with pytest's stdout capture. Tests that specifically verify
    logging behaviour can opt back in with ``@pytest.mark.real_logging``.
    """
    if request.node.get_closest_marker("real_logging"):
        return
    try:
        import media_preview_generator.logging_config as lc_mod
        import media_preview_generator.web.app as app_mod
    except ImportError:
        return
    noop = lambda *a, **kw: None  # noqa: E731
    monkeypatch.setattr(lc_mod, "setup_logging", noop)
    monkeypatch.setattr(app_mod, "setup_logging", noop, raising=False)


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

    Tests that want the real call (GPU detection integration, for
    example) can opt out by marking themselves ``real_gpu_detection`` or
    ``real_plex_server`` — neither marker is wired up yet because no
    existing test needs it.
    """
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
    "create_mock_ffmpeg_process",
    "create_mock_mediainfo",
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


# vcrpy calls ``before_record_request(request)`` and ``before_record_response(response)``
# as two separate hooks — ``Cassette.append`` invokes them back-to-back for the same
# interaction, but ``before_record_response`` only ever receives the response, never the
# request it answers. ``_scrub_response_body`` needs the request PATH to scope certain
# carve-outs (e.g. only treat an ``Items`` array as MediaSegments-shaped when it actually
# came from a ``/MediaSegments`` request, not any Emby/Jellyfin endpoint that happens to
# return sparse dicts). Recording is synchronous and single-interaction-at-a-time within a
# process, so stashing the path here and reading it in ``_scrub_response_body`` right after
# is safe — by the time the next request is scrubbed, this response has already been handled.
_last_recorded_request_path = ""
_last_recorded_request_query = ""


def _scrub_request_uri(request):
    """Replace the recorded URI's host/port/scheme with a fake one.

    Cassettes commit to the repo, so the URI MUST NOT leak:
    - LAN IPs (``172.16.10.210``)
    - Plex direct cert hostnames (``172-16-10-240.262280e6da5f4e50adbc3bffffa82415.plex.direct``)
      — these encode the user's Plex ``machineIdentifier``.
    - Custom port numbers that hint at network topology.
    - The recording user's Emby/Jellyfin id in per-user paths (``/Users/<id>/Items/...``,
      from ``EMBY_USER_ID`` / ``JELLYFIN_USER_ID`` while recording): replaced with
      ``FAKE_USER_ID``, so a test replays them with ``user_id="FAKE_USER_ID"``. vcrpy
      also runs this hook on replay, where those variables aren't set: a test sending
      any other id doesn't match.

    Replaces every recorded request URI with a generic ``http://fake-server``
    prefix, keeping the path + query (which IS the API contract we
    want to pin) intact. vcrpy's ``match_on`` is configured to match
    on path + query only, so the scrubbed URI still replays correctly.
    """
    from urllib.parse import urlparse, urlunparse

    global _last_recorded_request_path, _last_recorded_request_query
    parsed = urlparse(request.uri)
    _last_recorded_request_path = parsed.path
    _last_recorded_request_query = parsed.query
    path = parsed.path
    for variable in ("EMBY_USER_ID", "JELLYFIN_USER_ID"):
        user_id = os.environ.get(variable)
        if user_id and user_id != "FAKE_USER_ID":
            path = path.replace(f"/Users/{user_id}/", "/Users/FAKE_USER_ID/")
    fake = parsed._replace(scheme="http", netloc="fake-server", path=path)
    request.uri = urlunparse(fake)
    return request


def _scrub_response_body(response):
    """Scrub identifying data out of vendor API response bodies.

    Cassettes commit to the repo, so the response body MUST NOT leak:
    - Plex ``machineIdentifier`` (server fingerprint)
    - Plex ``friendlyName`` (server name)
    - Plex ``myPlexUsername`` (the recording account's real plex.tv email)
    - Emby/Jellyfin ``ServerId`` / ``ServerName``
    - Library titles / item titles / file paths from the user's actual
      library

    Replaces all of the above with FAKE_* placeholders. The scrub is
    aggressive — it preserves request/response SHAPE but not the
    user's data — exactly what the cassette is for (contract pinning,
    not data fixture).

    Called by vcrpy's ``before_record_response`` hook at record time.
    Replay reads the already-scrubbed body from disk, so this never
    runs in CI.
    """
    import re

    # Response-header scrub. vcrpy's ``filter_headers`` config applies
    # to REQUEST headers only; we do response headers ourselves.
    # ``Private-Network-Access-Id`` is the Emby ServerId, and
    # ``Private-Network-Access-Name`` is the container hostname.
    headers = response.get("headers") or {}
    for hdr_name, replacement in (
        ("Private-Network-Access-Id", ["FAKE_PNA_ID"]),
        ("Private-Network-Access-Name", ["FAKE_PNA_NAME"]),
    ):
        if hdr_name in headers:
            headers[hdr_name] = replacement

    body = response.get("body", {})
    raw = body.get("string")
    if not raw:
        return response
    if isinstance(raw, bytes):
        try:
            text = raw.decode("utf-8", errors="replace")
        except Exception:
            return response
    else:
        text = str(raw)

    # JSON: Plex `/library/sections` returns
    # ``{"MediaContainer": {"machineIdentifier": "...", "friendlyName": "...", "Directory": [...]}}``;
    # Emby/Jellyfin return ``{"Items": [{"Path": "...", "Name": "..."}]}``.
    substitutions = [
        # Plex
        (r'"machineIdentifier"\s*:\s*"[^"]+"', '"machineIdentifier":"FAKE_PLEX_MID"'),
        (r'"friendlyName"\s*:\s*"[^"]+"', '"friendlyName":"FAKE_PLEX_NAME"'),
        (r'machineIdentifier="[^"]+"', 'machineIdentifier="FAKE_PLEX_MID"'),
        (r'friendlyName="[^"]+"', 'friendlyName="FAKE_PLEX_NAME"'),
        # Plex's ``GET /`` root identity response (every ``plex.query``/``_connect()``
        # call triggers this) carries the recording account's plex.tv email in
        # ``myPlexUsername`` — real PII, not a server fingerprint. XML and JSON forms.
        (r'"myPlexUsername"\s*:\s*"[^"]*"', '"myPlexUsername":"plex-user@example.invalid"'),
        (r'myPlexUsername="[^"]*"', 'myPlexUsername="plex-user@example.invalid"'),
        # Emby / Jellyfin
        (r'"ServerId"\s*:\s*"[^"]+"', '"ServerId":"FAKE_SERVER_ID"'),
        (r'"ServerName"\s*:\s*"[^"]+"', '"ServerName":"FAKE_SERVER_NAME"'),
        # Emby/Jellyfin's ``/System/Info`` response embeds real network
        # topology: the host's WAN IP (``WanAddress``/``RemoteAddresses``),
        # LAN IP (``LocalAddress``/``LocalAddresses``), and — via
        # ``WakeOnLanInfo`` — the NIC's real MAC address. All of these
        # identify the real recording server, same trust level as
        # ``machineIdentifier``/``friendlyName`` above.
        (r'"WanAddress"\s*:\s*"[^"]*"', '"WanAddress":"http://FAKE_WAN_IP:0"'),
        (r'"RemoteAddresses"\s*:\s*\[[^\]]*\]', '"RemoteAddresses":["http://FAKE_WAN_IP:0"]'),
        (r'"LocalAddress"\s*:\s*"[^"]*"', '"LocalAddress":"http://FAKE_LAN_IP:0"'),
        (r'"LocalAddresses"\s*:\s*\[[^\]]*\]', '"LocalAddresses":["http://FAKE_LAN_IP:0"]'),
        (r'"MacAddress"\s*:\s*"[^"]*"', '"MacAddress":"FAKE_MAC_ADDRESS"'),
    ]
    scrubbed = text
    for pattern, replacement in substitutions:
        scrubbed = re.sub(pattern, replacement, scrubbed)

    # JSON Items / Directory array handling — two paths:
    #
    # 1. **Synthetic test-stack data** (every item's Path starts with
    #    ``/em-media/``, ``/jf-media/``, or ``/media/Movies/Test ``).
    #    These are the deterministic fixtures generated by
    #    ``tests/integration/generate_test_media.sh``; they're safe to
    #    commit verbatim. We strip per-item identifying fields
    #    (``ServerId``, ``Etag``) but keep ``Id`` / ``Name`` / ``Path``
    #    intact so HIT cassettes can actually return items the SUT
    #    will match against.
    #
    # 2. **Anything else** (defensive fallback for "developer
    #    accidentally pointed PLEX_URL at their live server"). Collapse
    #    the array entirely — we can't know if the items leak PII
    #    without inspecting every field. Loses HIT recall, but losing
    #    a cassette is much cheaper than leaking a library listing.
    #
    # The recording workflow (``tests/integration/up.sh``) ensures
    # path 1 is the normal case; path 2 is the safety net.
    #
    # ``/media/synth-chapters/`` is the Intro & Credits lab's synthetic show —
    # generated fixtures, same trust level as the other prefixes.
    _SYNTHETIC_PREFIXES = ("/em-media/", "/jf-media/", "/media/Movies/Test ", "/media/synth-chapters/")

    # Jellyfin's core ``/MediaSegments`` items (``ItemId``/``Type``/``StartTicks``/
    # ``EndTicks``, optionally ``Id``) carry no path, title, or other
    # user-identifying field at all — the schema itself has nothing to
    # leak, so these are safe to keep regardless of ``Path``. Without this,
    # every MediaSegments response fails the ``Path``-prefix check above
    # (it has no ``Path`` key) and gets collapsed to ``[]``, destroying the
    # marker cassettes' test data even though nothing PII-bearing was ever
    # in the body.
    #
    # Scoped two ways so this can't widen to cover a real, unrelated Items
    # response: (1) gated on the request actually being ``/MediaSegments``
    # (via ``_last_recorded_request_path`` — vcrpy hands this hook the
    # response only, never the request, see the comment above
    # ``_scrub_request_uri``), and (2) the item must carry every required
    # key, not merely a subset — a sparse real item like ``{"Id":
    # ..., "Type": ...}`` from some other endpoint has the right key
    # NAMES but is missing ``ItemId``/``StartTicks``/``EndTicks`` and so
    # fails this check and falls through to the defensive collapse.
    _REQUIRED_MEDIA_SEGMENT_KEYS = {"ItemId", "Type", "StartTicks", "EndTicks"}
    _ALLOWED_MEDIA_SEGMENT_KEYS = _REQUIRED_MEDIA_SEGMENT_KEYS | {"Id"}

    def _all_media_segments(items):
        if not _last_recorded_request_path.startswith("/MediaSegments"):
            return False
        return all(
            isinstance(it, dict) and _REQUIRED_MEDIA_SEGMENT_KEYS <= it.keys() <= _ALLOWED_MEDIA_SEGMENT_KEYS
            for it in items
        )

    # An ``/Items?Ids=<id>`` lookup (``item_missing`` with an API key) only pins whether the server lists the id.
    # Jellyfin answers it without ``Path``/``MediaSources``, so the synthetic check above can't vouch for the item;
    # rather than collapse the list (which turns "the server has it" into "it's gone" on replay), each item is cut to
    # its opaque ``Id`` and ``Type``, which identify nothing. Scoped to exactly that request: path ``/Items`` and a
    # query of ``Ids`` alone.
    def _id_lookup_items(items):
        from urllib.parse import parse_qs

        if _last_recorded_request_path != "/Items" or set(parse_qs(_last_recorded_request_query)) != {"Ids"}:
            return None
        if not all(isinstance(it, dict) and "Id" in it for it in items):
            return None
        return [{key: it[key] for key in ("Id", "Type") if key in it} for it in items]

    def _synthetic_item(item):
        if not isinstance(item, dict):
            return False
        if item.get("Path"):
            return str(item["Path"]).startswith(_SYNTHETIC_PREFIXES)
        # An Emby item asked for other fields (``Chapters,MediaSources``) comes without its ``Path``: it is known by
        # the files of its versions instead.
        sources = item.get("MediaSources")
        return bool(sources) and all(
            isinstance(src, dict) and str(src.get("Path") or "").startswith(_SYNTHETIC_PREFIXES) for src in sources
        )

    def _all_synthetic(items):
        return all(_synthetic_item(it) for it in items) or _all_media_segments(items)

    def _strip_item_identifiers(items):
        for it in items:
            if not isinstance(it, dict):
                continue
            if "ServerId" in it:
                it["ServerId"] = "FAKE_SERVER_ID"
            if "Etag" in it:
                it["Etag"] = "FAKE_ETAG"

    try:
        import json

        parsed = json.loads(scrubbed)
    except (ValueError, TypeError):
        parsed = None
    if isinstance(parsed, dict):
        # Emby/Jellyfin envelope.
        items = parsed.get("Items")
        if isinstance(items, list) and items:
            if _all_synthetic(items):
                _strip_item_identifiers(items)
            elif (id_only := _id_lookup_items(items)) is not None:
                parsed["Items"] = id_only
            else:
                parsed["Items"] = []
                parsed["TotalRecordCount"] = 0
            scrubbed = json.dumps(parsed)
        # Plex JSON envelope: ``{"MediaContainer": {"size": N, "Metadata": [...]}}``.
        mc = parsed.get("MediaContainer") if isinstance(parsed, dict) else None
        if isinstance(mc, dict):
            metadata = mc.get("Metadata")
            if isinstance(metadata, list) and metadata:
                if _all_synthetic(metadata):
                    _strip_item_identifiers(metadata)
                else:
                    mc["Metadata"] = []
                    mc["size"] = 0
                scrubbed = json.dumps(parsed)
            # Directory array (e.g. /library/sections lists library
            # names + their on-disk locations — strong PII even on
            # the test stack since location strings are ``/media``,
            # which is fine, but tightening up to be explicit).
            directory = mc.get("Directory")
            if isinstance(directory, list) and directory:
                # Always collapse Directory — never has Path-based
                # content that can be identified as synthetic.
                mc["Directory"] = []
                mc["size"] = 0
                scrubbed = json.dumps(parsed)

    # Plex XML responses (plexapi's session uses XML by default for
    # ``plex.query`` / ``plex.fetchItems`` — different from raw
    # requests with Accept: application/json). Scrub user-identifying
    # attributes:
    # - <Directory ...> entries inside <MediaContainer> list each
    #   library by title + uuid + locations. Strip everything except
    #   the structural envelope.
    # - <Location path="/data_16tb/Movies" /> embeds the user's actual
    #   mount paths.
    # - <Video>/<Episode>/<Movie> Metadata children embed every
    #   identifying field (title, summary, file path, IMDB tag).
    #
    # **Synthetic-data carve-out**: when the response references the
    # test-stack's synthetic media (paths starting with
    # ``/em-media/``, ``/jf-media/``, or ``/media/Movies/Test ``), we
    # KEEP the structural attributes that HIT cassettes need
    # (``ratingKey``, ``key``, the ``<Media>``/``<Part>`` children
    # carrying the bundle hash + file path). Otherwise we strip the
    # whole element to the structural envelope. Same defensive shape
    # as the JSON ``_all_synthetic`` carve-out for ``Items`` arrays.
    # Detect synthetic test-stack data by Location/file/path attributes.
    # The integration containers mount media at:
    #   Plex: /media/Movies, /media/TV
    #   Emby: /em-media/Movies, /em-media/TV
    #   Jellyfin: /jf-media/Movies, /jf-media/TV
    # The /library/sections response has only ``<Location path="/media/Movies"/>``
    # (no file= attribute), while item-detail responses have ``<Part file="…">``.
    # Match either to keep the synthetic carve-out applied across all
    # request types in the cassette.
    xml_synthetic = bool(
        re.search(
            r'(?:file|path)="(?:/em-media/|/jf-media/|/media/Movies(?:/|")|/media/TV(?:/|")'
            r'|/media/synth-chapters(?:/|")) ?',
            scrubbed,
        )
    )

    # NOTE: synthetic detection MUST run before any of the scrubs
    # below, because the always-on ``<Location path>`` scrub destroys
    # the very attribute the detector inspects.

    # Always-on scrubs (PII regardless of synthetic context):
    always_on = [
        (r'machineIdentifier="[^"]*"', 'machineIdentifier="FAKE_PLEX_MID"'),
        (r'friendlyName="[^"]*"', 'friendlyName="FAKE_PLEX_NAME"'),
        (r'myPlexUsername="[^"]*"', 'myPlexUsername="plex-user@example.invalid"'),
    ]
    for pattern, replacement in always_on:
        scrubbed = re.sub(pattern, replacement, scrubbed, flags=re.DOTALL)
    # ``<Location>`` scrub: defensive collapse on non-synthetic
    # responses; on synthetic responses keep the structural attribute
    # since paths like ``/media/Movies`` aren't PII.
    if not xml_synthetic:
        scrubbed = re.sub(r"<Location\b[^/]*path=\"[^\"]*\"[^/]*/>", '<Location path="/FAKE" />', scrubbed)

    # Directory scrubbing: structural attrs (``key``, ``type``,
    # ``size``) are needed for plexapi to enumerate sections — so HIT
    # cassettes can call ``plex.library.sections()``. PII attrs
    # (``title``, ``uuid``, ``agent``, ``scanner``, ``language``) get
    # surgical scrubs. Inner ``<Location>`` elements are scrubbed by
    # the always_on rule above.
    #
    # On non-synthetic responses (defensive fallback when someone
    # records against a live server), strip Directory wholesale —
    # title + uuid + scanner combinations can fingerprint a server.
    if xml_synthetic:
        # Only strip ``uuid`` (server-fingerprint) — keep ``title``,
        # ``agent``, ``scanner``, ``language`` because plexapi's
        # MovieSection parser dereferences those (``.lower()`` on
        # ``agent``/``scanner``) and a missing attr blows up
        # ``plex.library.sections()`` with NoneType errors. The
        # test-stack library titles are generic ("Movies", "TV Shows")
        # so they aren't PII; agent/scanner are vendor metadata
        # category strings.
        scrubbed = re.sub(r'(<Directory\b[^>]*?)\s+uuid="[^"]*"', r"\1", scrubbed, flags=re.DOTALL)
    else:
        defensive_dir = [
            (r"<Directory\b[^>]*>.*?</Directory>", '<Directory title="FAKE" />'),
            (r"<Directory\b[^/]*/>", '<Directory title="FAKE" />'),
        ]
        for pattern, replacement in defensive_dir:
            scrubbed = re.sub(pattern, replacement, scrubbed, flags=re.DOTALL)

    if not xml_synthetic:
        # Defensive fallback: response references real (non-test-stack)
        # paths. Strip <Video>/<Episode>/<Movie> child elements
        # wholesale — keep the structural envelope, drop everything
        # else (titles, summaries, file paths, IMDB tags, etc.).
        defensive = [
            (r"<Video\b[^>]*>.*?</Video>", '<Video title="FAKE" />'),
            (r"<Video\b[^/]*/>", '<Video title="FAKE" />'),
            (r"<Episode\b[^>]*>.*?</Episode>", '<Episode title="FAKE" />'),
            (r"<Movie\b[^>]*>.*?</Movie>", '<Movie title="FAKE" />'),
        ]
        for pattern, replacement in defensive:
            scrubbed = re.sub(pattern, replacement, scrubbed, flags=re.DOTALL)
    # Synthetic-path scrub: even when the body is "safe", remove a
    # handful of attributes that aren't relevant to the test-stack
    # contract but accumulate noise (last-viewed timestamps, view
    # counts, audience ratings). Field-level so it doesn't touch
    # ratingKey / key / Media / Part / file.
    else:
        synthetic_attr_scrub = [
            r'\s+lastViewedAt="[^"]*"',
            r'\s+viewCount="[^"]*"',
            r'\s+addedAt="[^"]*"',
            r'\s+updatedAt="[^"]*"',
            r'\s+audienceRating="[^"]*"',
            r'\s+userRating="[^"]*"',
        ]
        for pattern in synthetic_attr_scrub:
            scrubbed = re.sub(pattern, "", scrubbed, flags=re.DOTALL)

    response["body"]["string"] = scrubbed.encode("utf-8") if isinstance(raw, bytes) else scrubbed
    return response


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


@pytest.fixture(autouse=True)
def _fresh_plex_db_trust():
    """Each test starts with no trusted Plex database file or schema check (they are kept per process)."""
    from media_preview_generator.markers.publishers import plex_db

    plex_db._ready_file_checks.clear()
    plex_db._schema_read_ok_at.clear()
    yield
    plex_db._ready_file_checks.clear()
    plex_db._schema_read_ok_at.clear()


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
