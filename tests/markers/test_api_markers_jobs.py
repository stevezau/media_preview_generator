"""POST /api/markers/jobs and /api/markers/reconcile — start Intro & Credits jobs from the UI or the API."""

from types import SimpleNamespace

import pytest

from tests.markers.conftest import api_headers as _api_headers
from tests.sign_in import sign_in

SHARED_FLASK_APP = "signed_in"


@pytest.fixture(autouse=True)
def configured_servers(app):
    """The servers the requests name; an id that isn't configured is refused."""
    from media_preview_generator.web.settings_manager import get_settings_manager

    get_settings_manager().set("media_servers", [{"id": "plex-1", "type": "plex"}, {"id": "jf-1", "type": "jellyfin"}])


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            {"libraries": [{"server_id": "plex-1", "library_id": "1"}]},
            {
                "library_name": "Intro & Credits: 1 library",
                "priority": 3,
                "source": "manual",
                "libraries": [{"server_id": "plex-1", "library_id": "1"}],
                "file_paths": [],
                "force": False,
                "redo_older": False,
                "scan_filters": {},
            },
        ),
        (
            {
                "libraries": [{"server_id": "plex-1", "library_id": 1}, {"server_id": "jf-1", "library_id": "abc"}],
                "priority": 2,
                "force": True,
                "redo_older": False,
                "scan_filters": {},
                "library_name": "TV everywhere",
            },
            {
                "library_name": "TV everywhere",
                "priority": 2,
                "source": "manual",
                "libraries": [{"server_id": "plex-1", "library_id": "1"}, {"server_id": "jf-1", "library_id": "abc"}],
                "file_paths": [],
                "force": True,
                "redo_older": False,
                "scan_filters": {},
            },
        ),
        (
            {},  # every library on servers with Intro & Credits on
            {
                "library_name": "Intro & Credits: all libraries",
                "priority": 3,
                "source": "manual",
                "libraries": [],
                "file_paths": [],
                "force": False,
                "redo_older": False,
                "scan_filters": {},
            },
        ),
        (
            {"libraries": [], "priority": "LOW", "force": "false"},
            {
                "library_name": "Intro & Credits: all libraries",
                "priority": 3,
                "source": "manual",
                "libraries": [],
                "file_paths": [],
                "force": False,
                "redo_older": False,
                "scan_filters": {},
            },
        ),
    ],
)
def test_create_marker_job_for_libraries(client, created, body, expected):
    resp = client.post("/api/markers/jobs", json=body, headers=_api_headers())
    assert resp.status_code == 201, resp.get_json()
    assert created == [expected]
    assert resp.get_json() == {"id": "job-123", "kind": "intro_credits", "priority": expected["priority"]}


@pytest.mark.parametrize(("priority", "expected"), [(1, 1), (3, 3), ("high", 1), ("normal", 2), (None, 3)])
def test_create_marker_job_for_files(client, created, media, priority, expected):
    episode = media / "tv" / "a.mkv"
    body = {"file_paths": [f"  {episode}  ", str(media / "tv")], "force": True}
    if priority is not None:
        body["priority"] = priority
    resp = client.post("/api/markers/jobs", json=body, headers=_api_headers())
    assert resp.status_code == 201, resp.get_json()
    assert created == [
        {
            "library_name": "Intro & Credits: 2 files",
            "priority": expected,
            "source": "manual",
            "libraries": [],
            "file_paths": [str(episode), str(media / "tv")],
            "force": True,
            "redo_older": False,
            "scan_filters": {},
        }
    ]


@pytest.mark.parametrize(
    "body",
    [
        {"libraries": [{"library_id": "1"}]},
        {"libraries": [{"server_id": "plex-1"}]},
        {"libraries": [{"server_id": "", "library_id": "1"}]},
        {"libraries": ["1"]},
        {"libraries": "1"},
        {"file_paths": "x"},
        {"file_paths": ["  "]},
        {"file_paths": [7]},
        {"libraries": [{"server_id": "a", "library_id": "1"}], "file_paths": ["/x"]},
        {"priority": "urgent"},
        {"priority": 0},
        {"priority": True},
        {"priority": "1"},
        {"library_name": 5},
        {"file_paths": ["/media/a\x00.mkv"]},
    ],
)
def test_create_marker_job_rejects_bad_bodies(client, created, body):
    resp = client.post("/api/markers/jobs", json=body, headers=_api_headers())
    assert resp.status_code == 400, resp.get_json()
    assert resp.get_json()["error"]
    assert created == []


@pytest.mark.parametrize(
    ("data", "content_type"),
    [
        ('{"libraries": [{"server_id": "plex-1", "library_id": "1"}]}', None),  # curl -d without a JSON type
        ('{"libraries": [],}', "application/json"),  # trailing comma
        ("libraries=1", "application/x-www-form-urlencoded"),
    ],
)
def test_body_that_is_not_json_is_rejected_instead_of_starting_every_library(client, created, data, content_type):
    headers = {"Authorization": _api_headers()["Authorization"]}
    if content_type:
        headers["Content-Type"] = content_type
    resp = client.post("/api/markers/jobs", data=data, headers=headers)
    assert resp.status_code == 400
    assert resp.get_json() == {"error": "The request body must be JSON"}
    assert created == []


@pytest.mark.parametrize("content_type", [None, "application/json"])
def test_empty_body_means_every_library(client, created, content_type):
    headers = {"Authorization": _api_headers()["Authorization"]}
    if content_type:
        headers["Content-Type"] = content_type
    resp = client.post("/api/markers/jobs", data="", headers=headers)
    assert resp.status_code == 201
    assert created[0]["libraries"] == [] and created[0]["library_name"] == "Intro & Credits: all libraries"


def test_non_object_body_is_rejected(client, created):
    resp = client.post("/api/markers/jobs", data="[1, 2]", headers=_api_headers())
    assert resp.status_code == 400
    assert created == []


def test_file_outside_the_media_root_is_rejected(client, created, media, monkeypatch):
    from media_preview_generator.web.routes import api_markers

    monkeypatch.setattr(api_markers, "MEDIA_ROOT", str(media))
    resp = client.post(
        "/api/markers/jobs", json={"file_paths": [str(media / ".." / "secrets.mkv")]}, headers=_api_headers()
    )
    assert resp.status_code == 400
    assert "outside" in resp.get_json()["error"]
    assert created == []


def test_file_inside_the_media_root_is_accepted(client, created, media, monkeypatch):
    from media_preview_generator.web.routes import api_markers

    monkeypatch.setattr(api_markers, "MEDIA_ROOT", str(media))
    resp = client.post("/api/markers/jobs", json={"file_paths": [str(media / "tv" / "a.mkv")]}, headers=_api_headers())
    assert resp.status_code == 201
    assert created[0]["file_paths"] == [str(media / "tv" / "a.mkv")]
    assert created[0]["library_name"] == "Intro & Credits: 1 file"


@pytest.mark.parametrize("url", ["/api/markers/jobs", "/api/markers/reconcile", "/api/markers/item/redetect"])
@pytest.mark.parametrize(
    ("auth", "csrf_refused"),
    [
        ("api_token", False),  # a script: the token header is its proof, no CSRF token needed
        ("session", True),  # a browser session without the page's token: refused before the route runs
    ],
)
def test_intro_credits_routes_need_a_csrf_token_only_from_a_browser_session(app, created, url, auth, csrf_refused):
    app.config["WTF_CSRF_ENABLED"] = True  # the conftest turns it off for the other tests
    client = app.test_client()
    headers = _api_headers()
    if auth == "session":
        sign_in(client)
        headers = {"Content-Type": "application/json"}
    resp = client.post(url, json={"libraries": []}, headers=headers)
    body = resp.get_data(as_text=True)
    if csrf_refused:
        assert resp.status_code == 400 and "security token" in body, (resp.status_code, body[:200])
    else:
        assert resp.status_code != 401 and "security token" not in body, (resp.status_code, body[:200])
    if url == "/api/markers/jobs":
        assert (resp.status_code == 201 and len(created) == 1) is not csrf_refused


def test_requires_authentication(app, created):
    resp = app.test_client().post("/api/markers/jobs", json={}, headers={"Content-Type": "application/json"})
    assert resp.status_code == 401
    assert created == []


def test_unwritable_config_refuses_to_start_a_job(client, created, monkeypatch):
    import media_preview_generator.web.config_health as config_health

    monkeypatch.setattr(
        config_health,
        "probe_config_health",
        lambda config_dir: {"writable": False, "detail": "/config is read-only", "hint": "fix the mount"},
    )
    resp = client.post("/api/markers/jobs", json={}, headers=_api_headers())
    assert resp.status_code == 503
    assert created == []


def test_creates_a_real_intro_credits_job(client):
    from unittest.mock import patch

    from media_preview_generator.web.jobs import get_job_manager

    with patch("media_preview_generator.markers.triggers.start_intro_credits_job_async") as start:
        resp = client.post(
            "/api/markers/jobs",
            json={"libraries": [{"server_id": "jf-1", "library_id": "abc"}], "priority": "normal"},
            headers=_api_headers(),
        )
    assert resp.status_code == 201
    body = resp.get_json()
    job = get_job_manager().get_job(body["id"])
    assert job.kind == "intro_credits" and body["kind"] == "intro_credits"
    assert job.priority == 2
    assert job.config["libraries"] == [{"server_id": "jf-1", "library_id": "abc"}]
    start.assert_called_once_with(job.id)


class TestCheckServersRoute:
    """POST /api/markers/reconcile — queue Intro & Credits · Check servers now."""

    @pytest.fixture
    def run(self, monkeypatch):
        from media_preview_generator.markers import reconcile

        state = SimpleNamespace(calls=[], job_id="r1", created=True)

        def run_markers_reconcile(**kw):
            state.calls.append(kw)
            return reconcile.ReconcileQueued(state.job_id, state.job_id is not None and state.created)

        monkeypatch.setattr(reconcile, "run_markers_reconcile", run_markers_reconcile)
        return state

    @pytest.mark.parametrize(
        ("kwargs", "priority"),
        [
            ({}, 3),
            ({"data": "", "headers": {"Authorization": "Bearer test-token-12345678"}}, 3),
            ({"json": {}}, 3),
            ({"json": {"priority": "high"}}, 1),
            ({"json": {"priority": 2}}, 2),
        ],
        ids=["no-body", "empty-body", "empty-object", "high", "normal"],
    )
    def test_queues_the_check_servers_job(self, client, run, kwargs, priority):
        kwargs.setdefault("headers", _api_headers())
        resp = client.post("/api/markers/reconcile", **kwargs)
        assert resp.status_code == 202 and resp.get_json() == {"job_id": "r1", "already_queued": False}
        assert run.calls == [{"priority": priority}]

    def test_a_job_already_queued_is_named_as_such(self, client, run):
        run.created = False
        resp = client.post("/api/markers/reconcile", json={"priority": "high"}, headers=_api_headers())
        assert resp.status_code == 202 and resp.get_json() == {"job_id": "r1", "already_queued": True}

    def test_a_pending_check_servers_job_in_the_job_manager_is_reused(self, client):
        from media_preview_generator.job_kinds import JOB_KIND_INTRO_CREDITS
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().set(
            "media_servers",
            [{"id": "jf-1", "type": "jellyfin", "name": "JF", "enabled": True, "markers": {"enabled": True}}],
        )
        jm = get_job_manager()
        pending = jm.create_job(
            library_name="Intro & Credits · Check servers", config={"reconcile": True}, kind=JOB_KIND_INTRO_CREDITS
        )
        before = {job.id for job in jm.get_all_jobs()}
        resp = client.post("/api/markers/reconcile", headers=_api_headers())
        assert resp.status_code == 202 and resp.get_json() == {"job_id": pending.id, "already_queued": True}
        assert {job.id for job in jm.get_all_jobs()} == before

    def test_a_paused_check_servers_job_is_named_as_paused(self, client):
        from media_preview_generator.job_kinds import JOB_KIND_INTRO_CREDITS
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().set(
            "media_servers",
            [{"id": "jf-1", "type": "jellyfin", "name": "JF", "enabled": True, "markers": {"enabled": True}}],
        )
        jm = get_job_manager()
        paused = jm.create_job(
            library_name="Intro & Credits · Check servers", config={"reconcile": True}, kind=JOB_KIND_INTRO_CREDITS
        )
        jm.start_job(paused.id)
        jm.request_pause(paused.id)
        resp = client.post("/api/markers/reconcile", headers=_api_headers())
        assert resp.status_code == 202
        assert resp.get_json() == {"job_id": paused.id, "already_queued": True, "paused": True}

    def test_nothing_to_check_says_why(self, client, run):
        run.job_id = None
        resp = client.post("/api/markers/reconcile", headers=_api_headers())
        assert resp.status_code == 200
        assert resp.get_json() == {"job_id": None, "reason": "Intro & Credits is off on every server"}

    @pytest.mark.parametrize(
        ("data", "content_type"),
        [('{"priority": "low",}', "application/json"), ("[1]", "application/json"), ('{"priority": "urgent"}',
          "application/json"), ('{"priority": true}', "application/json"), ("priority=1", "text/plain")],
        ids=["trailing-comma", "not-an-object", "unknown-priority", "bool-priority", "not-json"],
    )  # fmt: skip
    def test_bad_bodies_are_refused_without_queueing(self, client, run, data, content_type):
        headers = {"Authorization": _api_headers()["Authorization"], "Content-Type": content_type}
        resp = client.post("/api/markers/reconcile", data=data, headers=headers)
        assert resp.status_code == 400 and resp.get_json()["error"]
        assert run.calls == []

    def test_refused_when_the_config_folder_isnt_writable(self, client, run, monkeypatch):
        import media_preview_generator.web.config_health as config_health

        monkeypatch.setattr(
            config_health, "probe_config_health", lambda config_dir: {"writable": False, "detail": "ro", "hint": "fix"}
        )
        assert client.post("/api/markers/reconcile", headers=_api_headers()).status_code == 503
        assert run.calls == []

    def test_needs_auth(self, app, run):
        assert app.test_client().post("/api/markers/reconcile").status_code == 401
        assert run.calls == []


class TestRerunIntroCreditsJobs:
    """POST /api/jobs/<id>/reprocess on a finished Intro & Credits job (real JobManager)."""

    @pytest.fixture
    def jm(self, client):
        from unittest.mock import patch

        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().set(
            "media_servers",
            [{"id": "jf-1", "type": "jellyfin", "name": "JF", "enabled": True, "markers": {"enabled": True}}],
        )
        with (
            patch("media_preview_generator.markers.triggers.start_intro_credits_job_async"),
            patch("media_preview_generator.web.routes.api_jobs._start_job_async"),
        ):
            yield get_job_manager()

    @staticmethod
    def _finished(jm, *, config, priority=3, parent_schedule_id="", kind="intro_credits"):
        job = jm.create_job(
            library_name="finished", config=config, priority=priority, parent_schedule_id=parent_schedule_id, kind=kind
        )
        jm.start_job(job.id)
        jm.complete_job(job.id)
        return job

    @staticmethod
    def _check_servers_config():
        return {"kind": "intro_credits", "source": "reconcile", "libraries": [], "file_paths": [], "reconcile": True}

    @pytest.mark.parametrize("state", ["pending", "running", "paused"])
    def test_a_check_servers_rerun_while_one_is_queued_or_running_creates_nothing(self, client, jm, state):
        finished = self._finished(jm, config=self._check_servers_config(), priority=1)
        live = jm.create_job(library_name="Intro & Credits · Check servers", config=self._check_servers_config(),
                             priority=3, kind="intro_credits")  # fmt: skip
        if state != "pending":
            jm.start_job(live.id)
        if state == "paused":
            jm.request_pause(live.id)
        before = {job.id for job in jm.get_all_jobs()}

        resp = client.post(f"/api/jobs/{finished.id}/reprocess", headers=_api_headers())

        expected = {"job_id": live.id, "already_queued": True, **({"paused": True} if state == "paused" else {})}
        assert resp.status_code == 202 and resp.get_json() == expected
        assert {job.id for job in jm.get_all_jobs()} == before

    def test_a_check_servers_rerun_with_none_queued_queues_one_at_the_jobs_priority(self, client, jm):
        finished = self._finished(jm, config=self._check_servers_config(), priority=1, parent_schedule_id="sch-1")

        resp = client.post(f"/api/jobs/{finished.id}/reprocess", headers=_api_headers())

        body = resp.get_json()
        assert resp.status_code == 202 and body["already_queued"] is False and "paused" not in body
        new = jm.get_job(body["job_id"])
        assert new.id != finished.id and new.status.value == "pending"
        assert (new.library_name, new.priority, new.config["source"], new.config["reconcile"]) == (
            "Intro & Credits · Check servers",
            1,
            "reconcile",
            True,
        )
        # Queued like a click: the schedule's stop time doesn't pause a run the user asked for.
        assert new.parent_schedule_id == ""

    def test_a_check_servers_rerun_with_intro_and_credits_off_everywhere_says_why(self, client, jm):
        from media_preview_generator.web.settings_manager import get_settings_manager

        finished = self._finished(jm, config=self._check_servers_config())
        get_settings_manager().set("media_servers", [])

        resp = client.post(f"/api/jobs/{finished.id}/reprocess", headers=_api_headers())

        assert resp.status_code == 200
        assert resp.get_json() == {"job_id": None, "reason": "Intro & Credits is off on every server"}

    @staticmethod
    def _rerun_under_pause_all(client, jm, finished):
        """Re-run ``finished`` with Pause all on; the drain records the Check servers jobs it found waiting."""
        from unittest.mock import patch

        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.processing_paused = True
        live_at_drain = []

        def drain_side_effect():
            live_at_drain.extend(j.id for j in jm.get_pending_jobs() if (j.config or {}).get("reconcile"))

        try:
            with patch(
                "media_preview_generator.web.routes.job_runner.resume_running_and_drain_pending",
                side_effect=drain_side_effect,
            ) as drain:
                resp = client.post(f"/api/jobs/{finished.id}/reprocess", headers=_api_headers())
            return SimpleNamespace(resp=resp, still_paused=sm.processing_paused, drain=drain, at_drain=live_at_drain)
        finally:
            sm.processing_paused = False

    def test_a_check_servers_rerun_with_none_queued_clears_pause_all_before_the_job_exists(self, client, jm):
        finished = self._finished(jm, config=self._check_servers_config())

        run = self._rerun_under_pause_all(client, jm, finished)

        body = run.resp.get_json()
        assert run.resp.status_code == 202 and body["already_queued"] is False and "paused" not in body
        assert run.still_paused is False
        run.drain.assert_called_once_with()
        # Cleared before the job exists, so the job's own start isn't swallowed by the pause.
        assert run.at_drain == []

    @pytest.mark.parametrize("paused_on_its_own", [False, True], ids=["waiting", "paused-on-its-own"])
    def test_a_check_servers_rerun_reuses_the_queued_job_and_clears_pause_all(self, client, jm, paused_on_its_own):
        finished = self._finished(jm, config=self._check_servers_config())
        existing = jm.create_job(library_name="waiting", config=self._check_servers_config(), kind="intro_credits")
        if paused_on_its_own:
            jm.start_job(existing.id)
            assert jm.request_pause(existing.id)

        run = self._rerun_under_pause_all(client, jm, finished)

        # The answer says when the job already there is paused on its own, and the Re-run doesn't resume it.
        expected = {"job_id": existing.id, "already_queued": True, **({"paused": True} if paused_on_its_own else {})}
        assert run.resp.status_code == 202 and run.resp.get_json() == expected
        assert jm.get_job(existing.id).paused is paused_on_its_own
        assert run.still_paused is False
        run.drain.assert_called_once_with()

    def test_a_check_servers_rerun_with_intro_and_credits_off_everywhere_keeps_pause_all(self, client, jm):
        from media_preview_generator.web.settings_manager import get_settings_manager

        finished = self._finished(jm, config=self._check_servers_config())
        get_settings_manager().set("media_servers", [])

        run = self._rerun_under_pause_all(client, jm, finished)

        # Nothing was queued to run, so the pause stays.
        assert run.resp.status_code == 200
        assert run.still_paused is True
        run.drain.assert_not_called()

    def test_a_rerun_doesnt_carry_a_stop_time_pause_record(self, client, jm):
        config = {"kind": "intro_credits", "source": "schedule", "libraries": [], "paused_by_schedule": True}
        finished = self._finished(jm, config=config, parent_schedule_id="sch-1")

        resp = client.post(f"/api/jobs/{finished.id}/reprocess", headers=_api_headers())

        new = jm.get_job(resp.get_json()["id"])
        assert new.parent_schedule_id == "sch-1" and "paused_by_schedule" not in new.config

    @pytest.mark.parametrize(
        ("kind", "schedule_id", "kept"),
        [("intro_credits", "sch-1", "sch-1"), ("intro_credits", "", ""), ("previews", "sch-1", "")],
        ids=["scheduled-find-markers", "on-demand-find-markers", "scheduled-previews"],
    )
    def test_a_rerun_keeps_an_intro_and_credits_jobs_schedule(self, client, jm, kind, schedule_id, kept):
        config = {"kind": kind, "source": "schedule", "libraries": [], "file_paths": []}
        finished = self._finished(jm, config=config, parent_schedule_id=schedule_id, kind=kind)

        resp = client.post(f"/api/jobs/{finished.id}/reprocess", headers=_api_headers())

        assert resp.status_code == 201
        new = jm.get_job(resp.get_json()["id"])
        assert (new.kind, new.parent_schedule_id, new.priority) == (kind, kept, 3)

    @pytest.mark.parametrize(
        "source",
        ["inspector_season", "inspector", "reconcile"],
        # A Check servers run's retry keeps source "reconcile" but lists files, not drift: it isn't Check servers.
        ids=["season-publish", "re-detect", "check-servers-retry"],
    )
    def test_a_season_publish_redetect_or_retry_rerun_creates_a_job_even_beside_an_identical_one(
        self, client, jm, source
    ):
        config = {"kind": "intro_credits", "source": source, "libraries": [], "file_paths": ["/m/tv/S01E01.mkv"]}
        finished = self._finished(jm, config=dict(config), priority=2)
        jm.create_job(library_name="waiting", config=dict(config), priority=2, kind="intro_credits")
        before = {job.id for job in jm.get_all_jobs()}

        resp = client.post(f"/api/jobs/{finished.id}/reprocess", headers=_api_headers())

        assert resp.status_code == 201
        new = jm.get_job(resp.get_json()["id"])
        assert new.id not in before
        assert (new.config["source"], new.config["file_paths"], new.priority) == (source, ["/m/tv/S01E01.mkv"], 2)


FILTERS = {"added_filter": "last_days", "added_last_days": 7, "latest_seasons": 2, "movie_year_from": 2020}


def test_create_marker_job_passes_validated_scan_filters(client, created):
    body = {"libraries": [{"server_id": "plex-1", "library_id": "1"}], "scan_filters": FILTERS}
    resp = client.post("/api/markers/jobs", json=body, headers=_api_headers())
    assert resp.status_code == 201, resp.get_json()
    assert created[0]["scan_filters"]["added_filter"] == "last_days"
    assert created[0]["scan_filters"]["added_last_days"] == 7
    assert created[0]["scan_filters"]["latest_seasons"] == 2
    assert created[0]["scan_filters"]["movie_year_from"] == 2020


@pytest.mark.parametrize(
    "scan_filters",
    [
        "7 days",
        {"added_filter": "yesterday"},
        {"added_filter": "last_days"},
        {"latest_seasons": -1},
        {"sort_by": "newest"},
        {"added_filter": "all", "force": True},
    ],
)
def test_create_marker_job_rejects_bad_scan_filters(client, created, scan_filters):
    body = {"libraries": [{"server_id": "plex-1", "library_id": "1"}], "scan_filters": scan_filters}
    resp = client.post("/api/markers/jobs", json=body, headers=_api_headers())
    assert resp.status_code == 400, resp.get_json()
    assert created == []


def test_a_library_of_a_server_that_isnt_configured_is_refused(client, created):
    body = {"libraries": [{"server_id": "plex-1", "library_id": "1"}, {"server_id": "gone", "library_id": "1"}]}

    resp = client.post("/api/markers/jobs", json=body, headers=_api_headers())

    assert resp.status_code == 400
    assert resp.get_json()["error"].startswith("Server not found")
    assert created == []
