"""Shared fixtures for Intro & Credits tests."""

import os
import threading
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.job_kinds import JOB_KIND_INTRO_CREDITS
from media_preview_generator.jobs import group_runtime, lifecycle, preview_run
from media_preview_generator.jobs.dispatcher import reset_dispatcher
from media_preview_generator.marker_types import FileIdentity
from media_preview_generator.markers import job_runner, pipeline_log, pipeline_publish, pipeline_setup, triggers
from media_preview_generator.markers.credits import detector, detector_reads
from media_preview_generator.markers.inspect import clear_capability_cache
from media_preview_generator.markers.sources.ratelimit import reset_limiters
from media_preview_generator.markers.store import MarkerStore, get_marker_store, reset_marker_store
from media_preview_generator.plex_db import locks
from media_preview_generator.plex_db.database import LocalPlexDb
from media_preview_generator.web.job_gate import JobGate
from media_preview_generator.web.jobs import JobManager
from tests.helpers.plex_puts import record_pref_writes
from tests.helpers.retry_slot_fakes import retry_slot_of
from tests.helpers.sign_in import sign_in
from tests.markers.audio.season_helpers import episode_files
from tests.markers.fakes import (
    CREDIT_TEXT_START_S,
    EDITOR_DURATION_MS,
    SettableClock,
    editor_server,
    report_rows,
)
from tests.markers.publisher_contract_helpers import PlexItem


@pytest.fixture(autouse=True)
def _no_background_fingerprint_sweep(monkeypatch):
    """Jobs these tests run start no fingerprint cache sweep thread; the tests of the sweep put it back."""
    from media_preview_generator.markers import job_runner

    monkeypatch.setattr(job_runner, "start_fingerprint_sweep", lambda store, **_kw: False)


@pytest.fixture(autouse=True)
def _fresh_title_cache():
    """Each test starts in a process that has named no film yet (``titles.TITLE_CACHE``)."""
    from media_preview_generator.markers.titles import TITLE_CACHE

    TITLE_CACHE.clear()
    yield
    TITLE_CACHE.clear()


@pytest.fixture(autouse=True)
def _fresh_gpu_decode_checks(monkeypatch):
    """Each test starts with the process's GPU decode checks unrun, on a fake decoder instead of ffmpeg where every
    device decodes like the CPU (the check only logs; it moves nothing). Tests of the check install their own
    (``decode_check._checks``)."""
    from media_preview_generator.markers.credits import decode_check

    def like_the_cpu(ffmpeg, clip, **_kwargs):
        return ((0.0, clip.name),)

    monkeypatch.setattr(decode_check, "_checks", decode_check.DecodeChecks(decode=like_the_cpu))


@pytest.fixture(autouse=True)
def _readable_video_unknown(monkeypatch):
    """A credits tail that gave no frame isn't measured with a real ffprobe (``frames.readable_video_s`` can't tell),
    since faked decodes give no frames for "nothing found". Tests of files cut short install their own answer, and the
    tests of the function itself import it before this runs."""
    from media_preview_generator.markers.credits import frames

    monkeypatch.setattr(frames, "readable_video_s", lambda *args, **kwargs: None)


@pytest.fixture
def env(monkeypatch, tmp_path):
    """A job runner with its job manager, settings, gate, registry, GPUs and dispatcher all mocked."""
    # These unit cases exercise marker lifecycle after capacity admission. Real
    # group waiting/parking is covered by the dedicated dispatcher lifecycle tests.
    monkeypatch.setattr(lifecycle, "wait_for_capacity", MagicMock(return_value=True))
    monkeypatch.setattr(lifecycle, "runtime_capacity", lambda kind: {"open": 1})
    monkeypatch.setattr(group_runtime, "refresh_worker_groups", MagicMock(return_value=False))
    jm = MagicMock(config_dir=str(tmp_path / "job-config"))
    jm.retry_slot = retry_slot_of(jm)
    job = MagicMock(id="j1", kind=JOB_KIND_INTRO_CREDITS, priority=3, paused=False, config={"libraries": []})
    jm.get_job.return_value = job
    jm.is_cancellation_requested.return_value = False
    jm.is_pause_requested.return_value = False
    jm.get_file_results.return_value = []
    jm.get_running_jobs.return_value = []
    monkeypatch.setattr(job_runner, "get_job_manager", lambda: jm)
    monkeypatch.setattr(lifecycle, "get_job_manager", lambda: jm)
    sm = MagicMock(processing_paused=False)
    sm.get.return_value = "INFO"
    monkeypatch.setattr(job_runner, "get_settings_manager", lambda: sm)
    monkeypatch.setattr(lifecycle, "get_settings_manager", lambda: sm)
    gate = MagicMock()
    gate.acquire.return_value = True
    monkeypatch.setattr(job_runner, "get_job_gate", lambda: gate)
    monkeypatch.setattr(lifecycle, "get_job_gate", lambda: gate)
    config = MagicMock(ffmpeg_path="/usr/bin/ffmpeg")
    monkeypatch.setattr(job_runner, "load_config", lambda: config)
    registry = MagicMock()
    monkeypatch.setattr(job_runner, "build_multi_server_registry", lambda: registry)
    gpus = [("nvidia", "/dev/nvidia0", {"workers": 1})]
    for module in (job_runner, preview_run, group_runtime):
        monkeypatch.setattr(module, "build_selected_gpus", lambda settings, **kw: gpus)
    ctx = MagicMock()
    ctx.take_missing.return_value = 0
    monkeypatch.setattr(job_runner, "build_context", MagicMock(return_value=ctx))
    # The real checks start ffmpeg and the text detection helper.
    monkeypatch.setattr(job_runner, "run_detector_checks", MagicMock())
    handlers = MagicMock()
    kind_handlers = MagicMock(return_value=handlers)
    monkeypatch.setattr(job_runner, "kind_handlers", kind_handlers)
    dispatcher = MagicMock()
    dispatcher.worker_pool._policies = {}
    dispatcher.worker_pool._group_refresh_at = 0.0
    tracker = MagicMock(priority=3)
    tracker.done_event = threading.Event()  # a MagicMock's is_set() is truthy and would fake "job finished"
    tracker.wait.return_value = True
    tracker.get_result.return_value = {
        "completed": 1,
        "failed": 0,
        "total": 1,
        "cancelled": False,
        "outcome": {"markers_published": 1},
    }
    dispatcher.submit_items.return_value = tracker
    get_dispatcher = MagicMock(return_value=dispatcher)
    monkeypatch.setattr(job_runner, "get_or_create_dispatcher", get_dispatcher)
    monkeypatch.setattr(job_runner, "time", SimpleNamespace(sleep=MagicMock(side_effect=AssertionError("slept"))))
    monkeypatch.setattr(lifecycle, "time", SimpleNamespace(sleep=MagicMock(side_effect=AssertionError("slept"))))
    return SimpleNamespace(
        jm=jm,
        job=job,
        sm=sm,
        gate=gate,
        config=config,
        registry=registry,
        gpus=gpus,
        ctx=ctx,
        handlers=handlers,
        kind_handlers=kind_handlers,
        dispatcher=dispatcher,
        tracker=tracker,
        get_dispatcher=get_dispatcher,
        build_context=job_runner.build_context,
    )


@pytest.fixture
def follow_ups(env, monkeypatch):
    """A job that can queue retry and verify jobs: the retry settings, the mocked create and start, and the file
    results (``(path, outcome, server rows)``) the pipeline reports while the job runs."""
    settings = {"log_level": "INFO", "webhook_retry_count": 3, "webhook_retry_delay": 30}
    env.sm.get.side_effect = lambda key, default=None: settings.get(key, default)
    create = MagicMock(return_value=MagicMock(id="retry-1", config={}))
    monkeypatch.setattr(triggers, "create_intro_credits_job", create)
    start = MagicMock()
    monkeypatch.setattr(job_runner, "start_intro_credits_job_async", start)
    results: list[tuple] = []
    report_rows(env, monkeypatch, results)
    return SimpleNamespace(settings=settings, create=create, start=start, results=results)


@pytest.fixture
def settings(monkeypatch):
    """The settings job creation reads: a dict the test fills (``media_servers``)."""
    state = {"media_servers": []}
    sm = MagicMock()
    sm.get.side_effect = lambda key, default=None: state.get(key, default)
    monkeypatch.setattr(triggers, "get_settings_manager", lambda: sm)
    return state


@pytest.fixture
def engine(tmp_path, monkeypatch):
    """Real JobManager + JobGate + shared dispatcher (1 CPU worker); settings, config and GPUs stubbed."""
    # JobManager builds the settings singleton from CONFIG_DIR: an empty folder, so the pool gets the default one CPU
    # worker and not the groups an earlier test saved into the shared one.
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path / "settings"))
    reset_dispatcher()
    jm = JobManager(config_dir=str(tmp_path / "config"))
    gate = JobGate()
    settings = {"log_level": "INFO", "webhook_retry_count": 3, "webhook_retry_delay": 30}
    sm = MagicMock(processing_paused=False, gpu_config=[])
    sm.get.side_effect = lambda key, default=None: settings.get(key, default)
    config = SimpleNamespace(cpu_threads=1, gpu_threads=0, scan_workers=4, ffmpeg_path="ffmpeg")
    monkeypatch.setattr(job_runner, "get_job_manager", lambda: jm)
    monkeypatch.setattr(lifecycle, "get_job_manager", lambda: jm)
    monkeypatch.setattr(triggers, "get_job_manager", lambda: jm)
    monkeypatch.setattr("media_preview_generator.web.jobs.get_job_manager", lambda *a, **k: jm)
    monkeypatch.setattr(job_runner, "get_settings_manager", lambda: sm)
    monkeypatch.setattr(lifecycle, "get_settings_manager", lambda: sm)
    monkeypatch.setattr(job_runner, "get_job_gate", lambda: gate)
    monkeypatch.setattr(lifecycle, "get_job_gate", lambda: gate)
    monkeypatch.setattr(job_runner, "load_config", lambda: config)
    monkeypatch.setattr(job_runner, "build_selected_gpus", lambda s, **kw: [])
    yield SimpleNamespace(jm=jm, gate=gate, settings=settings)
    reset_dispatcher()


@pytest.fixture
def show(tmp_path):
    """``show(season, episodes)``: that many episode files of one show on disk, their paths. Adding an episode later
    leaves the ones already there untouched."""

    def make(season_no: int, episodes: int) -> list[str]:
        names = (f"S{season_no:02d}E{e:02d}" for e in range(1, episodes + 1))
        return episode_files(tmp_path, "Show (2020)", *names)

    return make


@pytest.fixture
def find(monkeypatch):
    """The detector's decode + the roll rule, answering CREDIT_TEXT_START_S with no end; tests change ``find.answer`` (a
    start, a
    ``(start, end)`` pair, None or an exception)."""
    calls: list[dict] = []

    def fake(path, **kwargs):
        calls.append({"path": path, **kwargs})
        if isinstance(fake.answer, BaseException):
            raise fake.answer
        if isinstance(fake.answer, detector_reads.CreditsTextResult):
            return fake.answer
        start, end = fake.answer if isinstance(fake.answer, tuple) else (fake.answer, None)
        return detector_reads.CreditsTextResult(start, end, (), (), ())

    fake.answer = CREDIT_TEXT_START_S
    fake.calls = calls
    monkeypatch.setattr(detector, "find_credits", fake)
    monkeypatch.setattr(detector, "get_textdet_pool", MagicMock)
    return fake


@pytest.fixture
def unwritable_config(monkeypatch):
    """The config folder's health check says it can't be written."""
    import media_preview_generator.web.config_health as config_health

    monkeypatch.setattr(
        config_health, "probe_config_health", lambda config_dir: {"writable": False, "detail": "ro", "hint": "fix"}
    )


@pytest.fixture
def every_file_logged(monkeypatch):
    """Log a file that ends with nothing new to send like any other: for tests of a line's wording, which an
    unchanged file would otherwise never write."""
    monkeypatch.setattr(pipeline_log, "_is_unchanged", lambda notes, rows, *, failed: False)


@pytest.fixture
def app(request):
    """A fresh Flask app on an empty config folder: setup complete, a fixed access token, CSRF off.

    A module that sets ``SHARED_FLASK_APP = "signed_in"`` gets the app built once for the module instead
    (``tests/module_app.py``).
    """
    if getattr(request.module, "SHARED_FLASK_APP", False):
        yield request.getfixturevalue("shared_flask_app")
        return
    import json

    from media_preview_generator.web.app import create_app

    tmp_path = request.getfixturevalue("tmp_path")
    monkeypatch = request.getfixturevalue("monkeypatch")
    (tmp_path / "settings.json").write_text(json.dumps({"setup_complete": True}))
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("WEB_AUTH_TOKEN", "test-token-12345678")
    flask_app = create_app(config_dir=str(tmp_path))
    flask_app.config["TESTING"] = True
    flask_app.config["WTF_CSRF_ENABLED"] = False
    yield flask_app


@pytest.fixture
def client(app):
    c = app.test_client()
    sign_in(c)
    return c


def api_headers():
    return {"Authorization": "Bearer test-token-12345678", "Content-Type": "application/json"}


@pytest.fixture
def store(tmp_path):
    s = MarkerStore(str(tmp_path / "markers.db"))
    yield s
    s.close()


@pytest.fixture
def clocked_store(tmp_path):
    """A marker store and the clock it reads, which a test moves by assigning ``.now``."""
    clock = SettableClock(datetime(2026, 9, 13, tzinfo=UTC))
    store = MarkerStore(str(tmp_path / "clocked.db"), clock=clock)
    yield store, clock
    store.close()


@pytest.fixture
def sql_log(monkeypatch):
    """Every statement the Plex publisher runs, with bound values expanded."""
    log: list[str] = []
    original = LocalPlexDb._connect

    def connect(self, *, read_only, **kwargs):
        conn = original(self, read_only=read_only, **kwargs)
        conn.set_trace_callback(log.append)
        return conn

    monkeypatch.setattr(LocalPlexDb, "_connect", connect)
    return log


@pytest.fixture
def plex_holds_the_database(monkeypatch):
    """Stand in for Plex having its DB open, which every write proves before it opens the file. Not autouse."""
    monkeypatch.setattr(locks, "shm_lock_held_elsewhere", lambda _db, **_kw: True)


@pytest.fixture
def seed_servers(app):
    """Save these as the configured media servers."""
    from media_preview_generator.web.settings_manager import get_settings_manager

    def _seed(*servers: dict) -> None:
        get_settings_manager().set("media_servers", list(servers))

    return _seed


@pytest.fixture
def plex_connection(monkeypatch):
    """The Plex connection every ``PlexServer`` the route builds gets: a movie library 1 and a TV library 2."""
    connection = MagicMock()
    connection.put = record_pref_writes(monkeypatch)
    connection.library.sections.return_value = [
        MagicMock(key="1", type="movie", title="Movies"),
        MagicMock(key="2", type="show", title="TV Shows"),
    ]
    with patch("media_preview_generator.servers.plex.PlexServer.connect", return_value=connection):
        yield connection


@pytest.fixture
def configured_servers(seed_servers):
    """The servers the "start a job" requests name; an id that isn't configured is refused."""
    seed_servers({"id": "plex-1", "type": "plex"}, {"id": "jf-1", "type": "jellyfin"})


class _CreatedJob:
    id = "job-123"

    def __init__(self, kwargs):
        self.kwargs = kwargs

    def to_dict(self):
        return {"id": self.id, "kind": "intro_credits", "priority": self.kwargs["priority"]}


@pytest.fixture
def created(monkeypatch):
    """The keyword arguments of every ``triggers.create_intro_credits_job`` call; no real job is created."""
    from media_preview_generator.markers import triggers

    calls = []
    monkeypatch.setattr(triggers, "create_intro_credits_job", lambda **kw: calls.append(kw) or _CreatedJob(kw))
    return calls


@pytest.fixture
def media(tmp_path):
    folder = tmp_path / "media" / "tv" / "Rick and Morty (2013) {tvdb-275274}" / "Season 01"
    folder.mkdir(parents=True)
    f = folder / "Rick and Morty (2013) - S01E01 - Pilot.mkv"
    f.write_bytes(b"x" * 100)
    return str(f)


@pytest.fixture
def ambiguous(tmp_path):
    """A show folder with only a tmdb id and a file without SxxEyy: the path alone reads as a movie."""
    folder = tmp_path / "media" / "tv" / "Some Show (2020) {tmdb-1234}"
    folder.mkdir(parents=True)
    f = folder / "Some Show - Pilot.mkv"
    f.write_bytes(b"x" * 100)
    return str(f)


@pytest.fixture
def media_root(tmp_path):
    """A ``media/tv/Show/S01E01.mkv`` tree, plus a file outside it."""
    root = tmp_path.resolve() / "media"
    (root / "tv" / "Show").mkdir(parents=True)
    (root / "tv" / "Show" / "S01E01.mkv").write_bytes(b"x" * 100)
    (tmp_path / "outside.mkv").write_bytes(b"x")
    return root


@pytest.fixture
def episode(media_root):
    return str(media_root / "tv" / "Show" / "S01E01.mkv")


@pytest.fixture
def servers(app, media_root):
    """Plex, Jellyfin and Emby over ``media/tv``, Intro & Credits on for all three."""
    from media_preview_generator.web.settings_manager import get_settings_manager

    entries = [
        editor_server("plex-1", "plex", media_root),
        editor_server("jf-1", "jellyfin", media_root),
        editor_server("emby-1", "emby", media_root),
    ]
    get_settings_manager().set("media_servers", entries)
    return entries


@pytest.fixture
def known(app, episode):
    """The episode, already in the marker store."""
    st = os.stat(episode)
    return get_marker_store().upsert_file(
        FileIdentity(episode, st.st_size, st.st_mtime_ns),
        duration_ms=EDITOR_DURATION_MS,
        season_key=None,
        is_movie=False,
    )


@pytest.fixture
def published(monkeypatch):
    """Captures every ``publish_now`` call and answers with the rows a test asks for."""

    class Recorder:
        def __init__(self):
            self.calls = []
            self.rows = []

        def __call__(self, path, **kwargs):
            self.calls.append({"path": path, **kwargs})
            return self.rows

    recorder = Recorder()
    monkeypatch.setattr(pipeline_publish, "publish_now", recorder)
    return recorder


def _forget_session_marker_db() -> None:
    """Delete the worker-wide markers.db that tests without their own CONFIG_DIR share.

    A limiter persists a source's daily usage there, so one test's used-up TheIntroDB budget would otherwise seed the
    next test's limiter. Only the session folder made by tests/conftest.py is touched.
    """
    base = os.environ.get("CONFIG_DIR", "")
    if not os.path.basename(base).startswith("mpg-test-config-"):
        return
    for suffix in ("", "-wal", "-shm"):
        try:
            os.unlink(os.path.join(base, "markers.db" + suffix))
        except FileNotFoundError:
            pass


@pytest.fixture(autouse=True)
def _reset_marker_singletons():
    yield
    reset_marker_store()
    _forget_session_marker_db()
    reset_limiters()
    clear_capability_cache()


@pytest.fixture(autouse=True)
def _no_text_detection_check(monkeypatch, request):
    """Jobs these tests build don't start the text detection check (a subprocess); tests of the check itself live in
    tests/markers/credits and patch what they need."""
    if request.node.get_closest_marker("integration"):
        return
    from media_preview_generator.markers.credits.textdet_helper import TextDetState

    monkeypatch.setattr(pipeline_setup, "text_detection_state", lambda: TextDetState.ABSENT)


@pytest.fixture
def plex_item(tmp_path, monkeypatch):
    items = []

    def make(**kwargs) -> PlexItem:
        item = PlexItem(tmp_path, monkeypatch, **kwargs)
        items.append(item)
        return item

    yield make
    for item in items:
        item.store.close()
