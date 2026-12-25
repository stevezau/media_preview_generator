"""Setup Health's two fixes for Plex's own intro/credits settings.

* ``POST /api/servers/<id>/plex-library-markers``: "Turn on" — one library's own "Intro markers" / "Credits markers"
  setting back on. While one is off, Plex hides every skip marker of that type in the library, ours included.
* ``POST /api/servers/<id>/plex-marker-detection``: "Set server-wide to Never" — Plex's server-wide detection prefs,
  which stop its own detection without hiding anything.

Plex's connection is mocked below ``PlexServer``, so each test drives the route through the real write and asserts
the exact request Plex would get.
"""

from __future__ import annotations

import pytest

from tests.markers.fakes import JELLYFIN_ENTRY, plex_server_entry

INTRO = "enableIntroMarkerGeneration"
CREDITS = "enableCreditsMarkerGeneration"
LIBRARY_URL = "/api/servers/plex-1/plex-library-markers"
NEVER_URL = "/api/servers/plex-1/plex-marker-detection"


SHARED_FLASK_APP = "signed_in"


@pytest.mark.parametrize(
    ("url", "body"), [(LIBRARY_URL, {"library_id": "2", "prefs": [INTRO]}), (NEVER_URL, {"types": ["intro"]})]
)
def test_needs_authentication(app, seed_servers, plex_connection, url, body):
    seed_servers(plex_server_entry())

    resp = app.test_client().post(url, json=body)

    assert resp.status_code == 401
    plex_connection.put.assert_not_called()


class TestTurnOn:
    @pytest.mark.parametrize(
        ("library_id", "prefs", "query"),
        [
            ("2", [INTRO, CREDITS], f"{INTRO}=1&{CREDITS}=1"),
            ("2", [INTRO], f"{INTRO}=1"),
            ("1", [CREDITS], f"{CREDITS}=1"),
        ],
    )
    def test_writes_exactly_the_listed_prefs_of_that_library(
        self, client, seed_servers, plex_connection, library_id, prefs, query
    ):
        seed_servers(plex_server_entry())

        resp = client.post(LIBRARY_URL, json={"library_id": library_id, "prefs": prefs})

        assert resp.status_code == 200
        assert resp.get_json() == {"ok": True, "library_id": library_id, "prefs": prefs}
        plex_connection.put.assert_called_once_with(f"/library/sections/{library_id}/prefs?{query}")

    @pytest.mark.parametrize(
        "body",
        [
            {"library_id": "2", "prefs": ["GenerateIntroMarkerBehavior"]},
            {"library_id": "2", "prefs": ["enableBIFGeneration"]},
            {"library_id": "2", "prefs": [INTRO, "GenerateCreditsMarkerBehavior"]},
            {"library_id": "2", "prefs": []},
            {"library_id": "2", "prefs": INTRO},
            {"library_id": "2"},
            {"library_id": 2, "prefs": [INTRO]},
            {"prefs": [INTRO]},
        ],
        ids=[
            "server-intro-pref",
            "bif-pref",
            "one-allowed-one-not",
            "no-prefs",
            "prefs-not-a-list",
            "prefs-missing",
            "library-not-a-string",
            "library-missing",
        ],
    )
    def test_rejects_a_pref_outside_the_two_or_a_malformed_body(self, client, seed_servers, plex_connection, body):
        seed_servers(plex_server_entry())

        resp = client.post(LIBRARY_URL, json=body)

        assert resp.status_code == 400
        assert resp.get_json()["ok"] is False
        plex_connection.put.assert_not_called()

    @pytest.mark.parametrize(
        ("server", "library_id"),
        [
            (plex_server_entry(), "7"),
            (plex_server_entry(library_ids=["1"]), "2"),
            (plex_server_entry(enabled=False), "2"),
        ],
        ids=["no-such-library", "outside-the-markers-selection", "intro-and-credits-off"],
    )
    def test_rejects_a_library_the_row_could_not_list(self, client, seed_servers, plex_connection, server, library_id):
        seed_servers(server)

        resp = client.post(LIBRARY_URL, json={"library_id": library_id, "prefs": [CREDITS]})

        assert resp.status_code == 400
        assert "isn't one Intro & Credits goes to" in resp.get_json()["error"]
        plex_connection.put.assert_not_called()

    @pytest.mark.parametrize(
        ("server", "status", "error"),
        [
            (JELLYFIN_ENTRY, 400, "This server isn't Plex. Marker settings only apply to Plex."),
            ({**plex_server_entry(), "enabled": False}, 409, "is disabled"),
        ],
        ids=["not-plex", "disabled-server"],
    )
    def test_rejects_a_server_that_isnt_plex_or_is_disabled(
        self, client, seed_servers, plex_connection, server, status, error
    ):
        seed_servers(server)

        resp = client.post(LIBRARY_URL, json={"library_id": "2", "prefs": [CREDITS]})

        assert resp.status_code == status
        assert error in resp.get_json()["error"]
        plex_connection.put.assert_not_called()

    def test_unknown_server_is_404(self, client, seed_servers, plex_connection):
        seed_servers(plex_server_entry())

        resp = client.post("/api/servers/nope/plex-library-markers", json={"library_id": "2", "prefs": [CREDITS]})

        assert resp.status_code == 404
        plex_connection.put.assert_not_called()

    def test_plexs_refusal_is_reported_not_raised(self, client, seed_servers, plex_connection):
        seed_servers(plex_server_entry())
        plex_connection.put.side_effect = RuntimeError("(400) bad_request")

        resp = client.post(LIBRARY_URL, json={"library_id": "2", "prefs": [CREDITS]})

        assert resp.status_code == 200
        assert resp.get_json() == {"ok": False, "error": "(400) bad_request"}

    def test_intro_on_a_movie_library_is_refused_by_plex_side_check(self, client, seed_servers, plex_connection):
        seed_servers(plex_server_entry())

        resp = client.post(LIBRARY_URL, json={"library_id": "1", "prefs": [INTRO]})

        assert resp.get_json() == {"ok": False, "error": "library 1 has no intro detection: only TV libraries do"}
        plex_connection.put.assert_not_called()


class TestServerWideNever:
    @pytest.mark.parametrize(
        ("types", "query"),
        [
            (["intro", "credits"], "GenerateIntroMarkerBehavior=never&GenerateCreditsMarkerBehavior=never"),
            (["credits"], "GenerateCreditsMarkerBehavior=never"),
            (["intro"], "GenerateIntroMarkerBehavior=never"),
        ],
        ids=["both", "credits-only", "intro-only"],
    )
    def test_puts_exactly_the_types_in_scope_to_never(self, client, seed_servers, plex_connection, types, query):
        seed_servers(plex_server_entry())

        resp = client.post(NEVER_URL, json={"types": types})

        assert resp.status_code == 200
        assert resp.get_json() == {"ok": True, "types": types}
        plex_connection.put.assert_called_once_with(f"/:/prefs?{query}")

    @pytest.mark.parametrize(
        "body",
        [{"types": []}, {"types": "intro"}, {"types": ["recap"]}, {"types": ["intro", 1]}, {}, {"library_id": "2"}],
        ids=["no-types", "not-a-list", "unknown-type", "not-text", "empty", "the-turn-on-body"],
    )
    def test_rejects_a_malformed_body(self, client, seed_servers, plex_connection, body):
        seed_servers(plex_server_entry())

        resp = client.post(NEVER_URL, json=body)

        assert resp.status_code == 400
        assert resp.get_json()["ok"] is False
        plex_connection.put.assert_not_called()

    @pytest.mark.parametrize(
        ("server", "status", "error"),
        [
            (JELLYFIN_ENTRY, 400, "This server isn't Plex. Marker settings only apply to Plex."),
            ({**plex_server_entry(), "enabled": False}, 409, "is disabled"),
            (plex_server_entry(enabled=False), 400, "Intro & Credits is off for this server"),
        ],
        ids=["not-plex", "disabled-server", "intro-and-credits-off"],
    )
    def test_rejects_a_server_the_row_could_not_show_for(
        self, client, seed_servers, plex_connection, server, status, error
    ):
        seed_servers(server)

        resp = client.post(NEVER_URL, json={"types": ["intro", "credits"]})

        assert resp.status_code == status
        assert error in resp.get_json()["error"]
        plex_connection.put.assert_not_called()

    def test_unknown_server_is_404(self, client, seed_servers, plex_connection):
        seed_servers(plex_server_entry())

        resp = client.post("/api/servers/nope/plex-marker-detection", json={"types": ["intro"]})

        assert resp.status_code == 404
        plex_connection.put.assert_not_called()

    def test_plexs_refusal_is_reported_not_raised(self, client, seed_servers, plex_connection):
        seed_servers(plex_server_entry())
        plex_connection.put.side_effect = RuntimeError("(401) unauthorized")

        resp = client.post(NEVER_URL, json={"types": ["credits"]})

        assert resp.status_code == 200
        assert resp.get_json() == {"ok": False, "error": "(401) unauthorized"}
