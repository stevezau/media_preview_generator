"""The bell card that offers to redo older results."""

import importlib.util
from pathlib import Path

import pytest

from media_preview_generator.results_versions import actions, registry, report, state
from media_preview_generator.web import notifications as notif_mod
from media_preview_generator.web.notifications import RESULTS_VERSIONS_ID, build_active_notifications, reset_session
from media_preview_generator.web.settings_manager import get_settings_manager

SINCE = "2026-12-07T10:00:00+00:00"
KEYS = ("previews", "chapter_thumbnails", "intro_credits", "loudness")


@pytest.fixture(autouse=True)
def _clean_session():
    reset_session()
    yield
    reset_session()


def _seed(offers):
    get_settings_manager().set(
        "results_versions",
        {
            key: {"seen": list(registry.current_version(key)), "since": SINCE, "offer": offers.get(key), "redone": None}
            for key in KEYS
        },
    )


@pytest.fixture
def world(client, monkeypatch):
    from media_preview_generator.loudness import measured
    from media_preview_generator.markers import versions

    get_settings_manager().set("_pending_migration_notice", None)
    monkeypatch.setattr(report, "_is_enabled", lambda key: True)
    monkeypatch.setattr(versions, "count_files_with_older_answers", lambda path: 4812)
    monkeypatch.setattr(measured, "count_older", lambda version, path=None: 2000)
    monkeypatch.setattr("media_preview_generator.web.routes.api_jobs._start_job_async", lambda *a, **k: None)
    monkeypatch.setattr("media_preview_generator.markers.triggers.start_intro_credits_job_async", lambda *a: None)
    monkeypatch.setattr("media_preview_generator.loudness.job.start_loudness_job_async", lambda *a: None)
    return client


def _card():
    return next((n for n in build_active_notifications() if n["id"] == RESULTS_VERSIONS_ID), None)


def test_card_absent_when_nothing_pending(world):
    _seed({"previews": "keep", "loudness": "redo"})

    assert _card() is None


def test_card_lists_two_pending_features_with_both_buttons(world):
    _seed({"intro_credits": "pending", "previews": "pending", "loudness": "keep"})

    card = _card()

    assert card["title"] == "This update improves results"
    assert card["severity"] == "info"
    assert card["body_html"] == ""
    assert card["permanent_dismissable"] is False
    assert [s["text"] for s in card["sections"]] == [
        "Previews made before 7 Dec 2026 use an earlier version.",
        "Intro & Credits: finds more title sequences, including short ones that open an episode, ones a presenter talks over and ones that follow a scene. An episode's credits start after a closing scene that still plays behind the names. They are left out where people talk to the very end, and signs in the story don't count as credits. 4,812 files were read by an earlier version of Intro & Credits.",
    ]
    assert card["sections"][0]["buttons"] == [
        {"label": "Redo them", "post": "/api/results-versions/previews/redo"},
        {"label": "Keep", "post": "/api/results-versions/previews/keep"},
    ]
    assert card["sections"][1]["buttons"][1] == {"label": "Keep", "post": "/api/results-versions/intro_credits/keep"}


def test_section_text_without_improvement_is_just_the_line(world):
    _seed({"loudness": "pending"})

    (section,) = _card()["sections"]

    assert section["text"] == "2,000 audio tracks were analysed by an earlier version of loudness analysis."


def test_card_goes_away_after_keep_and_after_redo(world, auth_headers):
    _seed({"previews": "pending", "intro_credits": "pending"})

    world.post("/api/results-versions/previews/keep", headers=auth_headers)
    assert len(_card()["sections"]) == 1

    actions.redo("intro_credits")
    assert _card() is None


def test_session_dismiss_keeps_every_pending_feature(world, auth_headers):
    _seed({"previews": "pending", "intro_credits": "pending", "loudness": "redo"})

    response = world.post(f"/api/system/notifications/{RESULTS_VERSIONS_ID}/dismiss", headers=auth_headers)

    assert response.status_code == 200
    offers = {key: s.offer for key, s in state.read_state().items()}
    assert offers["previews"] == "keep"
    assert offers["intro_credits"] == "keep"
    assert offers["loudness"] == "redo"
    assert _card() is None


def test_permanent_dismiss_is_refused(world, auth_headers):
    _seed({"previews": "pending"})

    response = world.post(f"/api/system/notifications/{RESULTS_VERSIONS_ID}/dismiss-permanent", headers=auth_headers)

    assert response.status_code == 400
    assert state.read_state()["previews"].offer == "pending"


def test_known_id_accepted_by_dismiss_route(world, auth_headers):
    _seed({})

    assert world.post("/api/system/notifications/results_versions/dismiss", headers=auth_headers).status_code == 200
    assert world.post("/api/system/notifications/nope/dismiss", headers=auth_headers).status_code == 400


def test_notifications_endpoint_serves_the_card(world, auth_headers):
    _seed({"previews": "pending"})

    cards = world.get("/api/system/notifications", headers=auth_headers).get_json()["notifications"]

    assert RESULTS_VERSIONS_ID in {c["id"] for c in cards}


def test_card_strings_pass_prose_check(world, tmp_path):
    spec = importlib.util.spec_from_file_location(
        "check_prose", Path(__file__).resolve().parents[1] / "scripts" / "check_prose.py"
    )
    check_prose = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(check_prose)
    _seed({key: "pending" for key in KEYS})
    card = _card()
    strings = [card["title"], card["sections"][0]["buttons"][0]["label"], card["sections"][0]["buttons"][1]["label"]]
    strings += [section["text"] for section in card["sections"]]
    strings.append("Same as Keep for every feature in this card")
    path = tmp_path / "card.md"
    path.write_text("\n".join(strings) + "\n")

    assert check_prose.check(path) == []
    assert notif_mod._build_results_versions_notification()["dismiss_title"] == strings[-1]
