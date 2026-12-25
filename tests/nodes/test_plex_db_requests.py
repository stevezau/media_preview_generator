"""What the Plex database role's routes answer to a request that isn't what it should be, or that they can't serve."""

from __future__ import annotations

import pytest

from media_preview_generator.markers.publishers import plex_remote
from media_preview_generator.nodes.server import plex_db as plex_db_role
from tests.nodes.plex_db_harness import TOKEN, node_app

AUTH = {"Authorization": f"Bearer {TOKEN}", plex_remote.PROTOCOL_HEADER: "1"}
IDENTITY = {"machine_identifier": "machine", "pms_version": "1.43.0.1"}


@pytest.fixture
def client(tmp_path):
    return node_app(str(tmp_path)).test_client()


@pytest.mark.parametrize("path", ["/v1/checks/db", "/v1/item/read", "/v1/items/shown", "/v1/loudness/check"])
@pytest.mark.parametrize("key", ["deadline_s", "budget_s", "timeout_s"])
@pytest.mark.parametrize("value", ["3", True, [1], float("nan")])
def test_a_time_limit_that_isnt_a_number_is_refused_on_every_route(client, path, key, value):
    response = client.post(path, json={"rating_key": 7, "items": [], key: value}, headers=AUTH)

    assert response.status_code == 400
    assert response.get_json()["error"]["message"] == f"{key} must be a number"


@pytest.mark.parametrize(
    ("operation", "body", "message"),
    [
        ("read", {}, "A source path is required"),
        ("read", {"source_path": "/a.mkv", "item_id_hint": 0}, "item_id_hint must be a whole number"),
        ("register", {"target": {"chapters": [{}]}}, "Expected a chapter snapshot"),
    ],
    ids=["no-source-path", "bad-hint", "snapshot-missing-fields"],
)
def test_a_chapter_request_that_isnt_what_it_should_be_says_why(client, operation, body, message):
    response = client.post(f"/v1/chapters/{operation}", json={**IDENTITY, **body}, headers=AUTH)

    assert response.status_code == 400
    assert response.get_json()["error"]["message"] == message


@pytest.mark.parametrize(
    "revisions",
    [None, [], [{"sha256": "a" * 64}], [{"index": 1}], [{"index": 1, "sha256": 5}], ["x"]],
    ids=["none", "empty", "no-index", "no-sha256", "sha256-not-text", "not-an-object"],
)
def test_chapter_revisions_that_arent_index_and_hash_are_refused(client, monkeypatch, revisions):
    target = type("Target", (), {"machine_identifier": "machine", "chapters": (1, 2)})()
    monkeypatch.setattr(plex_db_role, "target_from_json", lambda _raw: target)

    response = client.post("/v1/chapters/register", json={**IDENTITY, "revisions": revisions}, headers=AUTH)

    assert response.status_code == 400
    assert "revision" in response.get_json()["error"]["message"].lower()


@pytest.mark.parametrize("error", [TypeError, KeyError, ValueError])
def test_a_bug_while_reading_chapters_is_the_nodes_error_not_a_bad_request(tmp_path, monkeypatch, error):
    class Broken:
        def __init__(self, *_args, **_kwargs):
            pass

        def capability(self, *_args, **_kwargs):
            raise error("a bug")

    monkeypatch.setattr(plex_db_role, "LocalChapters", Broken)
    app = node_app(str(tmp_path))
    app.config["TESTING"] = False  # answer 500 as the server does, instead of raising into the test

    response = app.test_client().post("/v1/chapters/check", json=IDENTITY, headers=AUTH)

    assert response.status_code == 500
