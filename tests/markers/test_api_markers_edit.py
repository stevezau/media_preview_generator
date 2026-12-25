"""The Inspector editor's write API: save + lock + publish now, and unlock.

`POST /api/markers/item/markers` and `DELETE /api/markers/item/markers`. The publish itself is
covered in test_publish_now.py; here the contract is the request shape, the refusals, what reaches `publish_now`, and
the per-server answer the editor renders.
"""

from __future__ import annotations

import pytest

from media_preview_generator.markers import pipeline
from media_preview_generator.markers.decide import DecisionStatus
from media_preview_generator.markers.models import Marker, MarkerType
from media_preview_generator.markers.outcomes import ServerStatus
from media_preview_generator.markers.pipeline import PUBLISH_NOW_DB_WAIT_S
from media_preview_generator.markers.publishers.emby import (
    CREDITS_BEFORE_END_NOTE,
    ONE_CREDITS_SPAN_NOTE,
    ONE_CREDITS_START_NOTE,
)
from media_preview_generator.markers.store import LOCKED_BY_USER, UNLOCKED_PENDING, get_marker_store
from media_preview_generator.servers.emby import EmbyServer, clear_catalog_cache
from media_preview_generator.web.routes.api_markers import _EDITOR_RESULTS
from tests.markers.conftest import api_headers as _api_headers
from tests.markers.fakes import (
    EDITOR_DURATION_MS,
    EDITOR_PLEX_TOKEN,
    editor_server,
    publish_row,
    save_markers,
)

T = MarkerType
DUR = EDITOR_DURATION_MS
_server = editor_server
_row = publish_row
_save = save_markers


SHARED_FLASK_APP = "signed_in"


@pytest.fixture(autouse=True)
def emby_features(monkeypatch):
    """What the Emby server's Bridge plugin says it can do, without asking a server. A test adds to it."""
    clear_catalog_cache()
    features = ["markers"]
    monkeypatch.setattr(EmbyServer, "get_bridge_info_cached", lambda _self: {"features": features})
    return features


def _unwritable_config(monkeypatch):
    import media_preview_generator.web.config_health as config_health

    monkeypatch.setattr(
        config_health, "probe_config_health", lambda config_dir: {"writable": False, "detail": "ro", "hint": "fix"}
    )


@pytest.fixture
def only_plex_and_emby(servers):
    """The two servers that can't show a recap or a preview, so those types have no owner that shows them."""
    from media_preview_generator.web.settings_manager import get_settings_manager

    entries = [e for e in servers if e["id"] != "jf-1"]
    get_settings_manager().set("media_servers", entries)
    return entries


class TestSaveRefusals:
    def test_a_body_that_is_not_an_object_is_refused(self, client, servers):
        resp = client.post("/api/markers/item/markers", headers=_api_headers(), json=[1])
        assert resp.status_code == 400

    def test_a_request_with_neither_path_nor_item_is_refused(self, client, servers):
        resp = client.post("/api/markers/item/markers", headers=_api_headers(), json={"markers": []})
        assert resp.status_code == 400
        assert resp.get_json()["error"] == "Give path, or server_id and item_id"

    def test_a_path_outside_every_server_library_is_refused(self, client, servers, tmp_path):
        resp = _save(client, str(tmp_path / "outside.mkv"), [{"type": "intro", "start_ms": 0, "end_ms": 5_000}])
        assert resp.status_code == 400
        assert resp.get_json()["error"] == "That path isn't a file in any server library."

    def test_an_unknown_server_id_is_a_404(self, client, servers):
        resp = client.post(
            "/api/markers/item/markers",
            headers=_api_headers(),
            json={"server_id": "nope", "item_id": "1", "markers": []},
        )
        assert resp.status_code == 404

    def test_an_item_id_that_is_not_shaped_like_that_servers_ids_is_refused(self, client, servers):
        resp = client.post(
            "/api/markers/item/markers",
            headers=_api_headers(),
            json={"server_id": "plex-1", "item_id": "abc", "markers": []},
        )
        assert resp.status_code == 400
        assert resp.get_json()["error"] == "item_id isn't an item id this server uses"

    def test_a_file_that_was_never_analysed_is_refused_with_a_reason_the_ui_can_act_on(self, client, servers, episode):
        resp = _save(client, episode, [{"type": "intro", "start_ms": 0, "end_ms": 5_000}])
        assert resp.status_code == 409
        assert resp.get_json()["reason"] == "not_analysed"

    @pytest.mark.parametrize(
        ("markers", "expected"),
        [
            ([], "markers must be a non-empty list of {type, start_ms, end_ms}"),
            ("intro", "markers must be a non-empty list of {type, start_ms, end_ms}"),
            ([{"start_ms": 0, "end_ms": 5}], "type must be one of intro, credits, recap, preview"),
            ([{"type": "chapter", "start_ms": 0, "end_ms": 5}], "type must be one of intro, credits, recap, preview"),
            (
                [{"type": "intro", "start_ms": "0", "end_ms": 5}],
                "intro: start_ms must be a whole number of milliseconds",
            ),
            (
                [{"type": "intro", "start_ms": True, "end_ms": 5}],
                "intro: start_ms must be a whole number of milliseconds",
            ),
        ],
    )
    def test_a_markers_list_it_cannot_save_from_is_refused(self, client, servers, known, episode, markers, expected):
        resp = _save(client, episode, markers)
        assert resp.status_code == 400
        assert resp.get_json()["error"] == expected

    @pytest.mark.parametrize(
        ("start", "end", "expected"),
        [
            (-1, 5_000, "inside the file"),
            (DUR, DUR, "inside the file"),
            (0, DUR + 2_001, "inside the file"),
            (30_000, 30_000, "end after it starts"),
            (30_000, 29_999, "end after it starts"),
        ],
    )
    def test_the_two_bounds_a_user_marker_keeps(self, client, servers, known, episode, start, end, expected):
        """Inside the file, and ending after it starts -- those two, and no others."""
        resp = _save(client, episode, [{"type": "intro", "start_ms": start, "end_ms": end}])
        assert resp.status_code == 400
        assert expected in resp.get_json()["error"]

    def test_a_file_that_changed_on_disk_is_refused_before_anything_is_saved(self, client, servers, known, episode):
        """Its stored duration describes the old file, so the bounds would be checked against the wrong length."""
        with open(episode, "wb") as fh:
            fh.write(b"y" * 300)
        resp = _save(client, episode, [{"type": "intro", "start_ms": 0, "end_ms": 5_000}])
        assert resp.status_code == 409
        assert resp.get_json()["reason"] == "file_changed"
        assert get_marker_store().get_markers(known.id) == {}

    @pytest.mark.parametrize(
        "entry",
        [
            {"type": "recap", "start_ms": 1_000, "end_ms": 20_000},
            {"type": "preview", "start_ms": 1_300_000, "end_ms": 1_310_000},
        ],
        ids=["recap", "preview"],
    )
    def test_a_type_no_enabled_owner_can_show_is_refused(self, client, only_plex_and_emby, known, episode, entry):
        resp = _save(client, episode, [entry])
        assert resp.status_code == 400
        assert entry["type"] in resp.get_json()["error"]
        assert get_marker_store().get_markers(known.id) == {}  # nothing was saved before the refusal

    def test_the_same_type_is_accepted_once_a_jellyfin_that_shows_it_is_on(
        self, client, servers, known, episode, published
    ):
        """The refusal is about the owners, not the type: Jellyfin shows recaps and previews."""
        resp = _save(client, episode, [{"type": "preview", "start_ms": 1_300_000, "end_ms": 1_310_000}])
        assert resp.status_code == 200

    def test_no_server_with_intro_and_credits_on_is_refused(self, app, client, media, known, episode):
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().set("media_servers", [_server("plex-1", "plex", media, markers=False)])
        resp = _save(client, episode, [{"type": "intro", "start_ms": 0, "end_ms": 5_000}])
        assert resp.status_code == 409
        assert resp.get_json()["reason"] == "no_marker_owner"


class TestSaveAccepts:
    @pytest.mark.parametrize(
        ("markers", "kind"),
        [
            ([{"type": "intro", "start_ms": 0, "end_ms": 2_000}], "a 2 s intro (under the 3 s minimum)"),
            ([{"type": "intro", "start_ms": 900_000, "end_ms": 950_000}], "an intro past the first 35 %"),
            ([{"type": "credits", "start_ms": 10_000, "end_ms": 60_000}], "credits in the first minute"),
            ([{"type": "intro", "start_ms": 0, "end_ms": 400_000}], "an intro over the 300 s cap"),
        ],
    )
    def test_the_bounds_that_only_catch_a_wrong_source_do_not_apply_to_the_user(
        self, client, servers, known, episode, published, markers, kind
    ):
        resp = _save(client, episode, markers)
        assert resp.status_code == 200, kind
        assert resp.get_json()["markers"][markers[0]["type"]][0]["locked"] is True

    @pytest.mark.parametrize("end", [None, "missing"])
    def test_no_end_means_the_marker_runs_to_the_end_of_the_file(self, client, servers, known, episode, published, end):
        entry = {"type": "credits", "start_ms": 1_290_000}
        if end is None:
            entry["end_ms"] = None
        resp = _save(client, episode, [entry])
        assert resp.status_code == 200
        assert resp.get_json()["markers"]["credits"][0]["end_ms"] == DUR

    def test_an_end_a_couple_of_seconds_past_the_file_is_clamped_like_any_candidate(
        self, client, servers, known, episode, published
    ):
        resp = _save(client, episode, [{"type": "credits", "start_ms": 1_290_000, "end_ms": DUR + 2_000}])
        assert resp.status_code == 200
        assert resp.get_json()["markers"]["credits"][0]["end_ms"] == DUR


class TestSeveralSpansOfOneType:
    def test_post_two_credits_spans_saves_both(self, client, servers, known, episode, published):
        resp = _save(
            client,
            episode,
            [
                {"type": "credits", "start_ms": 1_000_000, "end_ms": 1_100_000},
                {"type": "credits", "start_ms": 1_200_000, "end_ms": None},
            ],
        )
        assert resp.status_code == 200
        spans = resp.get_json()["markers"]["credits"]
        assert [(s["start_ms"], s["end_ms"], s["locked"]) for s in spans] == [
            (1_000_000, 1_100_000, True),
            (1_200_000, DUR, True),
        ]
        stored = get_marker_store().get_markers(known.id)[T.CREDITS]
        assert [(m.start_ms, m.end_ms) for m in stored] == [(1_000_000, 1_100_000), (1_200_000, DUR)]

    def test_post_overlapping_credits_is_400(self, client, servers, known, episode, published):
        resp = _save(
            client,
            episode,
            [
                {"type": "credits", "start_ms": 1_000_000, "end_ms": 1_150_000},
                {"type": "credits", "start_ms": 1_100_000, "end_ms": 1_200_000},
            ],
        )
        assert resp.status_code == 400
        assert resp.get_json()["error"] == "Couldn't save the markers: credits sections overlap"
        assert T.CREDITS not in get_marker_store().get_locked(known.id)

    def test_post_two_intros_is_still_400(self, client, servers, known, episode, published):
        resp = _save(
            client,
            episode,
            [
                {"type": "intro", "start_ms": 0, "end_ms": 5_000},
                {"type": "intro", "start_ms": 10_000, "end_ms": 20_000},
            ],
        )
        assert resp.status_code == 400
        assert resp.get_json()["error"] == "Couldn't save the markers: intro can have only one section"


class TestSaveStoresAndPublishes:
    def test_the_save_is_stored_and_locked_before_any_server_is_asked(
        self, client, servers, known, episode, monkeypatch
    ):
        """The request that publishes must not be able to lose the edit."""
        seen = {}

        def capture(path, **kwargs):
            store = get_marker_store()
            seen["locked"] = store.get_locked(known.id)
            seen["reason"] = store.get_decisions(known.id)[T.INTRO].reason
            return []

        monkeypatch.setattr(pipeline, "publish_now", capture)
        resp = _save(client, episode, [{"type": "intro", "start_ms": 5_000, "end_ms": 35_000}])
        assert resp.status_code == 200
        assert seen["locked"] == {T.INTRO: (Marker(T.INTRO, 5_000, 35_000, ("user",), locked=True),)}
        assert seen["reason"] == LOCKED_BY_USER

    def test_the_publish_runs_on_a_registry_whose_servers_cannot_hold_the_request(
        self, client, servers, known, episode, published
    ):
        _save(client, episode, [{"type": "intro", "start_ms": 5_000, "end_ms": 35_000}])
        [call] = published.calls
        assert call["path"] == episode
        timeouts = {cfg.id: cfg.timeout for cfg in call["registry"].configs()}
        assert timeouts == {sid: pipeline.PUBLISH_NOW_SERVER_TIMEOUT_S for sid in ("plex-1", "jf-1", "emby-1")}

    def test_a_save_that_publishes_nothing_still_answers_200_with_the_stored_marker(
        self, client, servers, known, episode, published
    ):
        published.rows = [_row("plex-1", "plex", "failed", "Can't reach this server")]
        resp = _save(client, episode, [{"type": "intro", "start_ms": 5_000, "end_ms": 35_000}])
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["markers"]["intro"] == [
            {
                "start_ms": 5_000,
                "end_ms": 35_000,
                "decided_by": ["user"],
                "locked": True,
                "locked_at": body["markers"]["intro"][0]["locked_at"],
            }
        ]
        assert body["markers"]["intro"][0]["locked_at"]
        assert body["servers"][0]["result"] == "failed"

    def test_the_editors_words_cover_every_publish_outcome_there_is(self):
        """A new ServerStatus with no entry would leak the job's own `markers_*` wording into the editor."""
        assert set(_EDITOR_RESULTS) == {s.value for s in ServerStatus}

    @pytest.mark.parametrize(
        ("status", "word"),
        [
            (ServerStatus.WRITTEN, "written"),
            (ServerStatus.UP_TO_DATE, "unchanged"),
            (ServerStatus.WAITING, "waiting"),
            # plex-1 has Intro & Credits on, so a skipped row is a server that couldn't take the markers, not one
            # that is off (see test_an_enabled_server_that_could_not_take_the_markers_is_reported_as_failed).
            (ServerStatus.SKIPPED, "failed"),
            (ServerStatus.NONE, "nothing_to_publish"),
            (ServerStatus.FAILED, "failed"),
        ],
        ids=lambda value: getattr(value, "value", value),
    )
    def test_every_publish_outcome_reaches_the_editor_in_its_own_words(
        self, client, servers, known, episode, published, status, word
    ):
        published.rows = [_row("plex-1", "plex", status.value, "why")]
        resp = _save(client, episode, [{"type": "intro", "start_ms": 5_000, "end_ms": 35_000}])
        assert resp.get_json()["servers"][0] == {
            "server_id": "plex-1",
            "server_name": "PLEX-1",
            "server_type": "plex",
            "result": word,
            "message": "why",
            "can_show": ["intro", "credits"],
            "cant_show": [],
            "notes": [],
            "replaced_own": [],
        }

    @pytest.mark.parametrize(
        "message",
        [
            "Can't reach this Jellyfin server",
            "Install the Media Preview Bridge plugin",
            "Confirm the Plex database write to turn this on",
        ],
    )
    def test_an_enabled_server_that_could_not_take_the_markers_is_reported_as_failed(
        self, client, servers, known, episode, published, message
    ):
        """The editor tells a server with Intro & Credits on that couldn't take the markers (down, no plugin) apart
        from one that is off: the off badge says "Turn on Intro & Credits", which is wrong advice for the first."""
        published.rows = [_row("jf-1", "jellyfin", "markers_skipped", message)]
        resp = _save(client, episode, [{"type": "intro", "start_ms": 5_000, "end_ms": 35_000}])
        row = resp.get_json()["servers"][0]
        assert (row["server_id"], row["result"], row["message"]) == ("jf-1", "failed", message)

    def test_a_server_with_intro_and_credits_off_is_still_reported_as_off(
        self, client, media, known, episode, published
    ):
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().set(
            "media_servers", [_server("plex-1", "plex", media), _server("jf-1", "jellyfin", media, markers=False)]
        )
        published.rows = [
            _row("plex-1", "plex", "markers_skipped", "Can't reach this server"),
            _row("jf-1", "jellyfin", "markers_skipped", "Intro & Credits is off for this server"),
        ]
        resp = _save(client, episode, [{"type": "intro", "start_ms": 5_000, "end_ms": 35_000}])
        assert {r["server_id"]: r["result"] for r in resp.get_json()["servers"]} == {
            "plex-1": "failed",
            "jf-1": "not_enabled",
        }

    def test_the_types_a_lock_took_off_a_server_reach_the_editor_by_name(
        self, client, servers, known, episode, published
    ):
        """The sentence in ``message`` is the same for one type or two, so only this list tells the editor which
        types the lock overrode on a server set to keep its own."""
        row = _row("plex-1", "plex", "markers_written", "1 marker(s). Replaced Plex's own marker.")
        row["replaced_own"] = ["intro"]
        published.rows = [row]

        resp = _save(client, episode, [{"type": "intro", "start_ms": 5_000, "end_ms": 35_000}])

        assert resp.get_json()["servers"][0]["replaced_own"] == ["intro"]

    @pytest.mark.parametrize("mtype", ["recap", "preview"])
    @pytest.mark.parametrize(
        ("server_id", "server_type", "shows_it"),
        [("plex-1", "plex", False), ("emby-1", "emby", False), ("jf-1", "jellyfin", True)],
    )
    def test_a_type_a_server_cannot_show_is_named_per_server(
        self, client, servers, known, episode, published, server_id, server_type, shows_it, mtype
    ):
        """Recap and preview are type-level -- Plex and Emby simply don't have them."""
        published.rows = [_row(server_id, server_type, "markers_written", "1 marker(s)")]
        resp = _save(client, episode, [{"type": mtype, "start_ms": 1_000, "end_ms": 20_000}])
        assert resp.get_json()["servers"][0]["cant_show"] == ([] if shows_it else [mtype])

    @pytest.mark.parametrize(
        ("features", "expected"),
        [([], [{"type": "credits", "field": "end", "note": CREDITS_BEFORE_END_NOTE}]), (["credits_end"], [])],
        ids=["start-only-plugin", "plugin-keeps-the-end"],
    )
    def test_an_edited_credits_end_is_accepted_on_emby_with_the_note_saying_what_emby_does(
        self, client, servers, known, episode, published, emby_features, features, expected
    ):
        """Not a refusal -- published, and the editor says per field what this Emby's plugin does with it."""
        emby_features.extend(features)
        published.rows = [_row("emby-1", "emby", "markers_written", "1 marker(s)")]
        resp = _save(client, episode, [{"type": "credits", "start_ms": 1_200_000, "end_ms": 1_250_000}])
        row = resp.get_json()["servers"][0]
        assert row["result"] == "written"
        assert row["cant_show"] == []
        assert row["notes"] == expected

    @pytest.mark.parametrize(
        ("features", "note"),
        [([], ONE_CREDITS_START_NOTE), (["credits_end"], ONE_CREDITS_SPAN_NOTE)],
        ids=["start-only-plugin", "plugin-keeps-the-end"],
    )
    def test_two_credits_sections_say_which_one_emby_shows(
        self, client, servers, known, episode, published, emby_features, features, note
    ):
        emby_features.extend(features)
        published.rows = [_row("emby-1", "emby", "markers_written", "1 marker(s)")]
        resp = _save(
            client,
            episode,
            [
                {"type": "credits", "start_ms": 1_000_000, "end_ms": 1_100_000},
                {"type": "credits", "start_ms": 1_200_000, "end_ms": None},
            ],
        )
        assert resp.get_json()["servers"][0]["notes"] == [{"type": "credits", "field": "end", "note": note}]

    def test_credits_that_run_to_the_end_carry_no_emby_note(self, client, servers, known, episode, published):
        published.rows = [_row("emby-1", "emby", "markers_written", "1 marker(s)")]
        resp = _save(client, episode, [{"type": "credits", "start_ms": 1_290_000, "end_ms": None}])
        assert resp.get_json()["servers"][0]["notes"] == []

    def test_only_emby_carries_the_credits_end_note(self, client, servers, known, episode, published):
        published.rows = [
            _row("plex-1", "plex", "markers_written", "1 marker(s)"),
            _row("jf-1", "jellyfin", "markers_written", "1 marker(s)"),
        ]
        resp = _save(client, episode, [{"type": "credits", "start_ms": 1_200_000, "end_ms": 1_250_000}])
        assert [r["notes"] for r in resp.get_json()["servers"]] == [[], []]

    def test_a_failure_message_never_carries_a_servers_credentials(self, client, servers, known, episode, published):
        published.rows = [_row("plex-1", "plex", "failed", f"401 for http://x/?X-Plex-Token={EDITOR_PLEX_TOKEN}")]
        resp = _save(client, episode, [{"type": "intro", "start_ms": 5_000, "end_ms": 35_000}])
        assert EDITOR_PLEX_TOKEN not in resp.get_data(as_text=True)


class TestUnlock:
    def _locked(self, client, episode, published):
        return _save(client, episode, [{"type": "intro", "start_ms": 5_000, "end_ms": 35_000}])

    def test_unlock_drops_the_lock_and_publishes_nothing(self, client, servers, known, episode, published):
        self._locked(client, episode, published)
        published.calls.clear()
        resp = client.delete(
            "/api/markers/item/markers", headers=_api_headers(), json={"path": episode, "types": ["intro"]}
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["unlocked"] == ["intro"]
        assert body["markers"] == {}
        assert body["decisions"]["intro"] == {"status": "no_evidence", "reason": UNLOCKED_PENDING}
        assert published.calls == []  # the next run re-decides and re-publishes; this request contacts nobody
        assert get_marker_store().get_locked(known.id) == {}

    def test_unlocking_a_type_that_was_not_locked_changes_nothing(self, client, servers, known, episode, published):
        self._locked(client, episode, published)
        resp = client.delete(
            "/api/markers/item/markers", headers=_api_headers(), json={"path": episode, "types": ["credits"]}
        )
        assert resp.status_code == 200
        assert resp.get_json()["unlocked"] == []
        assert set(get_marker_store().get_locked(known.id)) == {T.INTRO}

    def test_unlocking_one_type_leaves_the_others_locked(self, client, servers, known, episode, published):
        _save(
            client,
            episode,
            [
                {"type": "intro", "start_ms": 5_000, "end_ms": 35_000},
                {"type": "credits", "start_ms": 1_290_000, "end_ms": None},
            ],
        )
        resp = client.delete(
            "/api/markers/item/markers", headers=_api_headers(), json={"path": episode, "types": ["intro"]}
        )
        assert resp.get_json()["markers"]["credits"][0]["locked"] is True
        assert set(get_marker_store().get_locked(known.id)) == {T.CREDITS}

    @pytest.mark.parametrize("types", [None, [], "intro", ["chapter"], [1]])
    def test_a_types_list_it_cannot_read_is_refused(self, client, servers, known, episode, types):
        body = {"path": episode} if types is None else {"path": episode, "types": types}
        resp = client.delete("/api/markers/item/markers", headers=_api_headers(), json=body)
        assert resp.status_code == 400
        assert "types must be a non-empty list" in resp.get_json()["error"]

    def test_unlocking_a_file_that_was_never_analysed_is_refused(self, client, servers, episode):
        resp = client.delete(
            "/api/markers/item/markers", headers=_api_headers(), json={"path": episode, "types": ["intro"]}
        )
        assert resp.status_code == 409
        assert resp.get_json()["reason"] == "not_analysed"

    def test_a_path_outside_every_server_library_is_refused(self, client, servers, tmp_path):
        resp = client.delete(
            "/api/markers/item/markers",
            headers=_api_headers(),
            json={"path": str(tmp_path / "outside.mkv"), "types": ["intro"]},
        )
        assert resp.status_code == 400


# ---------------------------------------------------------------------------
# Adding a marker by hand
# ---------------------------------------------------------------------------

_ADDED = [
    {"type": "intro", "start_ms": 0, "end_ms": 30_000},
    {"type": "credits", "start_ms": DUR - 60_000, "end_ms": None},
    {"type": "recap", "start_ms": 0, "end_ms": 30_000},
    {"type": "preview", "start_ms": DUR - 30_000, "end_ms": None},
]


class TestAddAMarkerByHand:
    """A type detection found nothing for goes through this same route: there is no add route, and none is needed."""

    @pytest.mark.parametrize("entry", _ADDED, ids=lambda entry: entry["type"])
    def test_a_type_with_no_stored_row_at_all_is_saved_and_reads_back(
        self, client, servers, known, episode, published, entry
    ):
        """The claim the feature rests on, proved against the database rather than read off the code."""
        mtype = entry["type"]
        store = get_marker_store()
        assert T(mtype) not in store.get_markers(known.id)
        assert T(mtype) not in store.get_decisions(known.id)

        resp = _save(client, episode, [entry])
        assert resp.status_code == 200

        end = DUR if entry["end_ms"] is None else entry["end_ms"]
        stored = store.get_markers(known.id)[T(mtype)][0]
        assert (stored.start_ms, stored.end_ms, stored.locked) == (entry["start_ms"], end, True)
        decision = store.get_decisions(known.id)[T(mtype)]
        assert decision.status is DecisionStatus.DECIDED
        assert decision.reason == LOCKED_BY_USER
        answered = resp.get_json()["markers"][mtype][0]
        assert (answered["start_ms"], answered["end_ms"], answered["locked"]) == (entry["start_ms"], end, True)

    def test_adding_one_type_leaves_a_type_already_decided_alone(self, client, servers, known, episode, published):
        store = get_marker_store()
        store.save_user_markers(known.id, [Marker(T.INTRO, 11_000, 37_000, ("chapters",))], settings_fingerprint="fp")

        resp = _save(client, episode, [{"type": "credits", "start_ms": DUR - 60_000, "end_ms": None}])
        assert resp.status_code == 200
        markers = store.get_markers(known.id)
        assert (markers[T.INTRO][0].start_ms, markers[T.INTRO][0].end_ms) == (11_000, 37_000)
        # Every stored marker comes back, not only the one just sent, so the Inspector keeps the untouched type.
        assert set(resp.get_json()["markers"]) == {"intro", "credits"}


JOB_RUNNING = "A job is working on this file. Try again when it finishes."


@pytest.fixture
def redetects(monkeypatch):
    """Replaces ``submit_redetect``: records the paths and what the store held for each when it was called."""
    from media_preview_generator.markers import triggers

    calls = []

    def fake(path):
        store = get_marker_store()
        rec = store.get_file(path)
        calls.append({"path": path, "use_ours": store.is_use_ours(rec.id) if rec else None, "known": rec is not None})
        return "job-9"

    monkeypatch.setattr(triggers, "submit_redetect", fake)
    return calls


@pytest.fixture
def busy(monkeypatch):
    """``active_job_for`` answers with a running job for every path (or None when ``.job`` is cleared)."""
    from media_preview_generator.web.routes import api_inspector

    state = type("State", (), {"job": {"id": "j1", "kind": "intro_credits", "status": "running"}})()
    monkeypatch.setattr(api_inspector, "active_job_for", lambda path: state.job)
    return state


def _post(client, url, body):
    return client.post(url, headers=_api_headers(), json=body)


@pytest.mark.parametrize("url", ["/api/markers/item/use-ours", "/api/markers/item/forget"])
class TestResetRoutesRefuse:
    def test_a_request_without_a_token_is_401(self, app, url):
        resp = app.test_client().post(url, json={}, headers={"Content-Type": "application/json"})
        assert resp.status_code == 401

    @pytest.mark.parametrize("body", [[1], {}, {"path": 5}, {"path": ""}], ids=["list", "no-path", "int", "empty"])
    def test_a_body_without_a_file_path_is_400(self, client, servers, redetects, url, body):
        assert _post(client, url, {**body, "on": True} if isinstance(body, dict) else body).status_code == 400
        assert redetects == []

    def test_a_path_outside_every_library_is_400(self, client, servers, redetects, url, tmp_path):
        resp = _post(client, url, {"path": str(tmp_path / "outside.mkv"), "on": True})
        assert resp.status_code == 400
        assert resp.get_json()["error"] == "That path isn't a file in any server library."

    def test_a_file_markers_db_doesnt_know_is_409(self, client, servers, redetects, url, episode):
        resp = _post(client, url, {"path": episode, "on": True})
        assert resp.status_code == 409
        assert resp.get_json()["error"] == FILE_NOT_CHECKED_TEXT
        assert redetects == []

    def test_an_unwritable_config_folder_is_503(self, client, servers, known, redetects, url, episode, monkeypatch):
        _unwritable_config(monkeypatch)
        assert _post(client, url, {"path": episode, "on": True}).status_code == 503
        assert redetects == []
        assert get_marker_store().is_use_ours(known.id) is False

    def test_a_file_a_job_is_working_on_is_409_and_changes_nothing(
        self, client, servers, known, redetects, busy, url, episode
    ):
        store = get_marker_store()
        store.lock_marker(known.id, (Marker(T.INTRO, 1000, 30_000, ("user",), locked=True),))

        resp = _post(client, url, {"path": episode, "on": True})

        assert resp.status_code == 409
        assert resp.get_json()["error"] == JOB_RUNNING
        assert redetects == []
        assert store.is_use_ours(known.id) is False
        assert T.INTRO in store.get_markers(known.id)


FILE_NOT_CHECKED_TEXT = "Intro & Credits hasn't checked this file yet. Click Check Intro & Credits now first."


class TestUseOursRoute:
    URL = "/api/markers/item/use-ours"

    @pytest.mark.parametrize("on", [None, "yes", 1, 0, "true"], ids=["none", "str", "one", "zero", "str-true"])
    def test_on_must_be_true_or_false(self, client, servers, known, redetects, episode, on):
        resp = _post(client, self.URL, {"path": episode, "on": on})
        assert resp.status_code == 400
        assert resp.get_json()["error"] == "on must be true or false"
        assert get_marker_store().is_use_ours(known.id) is False
        assert redetects == []

    def test_a_missing_on_is_400_too(self, client, servers, known, redetects, episode):
        assert _post(client, self.URL, {"path": episode}).status_code == 400

    def test_on_sets_the_flag_before_the_re_detect_is_queued(self, client, servers, known, redetects, episode):
        resp = _post(client, self.URL, {"path": episode, "on": True})

        assert resp.status_code == 202
        assert resp.get_json() == {"use_ours": True, "job_id": "job-9"}
        assert redetects == [{"path": episode, "use_ours": True, "known": True}]
        assert get_marker_store().is_use_ours(known.id) is True

    def test_off_clears_the_flag_and_starts_no_job(self, client, servers, known, redetects, episode):
        get_marker_store().set_use_ours(known.id, True)

        resp = _post(client, self.URL, {"path": episode, "on": False})

        assert resp.status_code == 200
        assert resp.get_json() == {"use_ours": False}
        assert get_marker_store().is_use_ours(known.id) is False
        assert redetects == []

    def test_off_is_allowed_while_a_job_is_working_on_the_file(self, client, servers, known, redetects, busy, episode):
        get_marker_store().set_use_ours(known.id, True)

        resp = _post(client, self.URL, {"path": episode, "on": False})

        assert resp.status_code == 200
        assert get_marker_store().is_use_ours(known.id) is False

    def test_the_job_is_a_forced_re_detect_of_the_file(self, client, servers, known, created, episode):
        resp = _post(client, self.URL, {"path": episode, "on": True})

        assert resp.status_code == 202
        assert [(c["file_paths"], c["force"]) for c in created] == [([episode], True)]


class TestForgetRoute:
    URL = "/api/markers/item/forget"

    def test_it_clears_the_answer_and_queues_a_re_detect(self, client, servers, known, redetects, episode):
        store = get_marker_store()
        store.lock_marker(known.id, (Marker(T.INTRO, 1000, 30_000, ("user",), locked=True),))
        store.set_use_ours(known.id, True)

        resp = _post(client, self.URL, {"path": episode})

        assert resp.status_code == 202
        assert resp.get_json() == {"job_id": "job-9"}
        assert (store.get_markers(known.id), store.get_decisions(known.id)) == ({}, {})
        # Cleared before the job is queued, and the preference stays.
        assert redetects == [{"path": episode, "use_ours": True, "known": True}]
        assert store.get_file(episode) is not None


class _FakePublisher:
    def __init__(self, answer):
        self.answer = answer
        self.calls = []

    def remove_server_markers(self, item_id, types, *, previous=None):
        self.calls.append({"item_id": item_id, "types": list(types), "previous": previous})
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture
def removal(monkeypatch):
    """Replaces the lookup of Plex servers showing their own markers and the publisher built for each."""
    from media_preview_generator.markers import inspect
    from media_preview_generator.markers.publishers import factory

    class Setup:
        targets = []
        publishers = {}
        asked = []
        built_with = []

    def fake_targets(path, *, registry, store, server_id=None):
        Setup.asked.append(server_id)
        return Setup.targets

    Setup.targets, Setup.publishers, Setup.asked, Setup.built_with = [], {}, [], []
    monkeypatch.setattr(inspect, "own_marker_targets", fake_targets)

    def publisher_for(server, cfg, **kwargs):
        Setup.built_with.append(kwargs)
        return Setup.publishers[cfg.id]

    monkeypatch.setattr(factory, "publisher_for", publisher_for)

    def add(sid, name, answer, *, previous=None, has_record=True):
        cfg = type("Cfg", (), {"id": sid, "name": name})()
        Setup.targets.append(
            inspect.OwnMarkerTarget(cfg, object(), f"item-{sid}", frozenset({T.INTRO}), previous or [], has_record)
        )
        Setup.publishers[sid] = _FakePublisher(answer)
        return Setup.publishers[sid]

    Setup.add = staticmethod(add)
    return Setup


class TestRemoveServerMarkersRoute:
    URL = "/api/markers/item/remove-server-markers"

    def test_a_request_without_a_token_is_401(self, app):
        resp = app.test_client().post(self.URL, json={}, headers={"Content-Type": "application/json"})
        assert resp.status_code == 401

    def test_a_path_outside_every_library_is_400(self, client, servers, removal, tmp_path):
        assert _post(client, self.URL, {"path": str(tmp_path / "x.mkv")}).status_code == 400

    def test_a_server_id_that_is_not_text_is_400(self, client, servers, known, removal, episode):
        assert _post(client, self.URL, {"path": episode, "server_id": 5}).status_code == 400

    def test_a_file_never_checked_is_409(self, client, servers, removal, episode):
        resp = _post(client, self.URL, {"path": episode})
        assert resp.status_code == 409
        assert resp.get_json()["error"] == FILE_NOT_CHECKED_TEXT

    def test_a_file_a_job_is_working_on_is_409(self, client, servers, known, removal, busy, redetects, episode):
        removal.add("plex-1", "Plex", frozenset({T.INTRO}))
        resp = _post(client, self.URL, {"path": episode})
        assert resp.status_code == 409
        assert resp.get_json()["error"] == JOB_RUNNING
        assert removal.publishers["plex-1"].calls == []
        assert redetects == []

    def test_a_removal_hands_the_publisher_what_this_app_sent_and_queues_a_job(
        self, client, servers, known, removal, redetects, episode
    ):
        sent = [Marker(T.CREDITS, 5_000, 9_000, ("chapters",))]
        pub = removal.add("plex-1", "Plex", frozenset({T.INTRO}), previous=sent)

        resp = _post(client, self.URL, {"path": episode, "server_id": "plex-1"})

        assert resp.status_code == 202
        assert resp.get_json() == {
            "job_id": "job-9",
            "results": [
                {
                    "server_id": "plex-1",
                    "server_name": "Plex",
                    "removed": ["intro"],
                    "message": "Removed Plex's own intro markers.",
                }
            ],
        }
        assert pub.calls == [{"item_id": "item-plex-1", "types": [T.INTRO], "previous": sent}]
        assert removal.asked == ["plex-1"]
        assert [c["path"] for c in redetects] == [episode]
        # The request waits on it, so a busy Plex database holds a web thread no longer than the Inspector's publish.
        assert [kw["db_timeout_s"] for kw in removal.built_with] == [PUBLISH_NOW_DB_WAIT_S]

    def test_a_record_of_sending_nothing_still_removes_and_queues_a_job(
        self, client, servers, known, removal, redetects, episode
    ):
        pub = removal.add("plex-1", "Plex", frozenset({T.INTRO}), previous=[], has_record=True)

        resp = _post(client, self.URL, {"path": episode})

        assert resp.status_code == 202
        assert resp.get_json()["job_id"] == "job-9"
        assert pub.calls == [{"item_id": "item-plex-1", "types": [T.INTRO], "previous": []}]
        assert [c["path"] for c in redetects] == [episode]

    def test_a_server_with_no_record_is_skipped_and_nothing_is_asked_of_it(
        self, client, servers, known, removal, redetects, episode
    ):
        pub = removal.add("plex-1", "Plex", frozenset({T.INTRO}), has_record=False)

        resp = _post(client, self.URL, {"path": episode})

        assert resp.status_code == 202
        assert resp.get_json() == {
            "job_id": None,
            "results": [
                {
                    "server_id": "plex-1",
                    "server_name": "Plex",
                    "removed": [],
                    "message": (
                        "This app has no record of what it sent Plex for this file, so it can't tell its markers "
                        "from Plex's. Nothing was removed."
                    ),
                }
            ],
        }
        assert pub.calls == []
        assert redetects == []

    def test_without_a_server_id_every_target_is_asked(self, client, servers, known, removal, redetects, episode):
        removal.add("plex-1", "Plex", frozenset({T.INTRO}))
        removal.add("plex-2", "Plex 2", frozenset())

        resp = _post(client, self.URL, {"path": episode})

        assert resp.status_code == 202
        assert removal.asked == [None]
        assert [r["removed"] for r in resp.get_json()["results"]] == [["intro"], []]
        assert len(redetects) == 1

    def test_nothing_removed_queues_no_job(self, client, servers, known, removal, redetects, episode):
        removal.add("plex-1", "Plex", frozenset())

        resp = _post(client, self.URL, {"path": episode})

        assert resp.status_code == 202
        body = resp.get_json()
        assert body["job_id"] is None
        assert body["results"][0]["message"] == "Plex had no markers of its own to remove."
        assert redetects == []

    def test_no_server_showing_its_own_markers_is_an_empty_answer(
        self, client, servers, known, removal, redetects, episode
    ):
        resp = _post(client, self.URL, {"path": episode})
        assert resp.status_code == 202
        assert resp.get_json() == {"job_id": None, "results": []}

    def test_unconfirmed_writes_on_the_only_server_is_409(self, client, servers, known, removal, redetects, episode):
        from media_preview_generator.markers.publishers.base import Capability, PublishError

        text = "Plex's database writes aren't confirmed. Confirm them on the Servers page first."
        removal.add("plex-1", "Plex", PublishError(text, state=Capability.NEEDS_CONFIRMATION))

        resp = _post(client, self.URL, {"path": episode})

        assert resp.status_code == 409
        assert resp.get_json()["error"] == text
        assert resp.get_json()["results"][0]["message"] == text
        assert redetects == []

    def test_unconfirmed_writes_on_one_of_two_servers_is_a_row_message(
        self, client, servers, known, removal, redetects, episode
    ):
        from media_preview_generator.markers.publishers.base import Capability, PublishError

        removal.add("plex-1", "Plex", PublishError("not confirmed", state=Capability.NEEDS_CONFIRMATION))
        removal.add("plex-2", "Plex 2", frozenset({T.INTRO}))

        resp = _post(client, self.URL, {"path": episode})

        assert resp.status_code == 202
        rows = resp.get_json()["results"]
        assert (rows[0]["message"], rows[0]["removed"], rows[1]["removed"]) == ("not confirmed", [], ["intro"])
        assert len(redetects) == 1

    @pytest.mark.parametrize("why", ["old-node", "item-not-in-plex", "unexpected"])
    def test_the_only_server_failing_is_409_with_its_message(
        self, client, servers, known, removal, redetects, episode, why
    ):
        from media_preview_generator.markers.publishers.base import Capability, ItemNotFoundError
        from media_preview_generator.markers.publishers.plex_remote import AgentError

        old_node = "Update the Plex database node to 1.2.3 to remove Plex's markers."
        missing = "Plex item 7 not found in the database"
        error, message = {
            "old-node": (AgentError(old_node, state=Capability.PLUGIN_OUTDATED), old_node),
            "item-not-in-plex": (ItemNotFoundError(missing), missing),
            # An unexpected error's own text can hold paths or credentials: the answer points at the log instead.
            "unexpected": (RuntimeError("secret"), "Couldn't remove Plex's markers: see the container log."),
        }[why]
        removal.add("plex-1", "Plex", error)

        resp = _post(client, self.URL, {"path": episode})

        assert resp.status_code == 409
        assert resp.get_json()["error"] == message
        assert resp.get_json()["results"][0]["message"] == message
        assert "secret" not in resp.get_data(as_text=True)
        assert redetects == []

    def test_a_server_no_publisher_can_be_built_for_is_left_out(
        self, client, servers, known, removal, redetects, episode
    ):
        removal.add("plex-1", "Plex", frozenset({T.INTRO}))
        removal.publishers["plex-1"] = None

        resp = _post(client, self.URL, {"path": episode})

        assert resp.status_code == 202
        assert resp.get_json() == {"job_id": None, "results": []}
        assert redetects == []

    def test_every_server_failing_is_409_with_the_rows(self, client, servers, known, removal, redetects, episode):
        from media_preview_generator.markers.publishers.base import Capability, ItemNotFoundError, PublishError

        removal.add("plex-1", "Plex", PublishError("not confirmed", state=Capability.NEEDS_CONFIRMATION))
        removal.add("plex-2", "Plex 2", ItemNotFoundError("Plex item 7 not found in the database"))

        resp = _post(client, self.URL, {"path": episode})

        assert resp.status_code == 409
        body = resp.get_json()
        assert [r["message"] for r in body["results"]] == ["not confirmed", "Plex item 7 not found in the database"]
        assert body["error"]
        assert redetects == []

    def test_one_failing_and_one_with_nothing_of_its_own_is_still_202(
        self, client, servers, known, removal, redetects, episode
    ):
        from media_preview_generator.markers.publishers.base import ItemNotFoundError

        removal.add("plex-1", "Plex", ItemNotFoundError("Plex item 7 not found in the database"))
        removal.add("plex-2", "Plex 2", frozenset())

        resp = _post(client, self.URL, {"path": episode})

        assert resp.status_code == 202
        assert resp.get_json()["job_id"] is None


class TestSaveAndUnlockFailures:
    INTRO = [{"type": "intro", "start_ms": 5_000, "end_ms": 35_000}]

    def test_a_save_with_an_unwritable_config_folder_is_503_and_stores_nothing(
        self, client, servers, known, episode, published, monkeypatch
    ):
        _unwritable_config(monkeypatch)

        resp = _save(client, episode, self.INTRO)

        assert resp.status_code == 503
        store = get_marker_store()
        assert (store.get_markers(known.id), store.get_locked(known.id)) == ({}, {})
        assert published.calls == []

    def test_an_unlock_with_an_unwritable_config_folder_is_503_and_keeps_the_lock(
        self, client, servers, known, episode, published, monkeypatch
    ):
        _save(client, episode, self.INTRO)
        _unwritable_config(monkeypatch)

        resp = client.delete(
            "/api/markers/item/markers", headers=_api_headers(), json={"path": episode, "types": ["intro"]}
        )

        assert resp.status_code == 503
        assert set(get_marker_store().get_locked(known.id)) == {T.INTRO}

    @pytest.mark.parametrize(
        ("error", "reason"),
        [(pipeline.FileNotAnalysedError, "not_analysed"), (pipeline.FileChangedError, "file_changed")],
        ids=["not-analysed", "changed"],
    )
    def test_a_publish_refused_after_the_save_is_409_and_keeps_the_edit(
        self, client, servers, known, episode, monkeypatch, error, reason
    ):
        def refuse(_path, **_kwargs):
            raise error

        monkeypatch.setattr(pipeline, "publish_now", refuse)

        resp = _save(client, episode, self.INTRO)

        assert resp.status_code == 409
        assert resp.get_json()["reason"] == reason
        assert set(get_marker_store().get_locked(known.id)) == {T.INTRO}

    @pytest.mark.parametrize(("stored", "used"), [(3, 3), (60, 8), ("abc", 8)], ids=["below", "above", "not-a-number"])
    def test_a_servers_own_timeout_counts_only_below_the_cap(
        self, client, servers, known, episode, published, stored, used
    ):
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().set("media_servers", [{**entry, "timeout": stored} for entry in servers])

        _save(client, episode, self.INTRO)

        [call] = published.calls
        assert {cfg.timeout for cfg in call["registry"].configs()} == {used}


class TestSaveStartsSharing:
    def test_a_save_starts_send_soon_with_the_path_file_id_and_registry(
        self, client, servers, known, episode, published, monkeypatch
    ):
        from unittest.mock import MagicMock

        from media_preview_generator.markers import share

        send = MagicMock()
        monkeypatch.setattr(share, "send_soon", send)
        resp = _save(client, episode, [{"type": "intro", "start_ms": 5_000, "end_ms": 35_000}])
        assert resp.status_code == 200
        send.assert_called_once()
        assert send.call_args.args[:2] == (episode, known.id)
        assert {cfg.id for cfg in send.call_args.args[2].configs()} == {"plex-1", "jf-1", "emby-1"}

    def test_a_rejected_save_starts_nothing(self, client, servers, known, episode, published, monkeypatch):
        from unittest.mock import MagicMock

        from media_preview_generator.markers import share

        send = MagicMock()
        monkeypatch.setattr(share, "send_soon", send)
        resp = _save(client, episode, [{"type": "chapter", "start_ms": 0, "end_ms": 5_000}])
        assert resp.status_code == 400
        send.assert_not_called()
