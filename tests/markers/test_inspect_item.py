"""The Inspector's item payload: owning servers, decisions, evidence and what each server holds."""

# ruff: noqa: F811 - imported fixtures

from __future__ import annotations

import threading
import time

import pytest

from media_preview_generator.markers import inspect
from media_preview_generator.markers.decide_chapters import chapter_over_story
from media_preview_generator.markers.decide_model import DecisionStatus, TypeDecision
from media_preview_generator.markers.models import Candidate, Marker, MarkerType, Source
from media_preview_generator.markers.publishers.base import Capability, CapabilityReport
from media_preview_generator.servers.base import Library, ServerType
from tests.markers.fakes import server_config
from tests.markers.inspect_helpers import (  # noqa: F401 - fixtures
    CONFIRMED,
    CREDITS,
    CREDITS_TEXT,
    DURATION,
    INTRO,
    PATH,
    T,
    _decided,
    _emby_rows,
    _jf_rows,
    _known_file,
    _none,
    _plex_rows,
    _published,
    _registry,
    _row,
    factory,
    store,
)

FETCHED = "2026-09-14T00:00:00+00:00"


def test_unknown_file_lists_every_owning_server(store, factory):
    plex = server_config("plex", ServerType.PLEX)
    jf = server_config("jf", ServerType.JELLYFIN, markers={"enabled": False, "library_ids": None})
    elsewhere = server_config("other", ServerType.JELLYFIN, root="/elsewhere")
    turned_off = server_config("off", ServerType.PLEX, enabled=False)
    registry = _registry(plex, jf, elsewhere, turned_off)
    factory.reports[ServerType.JELLYFIN] = CapabilityReport(Capability.DISABLED, "off")

    payload = inspect.item_payload(PATH, registry=registry, store=store)

    assert payload["known"] is False
    assert payload["canonical_path"] == PATH
    assert payload["duration_ms"] is None and payload["is_movie"] is None
    assert payload["evidence"] == []
    assert payload["decisions"] == {
        t.value: {"status": None, "reason": "", "markers": [], "proposed": None, "shortened_by": None}
        for t in MarkerType
    }
    assert payload["servers"] == [
        {
            "server_id": "plex",
            "server_name": "PLEX",
            "server_type": "plex",
            "markers_enabled": True,
            "capability_state": "ready",
            "can_show": ["intro", "credits"],
            "current": [],
            # Nothing shown, so there is nothing to draw and the item's length isn't read.
            "duration_ms": None,
            "keeps_server_markers": False,
            "published": [],
            "publish_status": None,
            "publish_message": "",
            "item_status": None,
            "plan": "nothing_to_publish",
            "plan_reason": "",
            "version_count": None,  # the fake Plex doesn't say
            "error": None,
        },
        {
            "server_id": "jf",
            "server_name": "JF",
            "server_type": "jellyfin",
            "markers_enabled": False,
            "capability_state": "disabled",
            "can_show": ["intro", "credits", "recap", "preview"],
            "current": [],
            "duration_ms": None,
            "keeps_server_markers": False,
            "published": [],
            "publish_status": None,
            "publish_message": "",
            "item_status": None,
            "plan": "not_enabled",
            "plan_reason": "Intro & Credits is off for this server",
            "version_count": None,
            "error": None,
        },
    ]
    # Capability uses each server's stored settings (no preview override) for the Inspector.
    assert [(c["config"].id, c.get("settings")) for c in factory.calls] == [("plex", None), ("jf", None)]
    registry.get("plex").resolve_remote_path_to_item_id.assert_called_once_with(PATH, library_ids=["1"])
    registry.get("plex").get_markers.assert_called_once_with("item-plex", unknown_if_hidden=False)
    registry.get("jf").get_media_segments.assert_called_once_with("item-jf")


def test_library_with_previews_off_still_owns_the_file(store, factory):
    lib = Library("1", "TV Shows", ("/media",), enabled=False)
    payload = inspect.item_payload(
        PATH, registry=_registry(server_config("plex", ServerType.PLEX, libraries=[lib])), store=store
    )
    assert [r["server_id"] for r in payload["servers"]] == ["plex"]
    assert _row(payload, "plex")["markers_enabled"] is True


@pytest.mark.parametrize(
    ("library_ids", "name", "enabled", "reason"),
    [
        (["2"], "TV Shows", True, "This library isn't selected for Intro & Credits on this server"),
        (None, "Sports", True, "This library isn't selected for Intro & Credits on this server"),
        (["1"], "Sports", True, None),  # an explicit choice includes a sports library
        (None, "TV Shows", True, None),
    ],
)
def test_library_selection_decides_markers_enabled(store, factory, library_ids, name, enabled, reason):
    _known_file(store)
    cfg = server_config(
        "jf",
        ServerType.JELLYFIN,
        markers={"enabled": enabled, "library_ids": library_ids},
        libraries=[Library("1", name, ("/media",))],
    )
    row = _row(inspect.item_payload(PATH, registry=_registry(cfg), store=store), "jf")
    if reason is None:
        assert row["markers_enabled"] is True
        assert row["plan"] == "will_add"
    else:
        assert row["markers_enabled"] is False
        assert (row["plan"], row["plan_reason"]) == ("not_enabled", reason)


def test_excluded_path_is_not_listed(store, factory):
    cfg = server_config("plex", ServerType.PLEX, exclude_paths=[{"value": "/media/tv/Show", "type": "path"}])
    assert inspect.item_payload(PATH, registry=_registry(cfg), store=store)["servers"] == []


def test_missing_client_is_not_listed(store, factory):
    registry = _registry(server_config("plex", ServerType.PLEX))
    registry.get = lambda sid: None
    assert inspect.item_payload(PATH, registry=registry, store=store)["servers"] == []


@pytest.mark.parametrize(
    ("status", "reason", "expected"),
    [
        (
            DecisionStatus.DECIDED,
            "chapters; start shortened to the server's own marker (plex)",
            {"servers": ["PLEX"]},
        ),
        # a server that has since been removed keeps its id
        (
            DecisionStatus.DECIDED,
            "sources agree: skipdb, introdb; start shortened to the server's own marker (gone, plex)",
            {"servers": ["gone", "PLEX"]},
        ),
        (
            DecisionStatus.DECIDED,
            "chapters; start shortened to the server's own marker (plex); plus 1 later section from server markers",
            {"servers": ["PLEX"]},
        ),
        (DecisionStatus.DECIDED, "chapters", None),
        # an undecided type names no server, whatever its reason says
        (DecisionStatus.NO_EVIDENCE, "agreeing sources disagree on the other edge", None),
    ],
    ids=["one-server", "removed-server", "and-a-later-section", "not-shortened", "undecided"],
)
def test_decisions_name_the_servers_whose_own_markers_shortened_them(store, factory, status, reason, expected):
    rec = _known_file(store)
    marker = CREDITS if status is DecisionStatus.DECIDED else None
    proposed = None if marker else CREDITS
    store.save_decisions(
        rec.id,
        {T.CREDITS: TypeDecision(T.CREDITS, status, ((marker,) if marker is not None else ()), proposed, reason)},
        settings_fingerprint="f",
    )
    registry = _registry(server_config("plex", ServerType.PLEX))
    payload = inspect.item_payload(PATH, registry=registry, store=store)
    assert payload["decisions"]["credits"]["reason"] == reason
    assert payload["decisions"]["credits"]["shortened_by"] == expected
    assert payload["decisions"]["intro"]["shortened_by"] is None


def test_known_file_decisions_and_evidence(store, factory):
    rec = _known_file(store)
    store.save_decisions(
        rec.id,
        {
            T.RECAP: TypeDecision(
                T.RECAP, DecisionStatus.NO_EVIDENCE, (), Marker(T.RECAP, 1_000, 8_000, ("x",)), "disagree"
            )
        },
        settings_fingerprint="f",
    )
    payload = inspect.item_payload(PATH, registry=_registry(), store=store)
    assert payload["known"] is True
    assert (payload["duration_ms"], payload["is_movie"]) == (DURATION, False)
    assert payload["decisions"] == {
        "intro": {
            "status": "decided",
            "reason": "agreed",
            "markers": [
                {
                    "type": "intro",
                    "start_ms": 11_000,
                    "end_ms": 37_000,
                    "decided_by": ["chapters", "theintrodb"],
                    "locked": False,
                    "locked_at": None,
                }
            ],
            "proposed": None,
            "shortened_by": None,
        },
        "credits": {
            "status": "decided",
            "reason": "agreed",
            "markers": [
                {
                    "type": "credits",
                    "start_ms": 1_290_000,
                    "end_ms": DURATION,
                    "decided_by": ["chapters"],
                    "locked": False,
                    "locked_at": None,
                }
            ],
            "proposed": None,
            "shortened_by": None,
        },
        "recap": {
            "status": "no_evidence",
            "reason": "disagree",
            "markers": [],
            "proposed": {"start_ms": 1_000, "end_ms": 8_000, "decided_by": ["x"]},
            "shortened_by": None,
        },
        "preview": {
            "status": "disabled",
            "reason": "not detected",
            "markers": [],
            "proposed": None,
            "shortened_by": None,
        },
    }
    assert payload["evidence"] == [
        {
            "source": "chapters",
            "origin": "",
            "type": "intro",
            "start_ms": 11_000,
            "end_ms": 37_000,
            "confidence": 1.0,
            "detail": "",
            "fetched_at": FETCHED,
            "label": "Opening",
            "stale": False,
            "verdict": {"kind": "used", "gap_ms": 0, "section": 0, "edges": ["start", "end"]},
        },
        {
            "source": "theintrodb",
            "origin": "",
            "type": None,
            "start_ms": None,
            "end_ms": None,
            "confidence": None,
            "detail": "no data",
            "fetched_at": FETCHED,
            "label": "",
            "stale": False,
            "verdict": None,
        },
    ]


@pytest.mark.parametrize(
    ("mtype", "source", "span", "verdict"),
    [
        # An intro is judged on its end: a matching start doesn't count, a different start doesn't matter.
        (T.INTRO, Source.SKIPDB, (11_000, 67_000), {"kind": "differs", "gap_ms": 30_000, "section": 0}),
        (T.INTRO, Source.SKIPDB, (25_000, 37_000), {"kind": "agrees", "gap_ms": 0, "section": 0}),
        (T.INTRO, Source.SKIPDB, (11_000, 42_001), {"kind": "differs", "gap_ms": 5_001, "section": 0}),
        (
            T.INTRO,
            Source.CHAPTERS,
            (11_000, 67_000),
            {"kind": "used", "gap_ms": 30_000, "section": 0, "edges": ["start"]},
        ),
        # Credits are judged on their start, against the nearest decided section.
        (T.CREDITS, Source.SKIPDB, (1_010_000, DURATION), {"kind": "agrees", "gap_ms": 10_000, "section": 0}),
        (T.CREDITS, Source.SKIPDB, (1_279_000, None), {"kind": "differs", "gap_ms": 11_000, "section": 1}),
        (
            T.CREDITS,
            Source.CHAPTERS,
            (1_289_000, None),
            {"kind": "used", "gap_ms": 1_000, "section": 1, "edges": ["start", "end"]},
        ),
        (T.RECAP, Source.SKIPDB, (0, 9_000), None),
    ],
)
def test_an_evidence_row_says_what_the_decision_made_of_it(store, factory, mtype, source, span, verdict):
    sections = (Marker(T.CREDITS, 1_000_000, 1_100_000, ("credits_text",)), CREDITS)
    rec = _known_file(
        store,
        {
            T.INTRO: TypeDecision(T.INTRO, DecisionStatus.DECIDED, (INTRO,), None, "agreed"),
            T.CREDITS: TypeDecision(T.CREDITS, DecisionStatus.DECIDED, sections, None, "agreed"),
        },
    )
    store.replace_evidence(rec.id, source, [Candidate(mtype, *span, source)])

    row = next(
        r
        for r in inspect.item_payload(PATH, registry=_registry(), store=store)["evidence"]
        if r["source"] == source.value and r["type"] == mtype.value
    )

    assert (row["verdict"], row["stale"]) == (verdict, False)


def test_an_evidence_row_shows_what_the_last_check_recorded(store, factory):
    rec = _known_file(store)
    recorded = {"source": "chapters", "origin": "Opening", "start_ms": 11_000, "end_ms": 37_000}
    recorded |= {"kind": "set_aside", "why": "a reason from the check"}
    store.save_answers(rec.id, {T.INTRO: [recorded]}, stored=store.get_decisions(rec.id))

    rows = inspect.item_payload(PATH, registry=_registry(), store=store)["evidence"]

    assert next(r for r in rows if r["source"] == "chapters")["verdict"] == recorded


def test_a_recorded_outcome_goes_with_the_decision_it_was_recorded_for(store, factory):
    rec = _known_file(store)
    store.save_answers(rec.id, {T.INTRO: [{"source": "chapters"}]}, stored=store.get_decisions(rec.id))

    store.save_decisions(rec.id, {T.INTRO: _decided(INTRO)}, settings_fingerprint="g")

    assert store.get_decisions(rec.id)[T.INTRO].answers == ()


def test_a_server_marker_made_for_an_earlier_file_is_flagged(store, factory):
    rec = _known_file(store)
    answer = Candidate(T.INTRO, 11_000, 37_000, Source.SERVER_MARKERS, origin="plex-1", stale=True)
    store.replace_evidence(rec.id, Source.SERVER_MARKERS, [answer], origin="plex-1")

    rows = inspect.item_payload(PATH, registry=_registry(), store=store)["evidence"]

    assert [r["stale"] for r in rows if r["source"] == "server_markers"] == [True]


def test_a_credits_chapter_on_story_shows_as_an_answer_without_times(store, factory):
    rec = _known_file(store, {t: _none(t) for t in MarkerType})
    store.replace_evidence(rec.id, Source.CREDITS_TEXT, [chapter_over_story(CREDITS_TEXT.start_ms, DURATION)])

    row = inspect.item_payload(PATH, registry=_registry(), store=store)["evidence"][-1]
    assert (row["source"], row["type"], row["start_ms"], row["end_ms"], row["detail"]) == (
        "credits_text", None, None, None, "people talk over the credits chapter until it ends",
    )  # fmt: skip
    assert inspect._chips(store.evidence_rows(rec.id)) == inspect._chips(
        [r for r in store.evidence_rows(rec.id) if r.source is not Source.CREDITS_TEXT]
    )


def test_decision_lists_every_span(store, factory):
    rec = _known_file(store, {t: _none(t) for t in MarkerType})
    store.save_user_markers(
        rec.id,
        [Marker(T.CREDITS, 1_000_000, 1_050_000, ("user",)), Marker(T.CREDITS, 1_200_000, 1_300_000, ("user",))],
        settings_fingerprint="f",
    )
    payload = inspect.item_payload(PATH, registry=_registry(server_config("plex", ServerType.PLEX)), store=store)
    spans = payload["decisions"]["credits"]["markers"]
    assert [(m["start_ms"], m["end_ms"], m["locked"]) for m in spans] == [
        (1_000_000, 1_050_000, True),
        (1_200_000, 1_300_000, True),
    ]


def test_locked_marker_shows_as_locked_and_is_published(store, factory):
    rec = _known_file(store, {t: _none(t) for t in MarkerType})
    store.save_user_markers(rec.id, [Marker(T.INTRO, 5_000, 30_000, ("user",))], settings_fingerprint="f")
    payload = inspect.item_payload(PATH, registry=_registry(server_config("plex", ServerType.PLEX)), store=store)
    marker = payload["decisions"]["intro"]["markers"][0]
    locked_at = marker.pop("locked_at")
    assert marker == {
        "type": "intro",
        "start_ms": 5_000,
        "end_ms": 30_000,
        "decided_by": ["user"],
        "locked": True,
    }
    assert locked_at, "the editor shows when the user locked it"
    assert _row(payload, "plex")["plan"] == "will_add"


def test_a_proposal_carries_the_sources_the_editor_would_override(store, factory):
    """The editor says what an undecided type's closest answer was based on before the user replaces it."""
    rec = _known_file(store, {t: _none(t) for t in MarkerType})
    store.save_decisions(
        rec.id,
        {
            T.CREDITS: TypeDecision(
                T.CREDITS,
                DecisionStatus.NO_EVIDENCE,
                (),
                Marker(T.CREDITS, 1_290_000, DURATION, ("chapters", "skipdb")),
                "sources disagree",
            )
        },
        settings_fingerprint="f",
    )
    payload = inspect.item_payload(PATH, registry=_registry(), store=store)
    assert payload["decisions"]["credits"]["proposed"] == {
        "start_ms": 1_290_000,
        "end_ms": DURATION,
        "decided_by": ["chapters", "skipdb"],
    }


def test_published_comes_from_the_item_row_when_the_item_is_known(store, factory):
    # Another version's publish left only the intro on the shared Plex item after this file wrote both, then that
    # version's next write failed (Plex busy). This file's own row still says what happened to this file.
    rec = _known_file(store)
    store.set_publish_state(
        rec.id, "plex", item_id="rk-1", markers=[INTRO, CREDITS], status="written", message="2 marker(s)"
    )
    store.set_item_publish_state("plex", "rk-1", [INTRO, CREDITS], "written")
    store.set_item_publish_state("plex", "rk-1", [INTRO], "failed")
    registry = _registry(server_config("plex", ServerType.PLEX))
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")
    assert row["published"] == [{"type": "intro", "start_ms": 11_000, "end_ms": 37_000}]
    assert (row["publish_status"], row["publish_message"]) == ("written", "2 marker(s)")
    assert row["item_status"] == "failed"


def test_published_falls_back_to_the_file_state_without_an_item_row(store, factory):
    rec = _known_file(store)
    store.set_publish_state(
        rec.id, "plex", item_id=None, markers=[INTRO], status="waiting", message="Not in this server's library yet"
    )
    registry = _registry(server_config("plex", ServerType.PLEX))
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")
    assert row["published"] == [{"type": "intro", "start_ms": 11_000, "end_ms": 37_000}]
    assert (row["publish_status"], row["publish_message"]) == ("waiting", "Not in this server's library yet")
    assert row["item_status"] is None
    registry.get("plex").resolve_remote_path_to_item_id.assert_called_once_with(PATH, library_ids=["1"])


@pytest.mark.parametrize(
    ("stype", "waits"), [(ServerType.PLEX, True), (ServerType.EMBY, False), (ServerType.JELLYFIN, False)]
)
def test_only_plex_waits_for_its_versions_to_agree(store, factory, stype, waits):
    # Plex shows one marker set per item; Emby and Jellyfin versions are items with their own.
    rec = _known_file(store)
    sid = stype.value
    _published(store, rec, sid, "rk-1", [INTRO], basis_for=[INTRO, CREDITS], status="waiting", message="Waiting")
    registry = _registry(server_config(sid, stype))
    registry.get(sid).resolve_remote_path_to_item_id.return_value = "rk-1"
    _shows(registry, sid, stype, INTRO)
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), sid)
    assert (row["plan"], row["plan_reason"]) == (
        ("waiting", "versions don't agree yet") if waits else ("will_replace", "")
    )


def test_plex_decision_changed_since_publish_is_not_waiting(store, factory):
    # Credits were decided after the last publish: the next run adds them, it doesn't wait.
    rec = _known_file(store)
    _published(store, rec, "plex", "rk-1", [INTRO], basis_for=[INTRO])
    registry = _registry(server_config("plex", ServerType.PLEX))
    registry.get("plex").get_markers.return_value = _plex_rows(INTRO)
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")
    assert row["plan"] == "will_replace"
    assert row["plan_reason"] == ""


class _Boom(RuntimeError):
    pass


_SECRET_IN_ERROR = f"token=abc123 path={PATH}"


@pytest.mark.parametrize("failure", ["get_publish_state", "get_item_publish_state", "get_publish_basis", "load_server"])
def test_one_failing_server_gives_a_degraded_row(store, factory, monkeypatch, failure):
    rec = _known_file(store)
    _published(store, rec, "plex", "rk-1", [INTRO, CREDITS], basis_for=[INTRO, CREDITS])
    _published(store, rec, "jf", "jf-item", [INTRO, CREDITS], basis_for=[INTRO, CREDITS])
    if failure == "load_server":
        real = inspect.load_server

        def load_server(raw, server_type):
            if server_type == "plex":
                raise _Boom(_SECRET_IN_ERROR)
            return real(raw, server_type)

        monkeypatch.setattr(inspect, "load_server", load_server)
    else:
        real = getattr(store, failure)

        def failing(*args):
            if "plex" in args:
                raise _Boom(_SECRET_IN_ERROR)
            return real(*args)

        monkeypatch.setattr(store, failure, failing)
    registry = _registry(server_config("plex", ServerType.PLEX), server_config("jf", ServerType.JELLYFIN))
    registry.get("plex").get_markers.return_value = _plex_rows(INTRO, CREDITS)
    registry.get("jf").get_media_segments.return_value = _jf_rows(INTRO, CREDITS)

    payload = inspect.item_payload(PATH, registry=registry, store=store)

    assert payload["known"] is True and payload["decisions"]["intro"]["status"] == "decided"
    assert _row(payload, "plex") == {
        "server_id": "plex",
        "server_name": "PLEX",
        "server_type": "plex",
        "markers_enabled": False,
        "capability_state": "unknown",
        "can_show": ["intro", "credits"],
        "current": None,
        "duration_ms": None,
        "keeps_server_markers": False,
        "published": [],
        "publish_status": None,
        "publish_message": "",
        "item_status": None,
        "plan": "unknown",
        "plan_reason": "",
        "version_count": None,
        "error": "Couldn't read this server's Intro & Credits state (_Boom)",
    }
    jf = _row(payload, "jf")
    assert (jf["plan"], jf["capability_state"], jf["error"]) == ("up_to_date", "ready", None)
    assert [r["server_id"] for r in payload["servers"]] == ["plex", "jf"]


PLEX_OWN_INTRO = Marker(T.INTRO, 41_000, 72_000, ())


PLEX_OWN_CREDITS = Marker(T.CREDITS, 2_508_000, 2_590_000, ())


def _shows(registry, sid, stype, *markers):
    server = registry.get(sid)
    if stype is ServerType.PLEX:
        server.get_markers.return_value = _plex_rows(*markers, final_credits=False)
    elif stype is ServerType.JELLYFIN:
        server.get_media_segments.return_value = _jf_rows(*markers)
    else:
        server.get_chapter_markers.return_value = _emby_rows(*markers)
    return server


@pytest.mark.parametrize(
    ("stype", "answer", "expected"),
    [
        (ServerType.PLEX, [2_640_000], 2_640_000),
        (ServerType.PLEX, [2_640_000, 2_641_500], 2_641_500),  # two versions of one cut: the longer
        (ServerType.PLEX, [2_640_000, 3_900_000], None),  # different cuts: which one is this file isn't known
        (ServerType.PLEX, [None], None),
        (ServerType.PLEX, [], None),
        (ServerType.PLEX, None, None),  # Plex didn't answer
        (ServerType.PLEX, RuntimeError("down"), None),
        (ServerType.JELLYFIN, 2_640_000, 2_640_000),
        (ServerType.JELLYFIN, None, None),
        (ServerType.EMBY, 2_640_000, 2_640_000),
        (ServerType.EMBY, RuntimeError("down"), None),
    ],
    ids=[
        "plex-one",
        "plex-same-cut",
        "plex-other-cut",
        "plex-part-without-length",
        "plex-no-parts",
        "plex-unanswered",
        "plex-raises",
        "jellyfin",
        "jellyfin-unanswered",
        "emby",
        "emby-raises",
    ],
)
def test_unchecked_file_reads_the_servers_length_for_its_markers(store, factory, stype, answer, expected):
    sid = stype.value
    registry = _registry(server_config(sid, stype))
    server = _shows(registry, sid, stype, PLEX_OWN_INTRO)
    reader = server.get_part_durations if stype is ServerType.PLEX else server.get_runtime_ms
    if isinstance(answer, Exception):
        reader.side_effect = answer
    else:
        reader.return_value = answer

    row = _row(inspect.item_payload(PATH, registry=registry, store=store), sid)

    assert row["duration_ms"] == expected
    reader.assert_called_once_with(f"item-{sid}")
    # Still shown, whatever the length read said.
    assert [(c["type"], c["start_ms"]) for c in row["current"]] == [("intro", 41_000)]


@pytest.mark.parametrize("stype", [ServerType.PLEX, ServerType.JELLYFIN, ServerType.EMBY])
@pytest.mark.parametrize("case", ["checked-file-has-its-own-length", "server-shows-nothing", "server-unreadable"])
def test_the_servers_length_is_read_only_to_draw_an_unchecked_files_markers(store, factory, stype, case):
    sid = stype.value
    registry = _registry(server_config(sid, stype))
    server = registry.get(sid)
    if case == "checked-file-has-its-own-length":
        _known_file(store)
        _shows(registry, sid, stype, PLEX_OWN_INTRO)
    elif case == "server-unreadable":
        reader = {ServerType.PLEX: "get_markers", ServerType.JELLYFIN: "get_media_segments"}.get(
            stype, "get_chapter_markers"
        )
        getattr(server, reader).return_value = None

    row = _row(inspect.item_payload(PATH, registry=registry, store=store), sid)

    assert row["duration_ms"] is None
    if stype is ServerType.PLEX:
        server.get_part_durations.assert_not_called()
    else:
        server.get_runtime_ms.assert_not_called()


def test_unchecked_plex_file_flags_markers_made_for_an_earlier_file(store, factory):
    registry = _registry(server_config("plex", ServerType.PLEX))
    server = _shows(registry, "plex", ServerType.PLEX, PLEX_OWN_INTRO, PLEX_OWN_CREDITS)
    server.get_part_durations.return_value = [2_640_000]
    factory.stale = frozenset({T.CREDITS})

    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")

    assert row["current"] == [
        {"type": "intro", "start_ms": 41_000, "end_ms": 72_000, "ours": False, "stale": False},
        {"type": "credits", "start_ms": 2_508_000, "end_ms": 2_590_000, "ours": False, "stale": True},
    ]
    assert row["duration_ms"] == 2_640_000
    # Asked once, of the item shown, through a publisher that waits briefly and skips the Edit tab's extra request.
    assert factory.stale_asks() == [
        ("plex", {"ui_details": False, "db_timeout_s": inspect.UI_STALE_WAIT_S}, [("item-plex",)])
    ]


@pytest.mark.parametrize(
    "answer",
    [None, frozenset(), RuntimeError("database is locked")],
    ids=["cant-tell", "none-stale", "raises"],
)
def test_a_stale_check_that_cant_tell_shows_the_markers_unflagged(store, factory, answer):
    registry = _registry(server_config("plex", ServerType.PLEX))
    _shows(registry, "plex", ServerType.PLEX, PLEX_OWN_INTRO, PLEX_OWN_CREDITS)
    factory.stale = answer

    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")

    assert [(c["type"], c["stale"]) for c in row["current"]] == [("intro", False), ("credits", False)]
    assert row["plan"] == "nothing_to_publish"
    assert len(factory.stale_asks()) == 1


@pytest.mark.parametrize(
    ("state", "stype"),
    [
        (Capability.NEEDS_CONFIRMATION, ServerType.PLEX),  # its database may not be read at all yet
        (Capability.UNREACHABLE, ServerType.PLEX),  # would only fail, and slowly
        (Capability.READY, ServerType.JELLYFIN),  # only Plex keeps an item's markers across a file replacement
        (Capability.READY, ServerType.EMBY),
    ],
    ids=["plex-unconfirmed", "plex-unreachable", "jellyfin", "emby"],
)
def test_only_a_ready_plex_is_asked_which_markers_were_made_for_an_earlier_file(store, factory, state, stype):
    sid = stype.value
    registry = _registry(server_config(sid, stype))
    _shows(registry, sid, stype, PLEX_OWN_INTRO)
    factory.reports[stype] = CapabilityReport(state, "")
    factory.stale = frozenset({T.INTRO})

    row = _row(inspect.item_payload(PATH, registry=registry, store=store), sid)

    assert [(c["type"], c["ours"], c["stale"]) for c in row["current"]] == [("intro", False, False)]
    assert factory.stale_asks() == []


def test_a_file_whose_library_is_off_is_never_asked_about(store, factory):
    # A job never reads Plex's database for a file in a library Intro & Credits is off for; the page doesn't either.
    markers = {"enabled": True, "library_ids": ["99"], "plex": {"db_write_confirmed_at": CONFIRMED}}
    registry = _registry(server_config("plex", ServerType.PLEX, markers=markers))
    _shows(registry, "plex", ServerType.PLEX, PLEX_OWN_INTRO)
    factory.stale = frozenset({T.INTRO})

    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")

    assert row["plan"] == "not_enabled"
    assert [(c["type"], c["stale"]) for c in row["current"]] == [("intro", False)]
    assert factory.stale_asks() == []


def test_a_stale_check_that_hangs_costs_the_page_only_its_wait(store, factory, monkeypatch):
    # A Plex marker agent that accepts the request and never answers: the page gives up at UI_STALE_WAIT_S.
    monkeypatch.setattr(inspect, "UI_STALE_WAIT_S", 0.2)
    release = threading.Event()
    registry = _registry(server_config("plex", ServerType.PLEX))
    _shows(registry, "plex", ServerType.PLEX, PLEX_OWN_INTRO)

    def hangs(item_id):
        release.wait(10)
        return frozenset({T.INTRO})

    factory.stale = frozenset({T.INTRO})
    real_call = factory.__call__

    def with_hanging_read(server, config, **kwargs):
        pub = real_call(server, config, **kwargs)
        pub.types_not_made_for_file.side_effect = hangs
        return pub

    monkeypatch.setattr(inspect, "publisher_for", with_hanging_read)
    start = time.monotonic()
    try:
        row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")
        elapsed = time.monotonic() - start
    finally:
        release.set()

    assert elapsed < 1.5, elapsed
    assert [(c["type"], c["stale"]) for c in row["current"]] == [("intro", False)]


def test_unchecked_file_labels_ours_left_on_its_item_by_another_version(store, factory):
    # Plex shows one set per item: another version's file published our intro to this item before this file was seen.
    store.set_item_publish_state("plex", "item-plex", [INTRO], "written")
    registry = _registry(server_config("plex", ServerType.PLEX))
    _shows(registry, "plex", ServerType.PLEX, INTRO, PLEX_OWN_CREDITS)
    factory.stale = frozenset({T.INTRO, T.CREDITS})

    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")

    # Ours is never called stale: the label is about Plex's own markers. Plex's own credits are asked about.
    assert row["current"] == [
        {"type": "intro", "start_ms": 11_000, "end_ms": 37_000, "ours": True, "stale": False},
        {"type": "credits", "start_ms": 2_508_000, "end_ms": 2_590_000, "ours": False, "stale": True},
    ]
    assert row["published"] == [{"type": "intro", "start_ms": 11_000, "end_ms": 37_000}]
