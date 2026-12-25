"""
Tests for the Flask application factory (app.py).

Covers: get_cors_origins, _derive_secret, get_or_create_flask_secret,
run_scheduled_job, and create_app configuration.
"""

import json
import os
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from plexapi.exceptions import BadRequest

from media_preview_generator.web import app as _app_module
from media_preview_generator.web.app import (
    TimezoneSettingError,
    _derive_secret,
    _requeue_interrupted_on_startup,
    _resume_interrupted_retry_chains_on_startup,
    create_app,
    get_cors_origins,
    get_or_create_flask_secret,
    run_scheduled_job,
    validate_timezone_setting,
)
from media_preview_generator.web.job_models import Job, JobStatus
from tests.helpers.plex_tv import FakeAccount

_REAL_PREWARM = _app_module._prewarm_caches


@pytest.fixture
def real_prewarm(monkeypatch):
    """Put back the real ``_prewarm_caches`` that conftest replaces with a no-op."""
    monkeypatch.setattr(_app_module, "_prewarm_caches", _REAL_PREWARM)


class TestGetCorsOrigins:
    """Test CORS origin resolution."""

    def test_default_returns_wildcard(self, monkeypatch):
        monkeypatch.delenv("CORS_ORIGINS", raising=False)
        origins, is_default = get_cors_origins()
        assert origins == "*"
        assert is_default is True

    def test_env_override(self, monkeypatch):
        monkeypatch.setenv("CORS_ORIGINS", "http://localhost:3000")
        origins, is_default = get_cors_origins()
        assert origins == ["http://localhost:3000"]
        assert is_default is False

    def test_comma_separated_list_is_split_and_trimmed(self, monkeypatch):
        monkeypatch.setenv("CORS_ORIGINS", "http://192.168.1.10:8080, http://mynas:8080 ,")
        origins, is_default = get_cors_origins()
        assert origins == ["http://192.168.1.10:8080", "http://mynas:8080"]
        assert is_default is False

    def test_explicit_wildcard_stays_a_wildcard(self, monkeypatch):
        monkeypatch.setenv("CORS_ORIGINS", "*")
        origins, is_default = get_cors_origins()
        assert origins == "*"
        assert is_default is False

    def test_wildcard_inside_a_list_allows_every_origin(self, monkeypatch):
        """flask-cors reads "*" in a list as allow-all; Socket.IO only matches it as the bare string."""
        monkeypatch.setenv("CORS_ORIGINS", "*,http://mynas:8080")
        origins, is_default = get_cors_origins()
        assert origins == "*"
        assert is_default is False

    def test_blank_value_falls_back_to_default(self, monkeypatch):
        monkeypatch.setenv("CORS_ORIGINS", " , ")
        origins, is_default = get_cors_origins()
        assert origins == "*"
        assert is_default is True

    def test_socketio_accepts_each_listed_origin(self, monkeypatch):
        """The engine Socket.IO runs on must see each origin, not the joined string (#440)."""
        from engineio.base_server import BaseServer

        monkeypatch.setenv("CORS_ORIGINS", "http://a:8080,http://b:8080")
        origins, _ = get_cors_origins()
        server = BaseServer(cors_allowed_origins=origins)
        assert server._cors_allowed_origins({"HTTP_ORIGIN": "http://b:8080"}) == ["http://a:8080", "http://b:8080"]


class TestDeriveSecret:
    """Test HMAC-based secret derivation."""

    def test_deterministic(self):
        seed = b"fixed-seed-bytes"
        s1 = _derive_secret(seed, "/config")
        s2 = _derive_secret(seed, "/config")
        assert s1 == s2

    def test_different_salt_produces_different_secret(self):
        seed = b"fixed-seed-bytes"
        s1 = _derive_secret(seed, "/config")
        s2 = _derive_secret(seed, "/other")
        assert s1 != s2


class TestGetOrCreateFlaskSecret:
    """Test Flask secret key persistence."""

    def test_env_variable_takes_priority(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FLASK_SECRET_KEY", "env-secret-value")
        secret = get_or_create_flask_secret(str(tmp_path))
        assert secret == "env-secret-value"

    def test_generates_and_persists_seed(self, tmp_path, monkeypatch):
        monkeypatch.delenv("FLASK_SECRET_KEY", raising=False)
        secret1 = get_or_create_flask_secret(str(tmp_path))
        assert isinstance(secret1, str)
        assert len(secret1) > 0
        seed_file = tmp_path / "flask_secret.key"
        assert seed_file.exists()

    def test_reuses_existing_seed(self, tmp_path, monkeypatch):
        monkeypatch.delenv("FLASK_SECRET_KEY", raising=False)
        secret1 = get_or_create_flask_secret(str(tmp_path))
        secret2 = get_or_create_flask_secret(str(tmp_path))
        assert secret1 == secret2

    def test_seed_file_has_restrictive_permissions(self, tmp_path, monkeypatch):
        monkeypatch.delenv("FLASK_SECRET_KEY", raising=False)
        get_or_create_flask_secret(str(tmp_path))
        seed_file = tmp_path / "flask_secret.key"
        mode = seed_file.stat().st_mode & 0o777
        assert mode == 0o600


@pytest.fixture()
def shared_job_manager_dir(tmp_path, monkeypatch):
    """A job manager of the test's own, in a tmp config dir."""
    import media_preview_generator.web.jobs as jobs_mod

    config_dir = str(tmp_path / "jobs")
    os.makedirs(config_dir, exist_ok=True)
    monkeypatch.setenv("CONFIG_DIR", config_dir)
    monkeypatch.setattr(jobs_mod, "job_manager", None)
    jobs_mod.get_job_manager(config_dir=config_dir)
    return config_dir


class TestRunScheduledJob:
    """Test module-level scheduled job callback."""

    def test_a_scheduled_job_that_cannot_start_is_failed(self, shared_job_manager_dir):
        from media_preview_generator.web.job_models import JobStatus
        from media_preview_generator.web.jobs import get_job_manager

        with patch(
            "media_preview_generator.web.routes.start_job_async", side_effect=RuntimeError("can't start new thread")
        ):
            run_scheduled_job(library_name="Movies")

        (job,) = get_job_manager(config_dir=shared_job_manager_dir).get_all_jobs()
        assert job.status == JobStatus.FAILED
        assert "can't start new thread" in job.error

    @patch("media_preview_generator.web.routes.start_job_async")
    def test_creates_and_starts_job(self, mock_start, tmp_path):
        """run_scheduled_job creates a job and calls start_job_async.

        Uses tmp_path (not a hard-coded /tmp/test_scheduled_job) so xdist
        workers don't race on the same dir and clobber each other's
        auth.json / settings.json mid-test.
        """
        from media_preview_generator.web.app import create_app

        config_dir = str(tmp_path / "scheduled_job")
        os.makedirs(config_dir, exist_ok=True)
        auth_file = os.path.join(config_dir, "auth.json")
        with open(auth_file, "w") as f:
            json.dump({"token": "test-token-12345678"}, f)
        settings_file = os.path.join(config_dir, "settings.json")
        with open(settings_file, "w") as f:
            json.dump({"setup_complete": True}, f)

        with patch.dict(
            os.environ,
            {"CONFIG_DIR": config_dir, "WEB_AUTH_TOKEN": "test-token-12345678"},
        ):
            from media_preview_generator.web.jobs import get_job_manager

            app = create_app(config_dir=config_dir)
            with app.app_context():
                run_scheduled_job(library_name="Movies")
                # Pin what the SUT controls: the job_id passed to start_job_async
                # must resolve to a real Job carrying the seeded library_name.
                mock_start.assert_called_once()
                job_id = mock_start.call_args.args[0]
                assert isinstance(job_id, str) and job_id, (
                    f"start_job_async must receive a non-empty job_id; got {job_id!r}"
                )
                job = get_job_manager().get_job(job_id)
                assert job is not None, (
                    f"Job {job_id!r} created by run_scheduled_job is missing from JobManager — "
                    f"the schedule callback returned a job_id that doesn't exist."
                )
                assert job.library_name == "Movies", (
                    f"Schedule with library_name='Movies' must produce a Job carrying "
                    f"library_name='Movies'; got library_name={job.library_name!r}."
                )

    @patch("media_preview_generator.web.routes.start_job_async")
    def test_unpinned_full_scan_stays_normal_even_when_incoming_is_high(self, mock_start, tmp_path):
        """``incoming_job_priority`` must not leak into full-library scans.

        The setting exists to let *new media* overtake a long scan. If the
        scan itself inherited High, both sides would sit on the reserved
        slot and the reservation would buy nobody anything — the feature
        would silently undo itself. High is the shipped default, so this
        is the configuration nearly every install runs.
        """
        from media_preview_generator.web.app import create_app

        config_dir = str(tmp_path / "scheduled_job_priority")
        os.makedirs(config_dir, exist_ok=True)
        with open(os.path.join(config_dir, "auth.json"), "w") as f:
            json.dump({"token": "test-token-12345678"}, f)
        with open(os.path.join(config_dir, "settings.json"), "w") as f:
            json.dump({"setup_complete": True, "incoming_job_priority": 1}, f)

        with patch.dict(
            os.environ,
            {"CONFIG_DIR": config_dir, "WEB_AUTH_TOKEN": "test-token-12345678"},
        ):
            from media_preview_generator.job_kinds import PRIORITY_NORMAL
            from media_preview_generator.web.jobs import get_job_manager

            app = create_app(config_dir=config_dir)
            with app.app_context():
                run_scheduled_job(library_name="Movies")

                job = get_job_manager().get_job(mock_start.call_args.args[0])
                assert job.priority == PRIORITY_NORMAL, (
                    f"An unpinned scheduled full scan must run at Normal even with "
                    f"incoming_job_priority=High; got priority={job.priority}."
                )


def _library_server(server_id: str, library_ids: list[str], server_type: str = "plex") -> dict:
    return {
        "id": server_id,
        "type": server_type,
        "name": f"Server {server_id}",
        "enabled": True,
        "url": f"http://{server_id}:32400",
        "auth": {"token": "tok"},
        "libraries": [{"id": lib, "name": f"Library {lib}", "enabled": True} for lib in library_ids],
    }


class TestScheduledJobServerPin:
    """The pin the scheduler passed is the job's, and the job is saved the way it is started."""

    @pytest.mark.parametrize(
        ("library_ids", "server_id", "pin", "server_name"),
        [
            pytest.param(["1", "2"], None, None, None, id="unpinned"),
            pytest.param([], None, None, None, id="every-library"),
            pytest.param(["1", "2"], "emby-1", "emby-1", "Server emby-1", id="explicit-server"),
            pytest.param(["1", "2"], "gone", "gone", None, id="deleted-server-keeps-its-pin"),
        ],
    )
    def test_pin(self, tmp_path, monkeypatch, library_ids, server_id, pin, server_name):
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.settings_manager import get_settings_manager

        monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
        get_settings_manager(str(tmp_path)).set(
            "media_servers", [_library_server("plex-1", ["1", "2"]), _library_server("emby-1", ["91"], "emby")]
        )
        get_job_manager(config_dir=str(tmp_path))
        one = library_ids[0] if len(library_ids) == 1 else None
        with patch("media_preview_generator.web.routes.start_job_async") as start:
            run_scheduled_job(
                library_id=one,
                config={} if one or not library_ids else {"selected_library_ids": library_ids},
                server_id=server_id,
            )

        job_id, started = start.call_args.args
        job = get_job_manager().get_job(job_id)
        assert started.get("server_id") == pin, "the job runner pins publishing to this key"
        assert (job.server_id, job.server_name) == (pin, server_name)
        scope_key = "selected_library_ids" if len(library_ids) > 1 else "selected_libraries"
        assert started == {scope_key: library_ids, **({"server_id": pin} if pin else {})}
        assert job.config == started, "a resume or a restart replays the saved config"


class TestTimezoneSetting:
    @pytest.mark.parametrize("value", ["Australia/Sydny", "/no/such/zone", "../etc/passwd"])
    def test_a_bad_tz_stops_startup_with_one_line_naming_it(self, tmp_path, monkeypatch, value):
        monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
        monkeypatch.setenv("TZ", value)

        with pytest.raises(TimezoneSettingError) as error:
            create_app(config_dir=str(tmp_path))

        message = str(error.value)
        assert repr(value) in message and "America/New_York" in message and "\n" not in message

    @pytest.mark.parametrize(
        "value", [None, "", "Australia/Sydney", ":/usr/share/zoneinfo/UTC"], ids=["unset", "empty", "name", "file"]
    )
    def test_a_usable_tz_passes(self, monkeypatch, value):
        if value is None:
            monkeypatch.delenv("TZ", raising=False)
        else:
            monkeypatch.setenv("TZ", value)

        validate_timezone_setting()


class TestWsgiModule:
    """Smoke test for wsgi.py module."""

    def test_wsgi_importable(self, tmp_path, monkeypatch):
        """wsgi module IMPORTS cleanly + exports the WSGI app object.

        Importing (not just ``find_spec``) catches a circular import or missing
        dependency before gunicorn startup; ``app`` is the WSGI callable gunicorn loads.

        Environment isolation: ``wsgi.py`` calls ``create_app()`` at
        module load, which writes ``flask_secret.key`` into ``CONFIG_DIR``
        (default ``/config``) AND triggers ``save_auth_config()`` which
        uses the module-level ``auth.AUTH_FILE`` captured at first import
        of ``auth.py``. By the time this test runs, other tests have
        already imported auth, so AUTH_FILE is locked to ``/config/auth.json``.
        On CI runners that path is unwritable → PermissionError.

        Fix: redirect both CONFIG_DIR (env) AND auth.AUTH_FILE (module
        attribute) at tmp_path, then drop any cached wsgi module so the
        re-import sees a writable target.
        """
        import importlib
        import sys

        config_dir = tmp_path / "config"
        config_dir.mkdir()
        monkeypatch.setenv("CONFIG_DIR", str(config_dir))

        # auth.py captures AUTH_FILE at import time from CONFIG_DIR. Since
        # it's almost certainly already imported, the env var alone won't
        # retarget it — we must monkeypatch the attribute directly.
        from media_preview_generator.web import auth as _auth_mod

        monkeypatch.setattr(_auth_mod, "AUTH_FILE", str(config_dir / "auth.json"))

        # Force a fresh import — if a previous test (or our own re-run)
        # left wsgi in sys.modules, ``import_module`` would return the
        # cached module and never re-run create_app() against the override.
        sys.modules.pop("media_preview_generator.web.wsgi", None)

        # Find spec is the cheap pre-check.
        spec = importlib.util.find_spec("media_preview_generator.web.wsgi")
        assert spec is not None

        # Actually import the module — catches circular-import / missing-dep
        # regressions that find_spec alone won't detect.
        wsgi = importlib.import_module("media_preview_generator.web.wsgi")
        assert hasattr(wsgi, "app"), (
            "wsgi module must export `app` — gunicorn loads "
            "`media_preview_generator.web.wsgi:app` per pyproject Dockerfile config"
        )
        # The exported app must be a Flask app (or compatible WSGI callable).
        assert callable(wsgi.app), "wsgi.app must be callable (WSGI contract)"


class TestRequeueInterruptedOnStartup:
    """Startup helper only requeues jobs when the setting is enabled."""

    @patch("media_preview_generator.web.routes.start_job_async")
    @patch("media_preview_generator.web.app.get_job_manager")
    @patch("media_preview_generator.web.settings_manager.get_settings_manager")
    def test_string_false_disables_requeue(self, mock_get_settings_manager, mock_get_job_manager, mock_start_job):
        """String 'false' disables startup requeue the same as a bool false."""
        mock_get_settings_manager.return_value.get.side_effect = lambda key, default=None: {
            "auto_requeue_on_restart": "false",
            "requeue_max_age_minutes": 60,
        }.get(key, default)

        _requeue_interrupted_on_startup("/tmp/config")

        jm = mock_get_job_manager.return_value
        jm.requeue_interrupted_jobs.assert_not_called()
        # Nothing is revived, so jobs left PENDING are settled: Intro & Credits ones would block their schedule,
        # preview ones would be started by the next resume.
        assert [c.args for c in jm.fail_unrevived_interrupted_jobs.call_args_list] == [
            ("intro_credits",),
            ("loudness",),
            ("voice",),
            ("previews",),
        ]
        mock_start_job.assert_not_called()

    @pytest.mark.parametrize("stored", ["on", "ture", None])
    @patch("media_preview_generator.web.routes.start_job_async")
    @patch("media_preview_generator.web.app.get_job_manager")
    @patch("media_preview_generator.web.settings_manager.get_settings_manager")
    def test_on_and_a_typo_keep_requeue_on(self, mock_get_settings_manager, mock_get_job_manager, mock_start, stored):
        """The setting is on by default, so only a clear "off" turns it off."""
        mock_get_settings_manager.return_value.get.side_effect = lambda key, default=None: {
            "auto_requeue_on_restart": stored,
        }.get(key, default)
        mock_get_settings_manager.return_value.processing_paused = False

        _requeue_interrupted_on_startup("/tmp/config")

        mock_get_job_manager.return_value.requeue_interrupted_jobs.assert_called_once()

    @patch("media_preview_generator.web.routes.start_job_async")
    @patch("media_preview_generator.web.app.get_job_manager")
    @patch("media_preview_generator.web.settings_manager.get_settings_manager")
    def test_string_true_requeues_jobs(self, mock_get_settings_manager, mock_get_job_manager, mock_start_job):
        """String 'true' still enables startup requeue for persisted settings."""
        mock_get_settings_manager.return_value.get.side_effect = lambda key, default=None: {
            "auto_requeue_on_restart": "true",
            "requeue_max_age_minutes": "45",
        }.get(key, default)
        mock_get_settings_manager.return_value.processing_paused = False
        requeued_job = Job(id="job-123", config={"foo": "bar"})
        mock_get_job_manager.return_value.requeue_interrupted_jobs.return_value = [requeued_job]

        _requeue_interrupted_on_startup("/tmp/config")

        mock_get_job_manager.return_value.requeue_interrupted_jobs.assert_called_once_with(
            max_age_minutes=45, processing_paused=False
        )
        assert [c.args for c in mock_get_job_manager.return_value.fail_unrevived_interrupted_jobs.call_args_list] == [
            ("intro_credits",),
            ("loudness",),
            ("voice",),
            ("previews",),
        ]
        mock_start_job.assert_called_once_with("job-123", {"foo": "bar"})

    @patch("media_preview_generator.web.routes.start_job_async")
    @patch("media_preview_generator.web.app.get_job_manager")
    @patch("media_preview_generator.web.settings_manager.get_settings_manager")
    def test_processing_paused_survives_startup(self, mock_get_settings_manager, mock_get_job_manager, mock_start_job):
        """An explicit pause outlives a restart: the flag is left set and the
        revived job is still routed through the start path (which holds it
        PENDING while paused — see job_runner), not cleared on boot."""
        sm = mock_get_settings_manager.return_value
        sm.get.side_effect = lambda key, default=None: {
            "auto_requeue_on_restart": True,
            "requeue_max_age_minutes": 720,
        }.get(key, default)
        sm.processing_paused = True

        requeued_job = Job(id="job-456")
        mock_get_job_manager.return_value.requeue_interrupted_jobs.return_value = [requeued_job]

        _requeue_interrupted_on_startup("/tmp/config")

        assert sm.processing_paused is True, "an explicit pause must survive the restart"
        mock_start_job.assert_called_once_with("job-456", {})
        # Older preview jobs are held by the pause too: left PENDING for Resume, not settled.
        jm = mock_get_job_manager.return_value
        assert [c.args for c in jm.fail_unrevived_interrupted_jobs.call_args_list] == [
            ("intro_credits",),
            ("loudness",),
            ("voice",),
        ]

    @pytest.mark.parametrize("auto_requeue", [True, False])
    @patch("media_preview_generator.web.routes.start_job_async")
    @patch("media_preview_generator.web.app.get_job_manager")
    @patch("media_preview_generator.web.settings_manager.get_settings_manager")
    def test_revived_jobs_start_even_when_settling_leftover_intro_credits_jobs_fails(
        self, mock_get_settings_manager, mock_get_job_manager, mock_start_job, auto_requeue
    ):
        # A jobs.db write error while failing the leftovers must not strand the revived (preview) jobs PENDING.
        from loguru import logger

        warnings: list[str] = []
        sink = logger.add(lambda message: warnings.append(str(message)), level="WARNING", format="{message}")
        mock_get_settings_manager.return_value.get.side_effect = lambda key, default=None: {
            "auto_requeue_on_restart": auto_requeue,
            "requeue_max_age_minutes": 720,
        }.get(key, default)
        mock_get_settings_manager.return_value.processing_paused = False
        jm = mock_get_job_manager.return_value
        jm.requeue_interrupted_jobs.return_value = [Job(id="job-123", config={"a": 1})]
        jm.fail_unrevived_interrupted_jobs.side_effect = OSError("disk I/O error")

        try:
            _requeue_interrupted_on_startup("/tmp/config")
        finally:
            logger.remove(sink)

        assert [c.args for c in jm.fail_unrevived_interrupted_jobs.call_args_list] == [
            ("intro_credits",),
            ("loudness",),
            ("voice",),
            ("previews",),
        ]
        if auto_requeue:
            mock_start_job.assert_called_once_with("job-123", {"a": 1})
        else:
            mock_start_job.assert_not_called()
        text = "".join(warnings)
        assert (
            "Couldn't mark the Intro & Credits jobs left over from before the restart as failed (OSError: disk I/O "
            "error). They stay pending until a later restart settles them or you cancel them on the dashboard" in text
        )
        assert "Could not resume jobs" not in text

    @patch("media_preview_generator.web.routes.start_job_async")
    @patch("media_preview_generator.web.app.get_job_manager")
    @patch("media_preview_generator.web.settings_manager.get_settings_manager")
    def test_leftover_intro_credits_jobs_are_settled_when_nothing_is_revived(
        self, mock_get_settings_manager, mock_get_job_manager, mock_start_job
    ):
        mock_get_settings_manager.return_value.get.side_effect = lambda key, default=None: {
            "auto_requeue_on_restart": True,
            "requeue_max_age_minutes": 30,
        }.get(key, default)
        mock_get_settings_manager.return_value.processing_paused = False
        jm = mock_get_job_manager.return_value
        jm.requeue_interrupted_jobs.return_value = []

        _requeue_interrupted_on_startup("/tmp/config")

        jm.requeue_interrupted_jobs.assert_called_once_with(max_age_minutes=30, processing_paused=False)
        assert [c.args for c in jm.fail_unrevived_interrupted_jobs.call_args_list] == [
            ("intro_credits",),
            ("loudness",),
            ("voice",),
            ("previews",),
        ]
        mock_start_job.assert_not_called()

    def test_a_new_job_kind_with_its_own_runner_is_settled_too(self, monkeypatch):
        """Only the kind lists name it: its leftovers are settled, and a failure to do so is logged by its name."""
        from loguru import logger

        monkeypatch.setattr(_app_module, "JOB_KINDS", (*_app_module.JOB_KINDS, "subtitles"))
        monkeypatch.setattr(_app_module, "SELF_PAUSED_KINDS", _app_module.SELF_PAUSED_KINDS | {"subtitles"})
        manager = MagicMock()
        manager.fail_unrevived_interrupted_jobs.side_effect = lambda kind: 1 / (kind != "subtitles")
        monkeypatch.setattr(_app_module, "get_job_manager", lambda: manager)
        warnings: list[str] = []
        sink = logger.add(lambda message: warnings.append(message.record["message"]), level="WARNING")

        try:
            _app_module._fail_unrevived_own_runner_jobs()
        finally:
            logger.remove(sink)

        assert [call.args[0] for call in manager.fail_unrevived_interrupted_jobs.call_args_list] == [
            "intro_credits",
            "loudness",
            "voice",
            "subtitles",
        ]
        assert warnings == [
            "Couldn't mark the subtitles jobs left over from before the restart as failed (ZeroDivisionError: division "
            "by zero). They stay pending; cancel them on the dashboard"
        ]


class TestLeftoverIntroCreditsJobsBeforeSchedulesStart:
    """A schedule tick that fires as the scheduler starts must not see a leftover job from before the restart."""

    def test_tick_fired_during_startup_creates_a_job(self, tmp_path):
        from media_preview_generator.web import scheduler as sched_mod
        from media_preview_generator.web.app import create_app
        from media_preview_generator.web.jobs import JobManager

        config_dir = str(tmp_path / "config")
        os.makedirs(config_dir, exist_ok=True)
        with open(os.path.join(config_dir, "settings.json"), "w") as f:
            json.dump({"setup_complete": True, "auto_requeue_on_restart": False}, f)
        before = JobManager(config_dir=config_dir)
        before.create_job(
            library_name="weekly",
            kind="intro_credits",
            priority=3,
            parent_schedule_id="sched-1",
            config={"kind": "intro_credits", "libraries": [], "file_paths": []},
        )

        created = []
        real_start = sched_mod.ScheduleManager.start

        def start_and_tick(manager):
            real_start(manager)
            # APScheduler can run a missed tick the moment it starts.
            with patch(
                "media_preview_generator.markers.triggers.create_intro_credits_job",
                side_effect=lambda **kw: created.append(kw) or MagicMock(id="new"),
            ):
                sched_mod._start_scheduled_intro_credits_job(manager, "sched-1", [], "TV", None, None)

        with (
            patch.dict(os.environ, {"CONFIG_DIR": config_dir, "WEB_AUTH_TOKEN": "test-token-12345678"}),
            patch.object(sched_mod.ScheduleManager, "start", start_and_tick),
        ):
            create_app(config_dir=config_dir)

        assert len(created) == 1 and created[0]["parent_schedule_id"] == "sched-1"


class TestResumeInterruptedRetryChains:
    """What happens at boot to a retry chain's visible row that was pending or running when the app stopped."""

    @pytest.fixture(autouse=True)
    def _no_swallowed_error(self):
        """The reconciliation logs and swallows any exception, which leaves a chain PENDING: that must not pass."""
        from loguru import logger

        messages: list[str] = []
        sink = logger.add(lambda message: messages.append(message.record["message"]), level="WARNING")
        yield
        logger.remove(sink)
        assert not [m for m in messages if m.startswith("Retry chain reconciliation hit an unexpected error")]

    @pytest.fixture
    def restart(self, tmp_path, monkeypatch):
        """Return ``restart(prepare)``: run ``prepare`` on a JobManager, then load its jobs in a new one."""
        from media_preview_generator.web import jobs as jobs_mod

        opened = []

        def _restart(prepare):
            before = jobs_mod.JobManager(str(tmp_path))
            prepare(before)
            before.close()
            after = jobs_mod.JobManager(str(tmp_path))
            opened.append(after)
            monkeypatch.setattr(jobs_mod, "job_manager", after)
            return after

        yield _restart
        for manager in opened:
            manager.close()

    @staticmethod
    def _chain(manager, started_ago: timedelta = timedelta(0)) -> Job:
        return manager.create_job(
            library_name="Foo",
            config={
                "is_retry_chain": True,
                "last_outcome": "running",
                "retry_attempt": 1,
                "retry_started_at": (datetime.now(UTC) - started_ago).isoformat(),
            },
        )

    @staticmethod
    def _retry_of(manager, parent_id: str) -> Job:
        return manager.create_job(config={"is_retry": True, "parent_job_id": parent_id, "retry_attempt": 1})

    def test_a_chain_with_a_waiting_retry_stays_pending(self, restart):
        made = {}

        def prepare(manager):
            made["chain"] = self._chain(manager)
            self._retry_of(manager, made["chain"].id)

        manager = restart(prepare)
        _resume_interrupted_retry_chains_on_startup()

        chain = manager.get_job(made["chain"].id)
        assert (chain.status, chain.error, chain.completed_at) == (JobStatus.PENDING, None, None)

    def test_a_chain_without_a_retry_of_its_own_is_failed_and_its_log_says_why(self, restart):
        made = {}

        def prepare(manager):
            made["chain"] = self._chain(manager)
            finished = self._retry_of(manager, made["chain"].id)
            manager.start_job(finished.id)
            manager.complete_job(finished.id)
            made["other"] = self._chain(manager)
            self._retry_of(manager, made["other"].id)
            made["scan"] = manager.create_job(library_name="Movies")

        manager = restart(prepare)
        _resume_interrupted_retry_chains_on_startup()

        chain = manager.get_job(made["chain"].id)
        assert chain.status is JobStatus.FAILED and chain.completed_at
        assert "interrupted by restart" in chain.error
        assert any(line.endswith(f"WARNING - {chain.error}") for line in manager.get_logs(chain.id))
        assert manager.get_job(made["other"].id).status is JobStatus.PENDING
        assert manager.get_job(made["scan"].id).status is JobStatus.PENDING

    @pytest.mark.parametrize(("hours", "kept"), [(23, True), (25, False)])
    def test_a_chain_older_than_a_day_is_failed_even_with_a_waiting_retry(self, restart, hours, kept):
        made = {}

        def prepare(manager):
            made["chain"] = self._chain(manager, started_ago=timedelta(hours=hours))
            self._retry_of(manager, made["chain"].id)

        manager = restart(prepare)
        _resume_interrupted_retry_chains_on_startup()

        chain = manager.get_job(made["chain"].id)
        if kept:
            assert (chain.status, chain.error) == (JobStatus.PENDING, None)
        else:
            assert chain.status is JobStatus.FAILED
            assert "24h" in chain.error

    def test_a_running_retry_is_requeued_before_its_chain_is_judged(self, tmp_path, monkeypatch):
        """The retry loads as failed; judged before the requeue puts it back, its chain would be failed too."""
        from media_preview_generator.web.app import create_app
        from media_preview_generator.web.jobs import JobManager, get_job_manager

        (tmp_path / "settings.json").write_text(json.dumps({"setup_complete": True}))
        monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
        monkeypatch.setenv("WEB_AUTH_TOKEN", "test-token-12345678")
        before = JobManager(str(tmp_path))
        chain = self._chain(before)
        retry = self._retry_of(before, chain.id)
        before.start_job(retry.id)
        before.close()

        with patch("media_preview_generator.web.routes.start_job_async"):
            create_app(config_dir=str(tmp_path))

        manager = get_job_manager()
        assert manager.get_job(retry.id).status is JobStatus.PENDING
        assert manager.get_job(chain.id).status is JobStatus.PENDING
        assert manager.get_job(chain.id).error is None


class TestPrewarmCaches:
    """Test background cache pre-warming at startup.

    The boundaries (Vulkan probe, GPU detection, GitHub HTTP) are mocked and must be hit when create_app runs;
    mocking ``_prewarm_caches`` itself would prove nothing.
    """

    @pytest.mark.usefixtures("real_prewarm")
    def test_create_app_triggers_real_prewarm(self, tmp_path):
        """create_app must run prewarm such that the GPU + version helpers fire.

        Mocks at system boundaries (vulkan probe, GPU detection function,
        version helper) so we verify the actual prewarm code path executed,
        not just that we patched a function and called it.
        """
        import json
        import os
        import threading

        from media_preview_generator.upgrade import CURRENT_SCHEMA_VERSION
        from media_preview_generator.web.app import create_app

        config_dir = str(tmp_path / "prewarm_real")
        os.makedirs(config_dir, exist_ok=True)
        auth_file = os.path.join(config_dir, "auth.json")
        with open(auth_file, "w") as f:
            json.dump({"token": "test-token-12345678"}, f)
        settings_file = os.path.join(config_dir, "settings.json")
        with open(settings_file, "w") as f:
            # Already current, so no migration step detects GPUs and the one call counted is prewarm's.
            json.dump({"setup_complete": True, "_schema_version": CURRENT_SCHEMA_VERSION}, f)

        with (
            patch.dict(
                os.environ,
                {"CONFIG_DIR": config_dir, "WEB_AUTH_TOKEN": "test-token-12345678"},
            ),
            patch(
                "media_preview_generator.gpu.vulkan_probe.get_vulkan_device_info",
                return_value=None,
            ) as mock_vulkan,
            patch(
                "media_preview_generator.web.routes.api_system.read_version_info",
                return_value={"current_version": "1.0.0"},
            ) as mock_version,
            patch(
                "media_preview_generator.web.routes._helpers.ensure_gpu_cache",
            ) as mock_gpu,
        ):
            create_app(config_dir=config_dir)
            # Wait for the daemon threads spawned by _prewarm_caches.
            for t in threading.enumerate():
                if t.name in ("prewarm-gpu", "prewarm-version"):
                    t.join(timeout=5)

            # Vulkan runs synchronously inline; GPU + version run in threads.
            mock_vulkan.assert_called_once()
            mock_gpu.assert_called_once()
            mock_version.assert_called_once()

    @pytest.mark.usefixtures("real_prewarm")
    @patch(
        "media_preview_generator.gpu.ffmpeg_capabilities.ffmpeg_has_tonemap_cuda_dovi",
        side_effect=RuntimeError("ffmpeg broke"),
    )
    @patch(
        "media_preview_generator.gpu.vulkan_probe.get_vulkan_device_info",
        return_value=None,
    )
    @patch(
        "media_preview_generator.web.routes.api_system.read_version_info",
        return_value={"current_version": "1.0.0"},
    )
    @patch("media_preview_generator.web.routes._helpers.ensure_gpu_cache")
    def test_a_failing_tonemap_cuda_probe_still_warms_the_other_caches(
        self, mock_gpu, mock_version, mock_vulkan, mock_tonemap_cuda
    ):
        """A tonemap_cuda probe that raises is logged at DEBUG and the GPU and version caches still warm."""
        import threading

        from loguru import logger

        from media_preview_generator.web.app import _prewarm_caches

        messages: list[str] = []
        sink = logger.add(lambda m: messages.append(m.record["message"]), level="DEBUG")
        try:
            _prewarm_caches()
            for t in threading.enumerate():
                if t.name in ("prewarm-gpu", "prewarm-version"):
                    t.join(timeout=5)
        finally:
            logger.remove(sink)

        mock_tonemap_cuda.assert_called_once()
        assert "tonemap_cuda probe pre-warm failed (non-fatal): ffmpeg broke" in messages
        mock_gpu.assert_called_once()
        mock_version.assert_called_once()


class TestNoAutomaticMarkerJobsOnStart:
    def test_start_does_not_arm_a_timer_or_create_an_upgrade_or_recheck_job(self, tmp_path):
        import media_preview_generator.web.app as app_mod
        from media_preview_generator.markers import triggers
        from media_preview_generator.markers.decide import DecisionStatus, TypeDecision
        from media_preview_generator.markers.models import FileIdentity, Marker, MarkerType, Source
        from media_preview_generator.markers.store import MarkerStore
        from media_preview_generator.web.settings_manager import get_settings_manager

        config_dir = str(tmp_path)
        get_settings_manager(config_dir).apply_changes(
            updates={
                "media_servers": [{"id": "jf-1", "type": "jellyfin", "markers": {"enabled": True}}],
            }
        )
        store = MarkerStore(str(tmp_path / "markers.db"))
        media = tmp_path / "episode.mkv"
        media.write_bytes(b"x")
        rec = store.upsert_file(
            FileIdentity(str(media), 1, 1), duration_ms=1_000_000, season_key=str(tmp_path), is_movie=False
        )
        store.replace_evidence(rec.id, Source.SEASON_AUDIO, [], version=0)
        store.save_decisions(
            rec.id,
            {
                MarkerType.INTRO: TypeDecision(
                    MarkerType.INTRO,
                    DecisionStatus.DECIDED,
                    markers=(Marker(MarkerType.INTRO, 10_000, 40_000, ("season_audio",)),),
                    proposed=None,
                    reason="old rules",
                )
            },
            settings_fingerprint="old",
        )
        assert [m.decided_by for m in store.get_markers(rec.id)[MarkerType.INTRO]] == [("season_audio",)]
        with (
            patch.dict(os.environ, {"CONFIG_DIR": config_dir, "WEB_AUTH_TOKEN": "test-token-12345678"}),
            patch("threading.Timer") as timer,
            patch.object(triggers, "create_intro_credits_job") as create,
        ):
            app_mod.create_app(config_dir=config_dir)
        store.close()
        for timer_call in timer.call_args_list:
            callback = timer_call.args[1] if len(timer_call.args) > 1 else timer_call.kwargs["function"]
            assert not callback.__module__.startswith("media_preview_generator.markers")
        create.assert_not_called()


class TestPlexWebhooksMoveToTheSecret:
    """A Plex webhook registered by an earlier version carries the access token at plex.tv."""

    URL = "https://previews.example.test/api/webhooks/server/plex-1"

    @pytest.fixture
    def settings(self, tmp_path):
        from media_preview_generator.web.settings_manager import SettingsManager

        manager = SettingsManager(str(tmp_path))
        manager.set(
            "media_servers",
            [
                {
                    "id": "plex-1",
                    "type": "plex",
                    "name": "Plex",
                    "auth": {"token": "plex-token"},
                    "output": {"webhook_public_url": self.URL},
                }
            ],
        )
        with patch("media_preview_generator.web.settings_manager.get_settings_manager", return_value=manager):
            yield manager

    @staticmethod
    def _check(settings, *, listed=(), error=None):
        """One round against a fake plex.tv account that lists ``listed``."""
        account = FakeAccount()
        account.urls = list(listed)
        if error:
            account.errors["webhooks"] = error
        with patch("media_preview_generator.web.plex_webhook_registration._account", return_value=account):
            done = _app_module._plex_webhooks_use_the_secret(settings)
        return done, account

    def test_a_webhook_with_the_access_token_is_given_a_new_secret(self, settings):
        done, account = self._check(settings, listed=[f"{self.URL}?token=the-access-token"])

        secret = settings.get("webhook_secret")
        assert secret
        assert account.urls == [f"{self.URL}?token={secret}"]
        assert done is False, "the next round has to see it on plex.tv"

    def test_a_webhook_with_the_secret_is_left_alone(self, settings):
        settings.set("webhook_secret", "the-secret")

        done, account = self._check(settings, listed=[f"{self.URL}?token=the-secret"])

        assert done is True
        assert account.added == []

    def test_a_secret_saved_as_a_number_is_compared_as_text(self, settings):
        settings.set("webhook_secret", 12345)

        done, account = self._check(settings, listed=[f"{self.URL}?token=12345"])

        assert done is True

    def test_a_webhook_plex_no_longer_lists_is_not_brought_back(self, settings):
        done, account = self._check(settings, listed=["https://elsewhere.example.test/hook?token=x"])

        assert done is True
        assert account.added == []
        assert not settings.get("webhook_secret")

    @pytest.mark.parametrize(
        ("reason", "done"),
        [("network_error", False), ("unknown", False), ("unauthorized", True), ("plex_pass_required", True)],
    )
    def test_only_an_answer_that_may_change_is_asked_for_again(self, settings, reason, done):
        from media_preview_generator.web.plex_webhook_registration import PlexWebhookError

        with patch(
            "media_preview_generator.web.plex_webhook_registration.list_webhooks",
            side_effect=PlexWebhookError("no", reason=reason),
        ):
            answered, account = self._check(settings)

        assert answered is done
        assert account.added == []

    HOST = "https://previews.example.test"
    INCOMING = f"{HOST}/api/webhooks/incoming"
    OLD_PLEX = f"{HOST}/api/webhooks/plex"

    @staticmethod
    def _start(settings, account):
        """Run the rounds of one start against a fake plex.tv account, up to the one that stops."""
        attempted: set[str] = set()
        with patch("plexapi.myplex.MyPlexAccount", return_value=account):
            for _ in range(5):
                if _app_module._plex_webhooks_use_the_secret(settings, attempted):
                    return
        pytest.fail(f"still trying after 5 rounds: {account.urls}")

    @staticmethod
    def _account(*urls):
        account = FakeAccount()
        account.urls = list(urls)
        return account

    def test_a_separate_incoming_entry_keeps_its_own_address(self, settings):
        settings.set("webhook_secret", "the-secret")
        account = self._account(f"{self.URL}?token=access", f"{self.INCOMING}?token=access")

        self._start(settings, account)

        assert sorted(account.urls) == [f"{self.INCOMING}?token=the-secret", f"{self.URL}?token=the-secret"]

    @pytest.mark.parametrize("stored", [URL, "https://previews.example.test/api/webhooks/incoming"])
    def test_an_incoming_entry_alone_registers_nothing_else(self, settings, stored):
        """Also the state after "Remove from Plex", with a webhook the user added by hand."""
        entry = settings.get("media_servers")[0]
        settings.set("media_servers", [{**entry, "output": {"webhook_public_url": stored}}])
        settings.set("webhook_secret", "the-secret")
        account = self._account(f"{self.INCOMING}?token=access&delay=30")

        self._start(settings, account)

        assert account.urls == [f"{self.INCOMING}?token=the-secret&delay=30"]

    def test_an_incoming_entry_with_the_secret_is_left_alone(self, settings):
        settings.set("webhook_secret", "the-secret")
        account = self._account(f"{self.INCOMING}?token=the-secret&delay=30")

        self._start(settings, account)

        assert account.added == []
        assert account.urls == [f"{self.INCOMING}?token=the-secret&delay=30"]

    @pytest.mark.parametrize(
        ("stored", "path"),
        [(INCOMING, "plex"), (URL, "plex"), (INCOMING, "server/plex-1")],
        ids=["upgraded-from-3x", "old-entry-beside-a-server-address", "server-entry-beside-incoming"],
    )
    def test_only_the_token_of_an_entry_changes_at_start_up(self, settings, stored, path):
        entry = settings.get("media_servers")[0]
        settings.set("media_servers", [{**entry, "output": {"webhook_public_url": stored}}])
        settings.set("webhook_secret", "the-secret")
        account = self._account(f"{self.HOST}/api/webhooks/{path}?token=access&delay=30")

        self._start(settings, account)

        assert account.urls == [f"{self.HOST}/api/webhooks/{path}?token=the-secret&delay=30"]
        assert settings.get("media_servers")[0]["output"]["webhook_public_url"] == stored

    @pytest.mark.parametrize("path", ["server/plex-1", "incoming"])
    def test_a_delete_plex_tv_keeps_refusing_is_tried_once_a_start(self, settings, path):
        settings.set("webhook_secret", "the-secret")
        old = f"{self.HOST}/api/webhooks/{path}?token=access"
        account = self._account(old)
        account.errors["delete"] = BadRequest("(503) service_unavailable; u")
        deletes = []
        delete = account.deleteWebhook
        account.deleteWebhook = lambda url: (deletes.append(url), delete(url))

        self._start(settings, account)
        assert (len(account.added), deletes) == (1, [old])

        self._start(settings, account)
        assert (len(account.added), deletes) == (1, [old, old])
