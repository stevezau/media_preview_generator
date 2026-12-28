"""Report, Redo and Keep for older results."""

import pytest

from media_preview_generator.results_versions import actions, registry, report, state
from media_preview_generator.web.job_models import JobStatus
from media_preview_generator.web.jobs import get_job_manager
from media_preview_generator.web.settings_manager import get_settings_manager
from tests.helpers.results_versions import SINCE, _entry

FEATURE_KEYS = tuple(registry.FEATURES)


SHARED_FLASK_APP = True


def _seed(offers=None, **overrides):
    entries = {}
    for key in FEATURE_KEYS:
        entry = _entry((offers or {}).get(key, "pending"))
        entry["seen"] = list(registry.current_version(key))
        entries[key] = {**entry, **overrides.get(key, {})}
    get_settings_manager().set("results_versions", entries)


def _server(server_type="plex", enabled=True, chapters=False):
    return {
        "id": f"{server_type}-1",
        "type": server_type,
        "name": server_type,
        "enabled": enabled,
        "url": "http://x",
        "auth": {},
        "output": {"chapter_thumbnails": chapters},
    }


@pytest.fixture
def world(client, monkeypatch):
    """Every feature on, older Intro & Credits files, loudness tracks and voice files, job starts stubbed."""
    get_settings_manager().set("_pending_migration_notice", None)
    from media_preview_generator.loudness import measured
    from media_preview_generator.markers import versions
    from media_preview_generator.voice import written

    monkeypatch.setattr(report, "_is_enabled", lambda key: True)
    monkeypatch.setattr(versions, "count_files_to_redo", lambda *args: 4812)
    monkeypatch.setattr(measured, "count_older", lambda version, path=None: 2000)
    monkeypatch.setattr(written, "count_older", lambda version, path=None: 1500)
    monkeypatch.setattr("media_preview_generator.jobs.start.start_job_async", lambda *a, **k: None)
    monkeypatch.setattr("media_preview_generator.markers.triggers.start_intro_credits_job_async", lambda *a: None)
    monkeypatch.setattr("media_preview_generator.loudness.job.start_loudness_job_async", lambda *a: None)
    _seed()
    return client


LINES = {
    "previews": "Previews made before 7 Dec 2026 use an earlier version.",
    "chapter_thumbnails": "Chapter thumbnails made before 7 Dec 2026 use an earlier version.",
    "intro_credits": "4,812 files read by an earlier version of Intro & Credits can get better results.",
    "loudness": "2,000 audio tracks were analysed by an earlier version of loudness analysis.",
    "voice": "1,500 files were analysed by an earlier version of voice activity.",
}
COUNTS = {"intro_credits": 4812, "loudness": 2000, "voice": 1500}


@pytest.mark.parametrize("key", FEATURE_KEYS)
def test_report_texts_and_show_rules(world, key):
    row = report.build_report(key)

    assert row.line == LINES[key]
    assert row.show is True
    assert row.offer == "pending"
    assert row.count == COUNTS.get(key)


def _count_older_is(monkeypatch, count):
    """Every counted feature's store answers ``count``."""
    from media_preview_generator.loudness import measured
    from media_preview_generator.markers import versions
    from media_preview_generator.voice import written

    monkeypatch.setattr(versions, "count_files_to_redo", lambda *args: count)
    monkeypatch.setattr(measured, "count_older", lambda version, path=None: count)
    monkeypatch.setattr(written, "count_older", lambda version, path=None: count)


@pytest.mark.parametrize(
    ("key", "line"),
    [
        ("intro_credits", "1 file read by an earlier version of Intro & Credits can get better results."),
        ("loudness", "1 audio track was analysed by an earlier version of loudness analysis."),
        ("voice", "1 file was analysed by an earlier version of voice activity."),
    ],
)
def test_report_singular_lines(world, monkeypatch, key, line):
    _count_older_is(monkeypatch, 1)

    assert report.build_report(key).line == line


@pytest.mark.parametrize("key", COUNTS)
def test_counted_feature_with_nothing_older_is_hidden(world, monkeypatch, key):
    _count_older_is(monkeypatch, 0)

    assert report.build_report(key).show is False


@pytest.mark.parametrize("key", FEATURE_KEYS)
def test_hidden_once_redone_after_since(world, monkeypatch, key):
    """Also a counted feature: a clean redo leaves out files whose servers all keep their own markers."""
    _count_older_is(monkeypatch, 3)
    _seed(**{key: {"redone": "2026-12-08T00:00:00+00:00"}})
    assert report.build_report(key).show is False

    _seed(**{key: {"redone": "2026-12-01T00:00:00+00:00"}})
    assert report.build_report(key).show is True


@pytest.mark.parametrize("redone", [None, "2026-12-08T00:00:00+00:00"])
def test_a_since_that_cant_be_read_is_still_offered(world, redone):
    _seed(intro_credits={"since": "not a time", "redone": redone})

    assert report.redo_offered("intro_credits") is True
    assert report.build_report("intro_credits").show is True


def test_no_offer_means_hidden(world):
    _seed(offers={"previews": None})

    assert report.build_report("previews").show is False


def test_report_hidden_when_feature_off_or_no_chapter_thumbnails_server(client, monkeypatch):
    get_settings_manager().set("_pending_migration_notice", None)
    _seed()
    settings = get_settings_manager()
    settings.set("media_servers", [_server("plex", chapters=False), _server("emby", chapters=True)])

    assert report.build_report("chapter_thumbnails").enabled is False
    assert report.build_report("chapter_thumbnails").show is False
    assert report.build_report("previews").show is True

    settings.set("media_servers", [_server("plex", chapters=True)])
    assert report.build_report("chapter_thumbnails").show is True

    settings.set("media_servers", [_server("plex", enabled=False, chapters=True)])
    assert report.build_report("previews").show is False
    assert report.build_report("chapter_thumbnails").show is False


def test_report_survives_unreadable_stores(world, monkeypatch):
    from media_preview_generator.markers import versions

    _count_older_is(monkeypatch, None)

    for key in COUNTS:
        row = report.build_report(key)
        assert row.count is None
        assert row.show is False

    def explode(*args, **kwargs):
        raise RuntimeError("disk gone")

    monkeypatch.setattr(versions, "count_files_to_redo", explode)
    assert report.build_report("intro_credits").show is False


def test_report_survives_hand_edited_state(world):
    get_settings_manager().set("results_versions", {"previews": "x", "loudness": {"seen": "a"}})

    rows = {row.key: row for row in report.build_reports()}

    assert not any(row.show for row in rows.values())


def _job(job_id):
    return get_job_manager().get_job(job_id)


def test_redo_starts_scoped_job_and_sets_offer_for_previews_and_chapters(world):
    for key in ("previews", "chapter_thumbnails"):
        (job_id,) = actions.redo(key)
        job = _job(job_id)
        assert job.config["redo_older"] == [key]
        assert job.config["results_versions_redo"] == key
        assert job.config["selected_libraries"] == []
        assert job.priority == 3
        assert job.library_name == f"Redo older {registry.FEATURES[key].label.lower()}"
        assert state.read_state()[key].offer == "redo"


def test_redo_starts_scoped_job_and_sets_offer_for_intro_credits_and_loudness(world):
    for key in ("intro_credits", "loudness"):
        (job_id,) = actions.redo(key)
        job = _job(job_id)
        assert job.config["redo_older"] is True
        assert job.config["results_versions_redo"] == key
        assert job.config["libraries"] == []
        assert job.library_name == f"Redo older {registry.FEATURES[key].label.lower()}"
        assert state.read_state()[key].offer == "redo"


def test_second_redo_returns_the_same_job(world):
    first = actions.redo("previews")
    second = actions.redo("previews")
    other = actions.redo("chapter_thumbnails")

    assert first == second
    assert other != first


def test_redo_after_finished_job_starts_a_new_one(world):
    (first,) = actions.redo("loudness")
    get_job_manager().complete_job(first)

    (second,) = actions.redo("loudness")

    assert second != first


def test_redo_when_off_returns_400_with_message(world, auth_headers, monkeypatch):
    monkeypatch.setattr(report, "_is_enabled", lambda key: key != "loudness")

    response = world.post("/api/results-versions/loudness/redo", headers=auth_headers)

    assert response.status_code == 400
    assert response.get_json() == {"error": "Couldn't start the redo: Loudness analysis is turned off on every server."}
    assert state.read_state()["loudness"].offer == "pending"


def test_redo_endpoint_returns_202_and_job_ids(world, auth_headers):
    response = world.post("/api/results-versions/intro_credits/redo", headers=auth_headers)

    assert response.status_code == 202
    (job_id,) = response.get_json()["job_ids"]
    assert _job(job_id) is not None


def test_unknown_feature_404(world, auth_headers):
    assert world.post("/api/results-versions/nope/redo", headers=auth_headers).status_code == 404
    assert world.post("/api/results-versions/nope/keep", headers=auth_headers).status_code == 404


def test_keep_sets_offer(world, auth_headers):
    response = world.post("/api/results-versions/previews/keep", headers=auth_headers)

    assert response.status_code == 200
    assert response.get_json() == {"ok": True}
    assert state.read_state()["previews"].offer == "keep"


def test_get_lists_every_feature(world, auth_headers):
    response = world.get("/api/results-versions", headers=auth_headers)

    rows = {row["key"]: row for row in response.get_json()["features"]}
    assert set(rows) == set(FEATURE_KEYS)
    assert rows["loudness"]["line"] == LINES["loudness"]
    assert rows["loudness"]["count"] == 2000
    assert rows["previews"]["show"] is True
    assert set(rows["previews"]) == {"key", "label", "count", "since", "line", "offer", "show", "enabled"}


@pytest.mark.parametrize(
    ("status", "error", "warning", "marked"),
    [
        (JobStatus.COMPLETED, None, None, True),
        (JobStatus.FAILED, "boom", None, False),
        (JobStatus.COMPLETED, None, "3 files failed", False),
        (JobStatus.CANCELLED, None, None, False),
    ],
)
def test_complete_job_marks_redone_only_on_clean_completion(world, status, error, warning, marked):
    (job_id,) = actions.redo("previews")
    manager = get_job_manager()
    if status == JobStatus.CANCELLED:
        manager.cancel_job(job_id)
    manager.complete_job(job_id, error=error, warning=warning)

    entry = state.read_state()["previews"]
    assert (entry.redone is not None) is marked
    assert entry.offer == "redo"


def test_complete_job_without_marker_leaves_state_alone(world):
    job = get_job_manager().create_job(library_name="Plain", config={})
    get_job_manager().complete_job(job.id)

    assert state.read_state()["previews"].redone is None


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/api/results-versions"),
        ("post", "/api/results-versions/previews/redo"),
        ("post", "/api/results-versions/previews/keep"),
    ],
)
def test_endpoints_require_token(world, method, path):
    assert getattr(world, method)(path, headers={"X-Auth-Token": "wrong"}).status_code == 401


def test_results_versions_is_not_writable_through_save_settings(world, auth_headers):
    before = get_settings_manager().get("results_versions")

    response = world.post(
        "/api/settings",
        headers=auth_headers,
        json={
            "thumbnail_interval": 7,
            "results_versions": {"previews": {"seen": [9], "since": SINCE, "offer": "keep", "redone": None}},
        },
    )

    # The save itself went through, so the unchanged value below is the allow-list's doing.
    assert response.status_code == 200, response.get_data(as_text=True)
    assert get_settings_manager().get("thumbnail_interval") == 7
    assert get_settings_manager().get("results_versions") == before


def test_redo_that_cannot_start_a_job_leaves_the_offer_pending(world, monkeypatch):
    def refuse(key, title):
        raise RuntimeError("couldn't create the job")

    monkeypatch.setattr(actions, "_start_job", refuse)

    with pytest.raises(RuntimeError):
        actions.redo("previews")

    assert state.read_state()["previews"].offer == "pending"


def _marked_job(key, **config):
    return get_job_manager().create_job(library_name="Redo", config={actions.REDO_MARKER: key, **config})


def test_a_redo_with_a_retry_waiting_is_not_marked_redone(world):
    manager = get_job_manager()
    first = _marked_job("previews")
    _marked_job("previews", is_retry=True, parent_job_id=first.id)

    manager.complete_job(first.id)

    assert state.read_state()["previews"].redone is None


def test_the_last_job_of_a_retry_chain_marks_the_redo_done(world):
    manager = get_job_manager()
    head = _marked_job("previews")
    retry = _marked_job("previews", is_retry=True, parent_job_id=head.id)

    manager.complete_job(retry.id)

    assert state.read_state()["previews"].redone is not None


def test_a_redo_that_left_files_to_another_job_is_not_marked_redone(world):
    manager = get_job_manager()
    job = _marked_job("intro_credits")
    manager.set_job_outcome(job.id, {"markers_published": 3, "markers_waiting": 2})

    manager.complete_job(job.id)

    assert state.read_state()["intro_credits"].redone is None


def test_dismissing_the_card_keeps_only_the_features_it_showed(world, auth_headers, monkeypatch):
    from media_preview_generator.loudness import measured

    monkeypatch.setattr(measured, "count_older", lambda version, path=None: 0)

    response = world.post("/api/system/notifications/results_versions/dismiss", headers=auth_headers)

    assert response.status_code == 200, response.get_data(as_text=True)
    offers = {key: entry.offer for key, entry in state.read_state().items()}
    assert offers["previews"] == "keep"
    assert offers["loudness"] == "pending"  # nothing to redo, so the card never showed it
