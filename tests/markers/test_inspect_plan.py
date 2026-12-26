"""What the Inspector says will happen on each server: up to date, add, replace or kept."""

# ruff: noqa: F811 - imported fixtures

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime

import pytest

from media_preview_generator.markers import inspect
from media_preview_generator.markers.decide_model import DecisionStatus, TypeDecision
from media_preview_generator.markers.models import Candidate, Marker, MarkerType, Source
from media_preview_generator.markers.publishers.base import Capability, CapabilityReport
from media_preview_generator.markers.publishers.jellyfin import MARKERS_FEATURE
from media_preview_generator.markers.store import MarkerStore
from media_preview_generator.servers.base import ServerType
from tests.markers.fakes import server_config
from tests.markers.inspect_helpers import (  # noqa: F401 - fixtures
    CONFIRMED,
    CREDITS,
    CREDITS_TEXT,
    CURRENT,
    DURATION,
    INTRO,
    KEPT_REASON,
    OLDER,
    PATH,
    PLEX_CREDITS,
    PLEX_INTRO,
    RECAP,
    T,
    _answer_version,
    _decided,
    _emby_rows,
    _jf_rows,
    _keeping_plex,
    _known_file,
    _none,
    _plex_markers,
    _plex_rows,
    _published,
    _PublisherFactory,
    _registry,
    _row,
    factory,
    store,
)
from tests.markers.store_seeds import lock_marker


def test_plex_up_to_date_when_current_equals_published_equals_decided(store, factory):
    rec = _known_file(store)
    _published(store, rec, "plex", "rk-1", [INTRO, CREDITS], basis_for=[INTRO, CREDITS])
    registry = _registry(server_config("plex", ServerType.PLEX))
    registry.get("plex").get_markers.return_value = _plex_rows(INTRO, CREDITS)

    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")

    # Both are ours: Plex's open-ended credits are the ones we sent to the end of the file.
    assert row["current"] == [
        {"type": "intro", "start_ms": 11_000, "end_ms": 37_000, "ours": True, "stale": False},
        {"type": "credits", "start_ms": 1_290_000, "end_ms": None, "ours": True, "stale": False},
    ]
    assert row["published"] == [
        {"type": "intro", "start_ms": 11_000, "end_ms": 37_000},
        {"type": "credits", "start_ms": 1_290_000, "end_ms": DURATION},
    ]
    assert (row["publish_status"], row["publish_message"], row["plan"]) == ("written", "2 marker(s)", "up_to_date")
    # The file's publish state already knows the item: no lookup by path.
    registry.get("plex").resolve_remote_path_to_item_id.assert_not_called()
    registry.get("plex").get_markers.assert_called_once_with("rk-1", unknown_if_hidden=False)
    # Everything shown is ours, so Plex's database isn't asked which markers were made for an earlier file.
    assert factory.stale_asks() == []


def test_plex_will_replace_when_plex_shows_its_own_intro(store, factory):
    # South Park S01E01: Plex's own detection put the intro at 1:16.5–1:52.7; the sources decided 0:11–0:37.
    _known_file(store)
    registry = _registry(server_config("plex", ServerType.PLEX))
    plex_intro = Marker(T.INTRO, 76_500, 112_700, ("plex",))
    registry.get("plex").get_markers.return_value = _plex_rows(plex_intro)
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")
    assert row["current"] == [{"type": "intro", "start_ms": 76_500, "end_ms": 112_700, "ours": False, "stale": False}]
    assert row["plan"] == "will_replace"
    assert row["published"] == [] and row["publish_status"] is None


def test_plex_a_locked_nudge_inside_the_version_tolerance_reads_as_will_replace(store, factory):
    # The Plex publisher keeps what the item already shows when it agrees within VERSION_AGREEMENT_MS -- except for a
    # locked type, whose own times are written however close they are. Without the same exception here the Inspector
    # reports "Up to date" for the very edit the editor exists to deliver: the user nudges a marker 1.5 s, saves, and
    # the row says nothing needs doing. 1-2 s is the band where this shows; under 1 s _SAME_TOLERANCE_MS hides it.
    nudged = Marker(T.CREDITS, 1_291_500, DURATION, ("user",), locked=True)
    rec = _known_file(store, {T.INTRO: _none(T.INTRO), T.CREDITS: _decided(CREDITS)})
    _published(store, rec, "plex", "rk-1", [CREDITS], basis_for=[CREDITS])
    store.save_user_markers(rec.id, [nudged], settings_fingerprint="fp")
    registry = _registry(server_config("plex", ServerType.PLEX))
    registry.get("plex").get_markers.return_value = _plex_rows(CREDITS)

    payload = inspect.item_payload(PATH, registry=registry, store=store)
    row = _row(payload, "plex")

    assert row["plan"] == "will_replace"
    # ... and the times it will replace with are the user's, not the ones the item already shows.
    assert payload["decisions"]["credits"]["markers"][0]["start_ms"] == 1_291_500
    assert row["current"] == [{"type": "credits", "start_ms": 1_290_000, "end_ms": None, "ours": True, "stale": False}]


@pytest.mark.parametrize(
    ("versions", "plan"),
    [
        (1, "will_replace"),  # nothing to agree with: the publisher writes what was decided
        (2, "up_to_date"),  # the publisher keeps what the item shows while the versions agree within 2 s
        (None, "will_replace"),  # unknown: "will replace" where the publisher may keep is the safe way round
    ],
    ids=["one-version", "two-versions", "unknown"],
)
def test_plex_times_of_ours_within_the_version_tolerance_read_by_the_items_versions(store, factory, versions, plan):
    # 1-2 s is the band where this shows; under 1 s _SAME_TOLERANCE_MS hides it.
    left = Marker(T.CREDITS, 1_288_500, DURATION, ("chapters",))
    rec = _known_file(store, {T.INTRO: _none(T.INTRO), T.CREDITS: _decided(CREDITS)})
    _published(store, rec, "plex", "rk-1", [left], basis_for=[CREDITS])
    registry = _registry(server_config("plex", ServerType.PLEX))
    registry.get("plex").get_markers.return_value = _plex_rows(left)
    registry.get("plex").get_version_count.return_value = versions

    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")

    assert (row["plan"], row["version_count"]) == (plan, versions)


def test_plex_credits_typed_before_plex_can_show_them_read_as_published(store, factory):
    # Plex shows no credits in its first 2 s: the job publishes from 2 s, and the page must compare with that.
    typed = Marker(T.CREDITS, 0, DURATION, ("user",), locked=True)
    shown = dataclasses.replace(typed, start_ms=2_000)
    rec = _known_file(store, {T.INTRO: _none(T.INTRO), T.CREDITS: _decided(typed)})
    store.save_user_markers(rec.id, [typed], settings_fingerprint="fp")
    _published(store, rec, "plex", "rk-1", [shown], basis_for=[shown])
    registry = _registry(server_config("plex", ServerType.PLEX))
    registry.get("plex").get_markers.return_value = _plex_rows(shown)

    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")

    assert row["plan"] == "up_to_date"


def test_plex_own_marker_of_a_type_we_did_not_decide_is_left_out_of_the_comparison(store, factory):
    rec = _known_file(
        store,
        {T.INTRO: _none(T.INTRO), T.CREDITS: _decided(CREDITS), T.RECAP: _none(T.RECAP), T.PREVIEW: _none(T.PREVIEW)},
    )
    _published(store, rec, "plex", "rk-1", [CREDITS], basis_for=[CREDITS])
    registry = _registry(server_config("plex", ServerType.PLEX))
    registry.get("plex").get_markers.return_value = _plex_rows(Marker(T.INTRO, 76_500, 112_700, ()), CREDITS)
    assert _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")["plan"] == "up_to_date"


def test_will_add_when_the_server_shows_nothing(store, factory):
    _known_file(store)
    registry = _registry(server_config("plex", ServerType.PLEX))
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")
    assert (row["current"], row["plan"]) == ([], "will_add")


@pytest.mark.parametrize("failure", ["none", "raises"])
def test_current_is_null_when_the_live_read_fails(store, factory, failure):
    _known_file(store)
    registry = _registry(server_config("plex", ServerType.PLEX))
    if failure == "none":
        registry.get("plex").get_markers.return_value = None
    else:
        registry.get("plex").get_markers.side_effect = RuntimeError("down")
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")
    assert row["current"] is None
    assert row["plan"] == "unknown"


@pytest.mark.parametrize("lookup", [None, RuntimeError("down")])
def test_unknown_item_id_means_no_live_read(store, factory, lookup):
    _known_file(store)
    registry = _registry(server_config("plex", ServerType.PLEX))
    server = registry.get("plex")
    if isinstance(lookup, Exception):
        server.resolve_remote_path_to_item_id.side_effect = lookup
    else:
        server.resolve_remote_path_to_item_id.return_value = lookup
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")
    assert row["current"] is None
    assert row["plan"] == "unknown"
    server.get_markers.assert_not_called()


def test_jellyfin_current_includes_our_own_served_segments(store, factory):
    rec = _known_file(store)
    _published(store, rec, "jf", "jf-item", [INTRO, CREDITS], basis_for=[INTRO, CREDITS])
    registry = _registry(server_config("jf", ServerType.JELLYFIN))
    server = registry.get("jf")
    server.get_media_segments.return_value = _jf_rows(INTRO, CREDITS)
    server.get_bridge_markers.return_value = [
        {"type": "Intro", "startTicks": INTRO.start_ms * 10_000, "endTicks": INTRO.end_ms * 10_000},
        {"type": "Outro", "startTicks": CREDITS.start_ms * 10_000, "endTicks": CREDITS.end_ms * 10_000},
    ]
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "jf")
    assert row["current"] == [
        {"type": "intro", "start_ms": 11_000, "end_ms": 37_000, "ours": True, "stale": False},
        {"type": "credits", "start_ms": 1_290_000, "end_ms": DURATION, "ours": True, "stale": False},
    ]
    assert row["plan"] == "up_to_date"
    server.get_media_segments.assert_called_once_with("jf-item")
    server.get_bridge_markers.assert_not_called()


def test_jellyfin_can_show_recaps(store, factory):
    _known_file(
        store,
        {T.INTRO: _decided(INTRO), T.CREDITS: _none(T.CREDITS), T.RECAP: _decided(RECAP), T.PREVIEW: _none(T.PREVIEW)},
    )
    registry = _registry(server_config("jf", ServerType.JELLYFIN), server_config("plex", ServerType.PLEX))
    registry.get("jf").get_media_segments.return_value = _jf_rows(RECAP, INTRO)
    payload = inspect.item_payload(PATH, registry=registry, store=store)
    assert _row(payload, "jf")["plan"] == "up_to_date"
    # Plex can't show recaps: the recap isn't part of what it would get.
    registry.get("plex").get_markers.return_value = _plex_rows(INTRO)
    assert _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")["plan"] == "up_to_date"


def test_a_server_that_needs_its_plugin_says_so_in_the_inspector(store, factory):
    _known_file(store)
    factory.reports[ServerType.EMBY] = CapabilityReport(Capability.NEEDS_PLUGIN, "")
    registry = _registry(server_config("emby", ServerType.EMBY))
    assert (
        _row(inspect.item_payload(PATH, registry=registry, store=store), "emby")["capability_state"] == "needs_plugin"
    )


def test_emby_row_reads_chapter_markers(store, factory):
    _known_file(store)
    registry = _registry(server_config("emby", ServerType.EMBY))
    registry.get("emby").get_chapter_markers.return_value = [
        {"marker_type": "IntroStart", "start_ms": 11_000},
        {"marker_type": "IntroEnd", "start_ms": 37_000},
        {"marker_type": "CreditsStart", "start_ms": 1_290_000},
    ]
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "emby")
    assert row["capability_state"] == "ready"
    assert row["can_show"] == ["intro", "credits"]
    # Emby's own (nothing published there): never asked about an earlier file, which only Plex can tell.
    assert row["current"] == [
        {"type": "intro", "start_ms": 11_000, "end_ms": 37_000, "ours": False, "stale": False},
        {"type": "credits", "start_ms": 1_290_000, "end_ms": None, "ours": False, "stale": False},
    ]
    assert row["plan"] == "up_to_date"


@pytest.mark.parametrize(
    ("stype", "decided_credits", "shown", "plan"),
    [
        # Lab: Plex's own credits detection kept the start but stopped before the end; ours ran to the end.
        (ServerType.PLEX, CREDITS, {"start_ms": 1_290_000, "end_ms": 1_300_000, "final": False}, "will_replace"),
        (ServerType.PLEX, CREDITS, {"start_ms": 1_290_400, "end_ms": 1_319_000, "final": True}, "up_to_date"),
        # Ours stop inside the file; Plex's final flag says its credits run to the end.
        (
            ServerType.PLEX,
            Marker(T.CREDITS, 1_290_000, 1_300_000, ("c",)),
            {"start_ms": 1_290_000, "end_ms": 1_300_000, "final": True},
            "will_replace",
        ),
        (
            ServerType.PLEX,
            Marker(T.CREDITS, 1_290_000, 1_300_000, ("c",)),
            {"start_ms": 1_290_000, "end_ms": 1_300_500, "final": False},
            "up_to_date",
        ),
        # Emby has no credits end at all, so only the start can be compared.
        (ServerType.EMBY, Marker(T.CREDITS, 1_290_000, 1_300_000, ("c",)), {"start_ms": 1_290_000}, "up_to_date"),
    ],
    ids=["plex-ends-early", "plex-final", "plex-final-vs-inside", "plex-inside", "emby-no-end"],
)
def test_a_credits_end_that_differs_is_not_up_to_date(store, factory, stype, decided_credits, shown, plan):
    _known_file(
        store,
        {
            T.INTRO: _none(T.INTRO),
            T.CREDITS: _decided(decided_credits),
            T.RECAP: _none(T.RECAP),
            T.PREVIEW: _none(T.PREVIEW),
        },
    )
    sid = stype.value
    registry = _registry(server_config(sid, stype))
    if stype is ServerType.PLEX:
        registry.get(sid).get_markers.return_value = [{"type": "credits", **shown}]
    else:
        registry.get(sid).get_chapter_markers.return_value = [
            {"marker_type": "CreditsStart", "start_ms": shown["start_ms"]}
        ]
    assert _row(inspect.item_payload(PATH, registry=registry, store=store), sid)["plan"] == plan


EMBY_INTRO = PLEX_INTRO


def test_emby_plan_says_emby_skips_to_the_end_of_the_file_for_credits_that_end_before_it(store, factory):
    early = Marker(T.CREDITS, 1_250_000, 1_290_000, ("chapters",))  # a scene follows: ends 30 s before the file does
    _known_file(
        store,
        {T.INTRO: _decided(INTRO), T.CREDITS: _decided(early), T.RECAP: _none(T.RECAP), T.PREVIEW: _none(T.PREVIEW)},
    )
    registry = _registry(server_config("emby", ServerType.EMBY), server_config("jf", ServerType.JELLYFIN))
    registry.get("emby").get_chapter_markers.return_value = _emby_rows(INTRO, early)
    registry.get("jf").get_media_segments.return_value = _jf_rows(INTRO, early)
    payload = inspect.item_payload(PATH, registry=registry, store=store)
    # Emby gets the credits start anyway and says what its player does with it.
    assert (_row(payload, "emby")["plan"], _row(payload, "emby")["plan_reason"]) == (
        "up_to_date",
        "Emby skips to the end of the file",
    )
    assert (_row(payload, "jf")["plan"], _row(payload, "jf")["plan_reason"]) == ("up_to_date", "")
    registry.get("emby").get_chapter_markers.return_value = _emby_rows(INTRO)
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "emby")
    assert (row["plan"], row["plan_reason"]) == ("will_replace", "Emby skips to the end of the file")
    registry.get("emby").get_chapter_markers.return_value = None
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "emby")
    assert (row["plan"], row["plan_reason"]) == ("unknown", "Emby skips to the end of the file")


@pytest.mark.parametrize(
    ("native", "shown_end", "plan", "reason"),
    [
        (True, True, "up_to_date", ""),
        (True, False, "will_replace", ""),  # the job still has the credits end to write
        (False, False, "up_to_date", "Emby skips to the end of the file"),
    ],
    ids=["plugin-keeps-the-end-shown", "plugin-keeps-the-end-missing", "start-only-plugin"],
)
def test_an_emby_whose_plugin_keeps_a_credits_end_expects_it(store, factory, native, shown_end, plan, reason):
    early = Marker(T.CREDITS, 1_250_000, 1_290_000, ("chapters",))
    _known_file(
        store,
        {T.INTRO: _decided(INTRO), T.CREDITS: _decided(early), T.RECAP: _none(T.RECAP), T.PREVIEW: _none(T.PREVIEW)},
    )
    registry = _registry(server_config("emby", ServerType.EMBY))
    emby = registry.get("emby")
    features = [MARKERS_FEATURE, "credits_end"] if native else [MARKERS_FEATURE]
    emby.get_bridge_info_cached.return_value = {"installed": True, "version": "1.0.0.0", "features": features}
    rows = _emby_rows(INTRO, early)
    if shown_end:
        rows.append({"marker_type": "CreditsEnd", "start_ms": early.end_ms})
    emby.get_chapter_markers.return_value = rows
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "emby")
    assert (row["plan"], row["plan_reason"]) == (plan, reason)


def test_emby_keep_rule_compares_credits_by_their_start(store, factory):
    # Emby keeps no credits end: a credits start equal to ours is ours, not Emby's, even for credits ending early.
    early = Marker(T.CREDITS, 1_250_000, 1_290_000, ("chapters",))
    _known_file(
        store,
        {T.INTRO: _decided(INTRO), T.CREDITS: _decided(early), T.RECAP: _none(T.RECAP), T.PREVIEW: _none(T.PREVIEW)},
    )
    markers = {"enabled": True, "library_ids": None, "emby": {"on_emby_redetect": "keep_emby"}}
    registry = _registry(server_config("emby", ServerType.EMBY, markers=markers))
    registry.get("emby").get_chapter_markers.return_value = _emby_rows(INTRO, early)
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "emby")
    assert (row["plan"], row["plan_reason"]) == ("up_to_date", "Emby skips to the end of the file")


def test_emby_credits_that_run_to_the_end_carry_no_note(store, factory):
    _known_file(store)
    registry = _registry(server_config("emby", ServerType.EMBY))
    registry.get("emby").get_chapter_markers.return_value = _emby_rows(INTRO, CREDITS)
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "emby")
    assert (row["plan"], row["plan_reason"]) == ("up_to_date", "")


@pytest.mark.parametrize(
    ("setting", "ours", "kept", "shown", "plan", "reason"),
    [
        ("keep_emby", [INTRO, CREDITS], None, [EMBY_INTRO, CREDITS], "keeps_emby", "Keeping Emby's intro"),
        ("restore", [INTRO, CREDITS], None, [EMBY_INTRO, CREDITS], "will_replace", ""),
        ("keep_emby", [INTRO, CREDITS], None, [CREDITS], "will_replace", ""),  # gone, not replaced: ours go back
        ("keep_emby", [INTRO, CREDITS], None, [INTRO, CREDITS], "up_to_date", ""),
        ("keep_emby", [CREDITS], {T.INTRO}, [EMBY_INTRO, CREDITS], "keeps_emby", "Keeping Emby's intro"),
        ("keep_emby", [CREDITS], {T.INTRO}, [CREDITS], "will_replace", ""),  # Emby dropped its intro
        ("restore", [CREDITS], {T.INTRO}, [EMBY_INTRO, CREDITS], "will_replace", ""),  # switched to Use ours
        # A refresh deleted Emby's intro and the plugin wrote back the intro it stores: ours again, not Emby's.
        ("keep_emby", [CREDITS], {T.INTRO}, [INTRO, CREDITS], "up_to_date", ""),
    ],
    ids=["keep-replaced", "restore-replaced", "keep-missing", "keep-ours", "keep-recorded", "keep-recorded-gone", "restore-recorded", "keep-recorded-ours-again"],
)  # fmt: skip
def test_emby_markers_of_its_own_follow_the_setting(store, factory, setting, ours, kept, shown, plan, reason):
    rec = _known_file(store)
    markers = {"enabled": True, "library_ids": None, "emby": {"on_emby_redetect": setting}}
    registry = _registry(server_config("emby", ServerType.EMBY, markers=markers))
    _published(store, rec, "emby", "item-emby", ours, basis_for=[INTRO, CREDITS], kept=kept)
    registry.get("emby").get_chapter_markers.return_value = _emby_rows(*shown)
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "emby")
    assert (row["plan"], row["plan_reason"]) == (plan, reason)


@pytest.mark.parametrize(
    ("redetect", "ours", "kept", "shown", "plan", "reason"),
    [
        ("keep_plex", [INTRO, CREDITS], None, [INTRO, PLEX_CREDITS], "keeps_plex", "Keeping Plex's credits"),
        ("restore", [INTRO, CREDITS], None, [INTRO, PLEX_CREDITS], "will_replace", ""),
        # Gone, not replaced: nothing of Plex's to keep, so ours are written again.
        ("keep_plex", [INTRO, CREDITS], None, [INTRO], "will_replace", ""),
        ("keep_plex", [INTRO, CREDITS], None, [INTRO, CREDITS], "up_to_date", ""),
        # Plex's intro replaced ours and a rescan dropped the credits: the credits go back, the intro stays Plex's.
        ("keep_plex", [INTRO, CREDITS], None, [PLEX_INTRO], "will_add", "Keeping Plex's intro"),
        (
            "keep_plex",
            [INTRO, CREDITS],
            None,
            [PLEX_INTRO, PLEX_CREDITS],
            "keeps_plex",
            "Keeping Plex's intro and credits",
        ),
        # Kept on an earlier run: the item record holds only the intro.
        ("keep_plex", [INTRO], {T.CREDITS}, [INTRO, PLEX_CREDITS], "keeps_plex", "Keeping Plex's credits"),
        ("keep_plex", [INTRO], {T.CREDITS}, [INTRO], "will_replace", ""),  # Plex dropped its credits: ours go back
        ("restore", [INTRO], {T.CREDITS}, [INTRO, PLEX_CREDITS], "will_replace", ""),  # switched to restore
        # Plex's kept credits happen to match the decision: still Plex's (unlike Emby, nothing writes ours back there).
        ("keep_plex", [INTRO], {T.CREDITS}, [INTRO, CREDITS], "keeps_plex", "Keeping Plex's credits"),
    ],
    ids=[
        "keep-replaced",
        "restore-replaced",
        "keep-missing",
        "keep-ours-shown",
        "keep-mixed",
        "keep-both",
        "keep-recorded",
        "keep-recorded-gone",
        "restore-recorded",
        "keep-recorded-equal-to-decision",
    ],
)
def test_plex_markers_replaced_by_plex_follow_on_plex_redetect(
    store, factory, redetect, ours, kept, shown, plan, reason
):
    rec = _known_file(store)
    _published(store, rec, "plex", "rk-1", ours, basis_for=[INTRO, CREDITS], kept=kept)
    markers = _plex_markers(enabled=True, redetect=redetect)
    registry = _registry(server_config("plex", ServerType.PLEX, markers=markers))
    registry.get("plex").get_markers.return_value = _plex_rows(*shown, final_credits=False)
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")
    assert (row["plan"], row["plan_reason"]) == (plan, reason)


@pytest.mark.parametrize(
    ("redetect", "credits_decided", "recorded", "shown", "plan", "reason"),
    [
        # No record of ours on the item (a first publish, a reset markers.db): Plex's differing intro is kept.
        ("keep_plex", True, None, [PLEX_INTRO, CREDITS], "keeps_plex", "Keeping Plex's intro"),
        ("restore", True, None, [PLEX_INTRO, CREDITS], "will_replace", ""),
        # We removed our intro ourselves (the record lost it), then Plex filled it.
        ("keep_plex", True, [CREDITS], [PLEX_INTRO, CREDITS], "keeps_plex", "Keeping Plex's intro"),
        # The record is stale but Plex already shows our decision: ours, not Plex's.
        ("keep_plex", True, [PLEX_INTRO, CREDITS], [INTRO, CREDITS], "up_to_date", ""),
        # Plex still shows what we left and the decision changed since: ours, so the job replaces it.
        ("keep_plex", True, [PLEX_INTRO, CREDITS], [PLEX_INTRO, CREDITS], "will_replace", ""),
        # Credits aren't decided any more and Plex replaced ours: the job leaves Plex's credits alone.
        ("keep_plex", False, [INTRO, CREDITS], [INTRO, PLEX_CREDITS], "up_to_date", ""),
    ],
    ids=[
        "keep-no-record",
        "restore-no-record",
        "keep-after-our-removal",
        "keep-stale-record",
        "keep-decision-changed",
        "keep-undecided-type-replaced",
    ],
)
def test_plex_markers_we_have_no_record_of_follow_on_plex_redetect(
    store, factory, redetect, credits_decided, recorded, shown, plan, reason
):
    decisions = {
        T.INTRO: _decided(INTRO),
        T.CREDITS: _decided(CREDITS) if credits_decided else _none(T.CREDITS),
        T.RECAP: _none(T.RECAP),
        T.PREVIEW: _none(T.PREVIEW),
    }
    rec = _known_file(store, decisions)
    if recorded is not None:
        _published(store, rec, "plex", "rk-1", recorded)  # no basis: the file publishes again on its next job
    registry = _registry(server_config("plex", ServerType.PLEX, markers=_plex_markers(enabled=True, redetect=redetect)))
    registry.get("plex").resolve_remote_path_to_item_id.return_value = "rk-1"
    registry.get("plex").get_markers.return_value = _plex_rows(*shown, final_credits=False)
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")
    assert (row["plan"], row["plan_reason"]) == (plan, reason)


def test_keep_plex_holds_on_every_path_not_only_an_unchanged_file(store, factory):
    # A forced run, a skipped or failed attempt, or another version's publish all go through the publisher's keep rule.
    rec = _known_file(store)
    _published(store, rec, "plex", "rk-1", [INTRO, CREDITS], basis_for=[INTRO])
    registry = _registry(
        server_config("plex", ServerType.PLEX, markers=_plex_markers(enabled=True, redetect="keep_plex"))
    )
    registry.get("plex").get_markers.return_value = _plex_rows(INTRO, PLEX_CREDITS, final_credits=False)
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")
    assert (row["plan"], row["plan_reason"]) == ("keeps_plex", "Keeping Plex's credits")


def test_plex_waiting_on_versions_leaves_out_the_kept_types(store, factory):
    rec = _known_file(store)
    registry = _registry(
        server_config("plex", ServerType.PLEX, markers=_plex_markers(enabled=True, redetect="keep_plex"))
    )
    registry.get("plex").get_markers.return_value = _plex_rows(PLEX_INTRO)
    _published(store, rec, "plex", "rk-1", [], basis_for=[INTRO, CREDITS], status="waiting", kept={T.INTRO})
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")
    assert (row["plan"], row["plan_reason"]) == ("waiting", "versions don't agree yet; keeping Plex's intro")


@pytest.mark.parametrize(
    ("stype", "known_item", "versions", "count"),
    [
        (ServerType.PLEX, True, 1, 1),
        (ServerType.PLEX, True, 2, 2),
        (ServerType.PLEX, True, None, None),  # Plex didn't answer
        (ServerType.PLEX, False, 2, None),  # no item: nothing to ask
        (ServerType.JELLYFIN, True, 2, None),  # one item per version: never asked
    ],
    ids=["plex-one", "plex-two", "plex-unreadable", "plex-no-item", "jellyfin"],
)
def test_plex_row_carries_the_items_version_count(store, factory, stype, known_item, versions, count):
    # Versions, not parts: a stacked file or an optimized copy isn't another version (PlexServer.get_version_count).
    _known_file(store)
    sid = stype.value
    registry = _registry(server_config(sid, stype))
    server = registry.get(sid)
    if stype is ServerType.PLEX:
        server.get_version_count.return_value = versions
    if not known_item:
        server.resolve_remote_path_to_item_id.return_value = None
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), sid)
    assert row["version_count"] == count
    if stype is not ServerType.PLEX:
        return  # only Plex's class can be asked for versions or parts
    if known_item:
        server.get_version_count.assert_called_once_with(f"item-{sid}")
    else:
        server.get_version_count.assert_not_called()
    server.get_part_durations.assert_not_called()


def test_capability_check_that_raises_reads_as_unknown_in_the_inspector(store, monkeypatch):
    fake = _PublisherFactory(raises=RuntimeError("x"))
    monkeypatch.setattr(inspect, "publisher_for", fake)
    registry = _registry(server_config("plex", ServerType.PLEX))
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")
    assert (row["capability_state"], row["error"]) == ("unknown", None)
    inspect.item_payload(PATH, registry=registry, store=store)
    assert len(fake.calls) == 2  # a failed check isn't cached


@pytest.mark.parametrize(("ours", "plan"), [([INTRO], "will_remove"), ([], "nothing_to_publish")])
def test_nothing_decided_removes_what_is_ours(store, factory, ours, plan):
    rec = _known_file(store, {t: _none(t) for t in MarkerType})
    if ours:
        _published(store, rec, "plex", "rk-1", ours)
    registry = _registry(server_config("plex", ServerType.PLEX))
    registry.get("plex").get_markers.return_value = _plex_rows(*ours)
    assert _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")["plan"] == plan


@pytest.mark.parametrize(
    ("shown", "plan"),
    [
        ([INTRO, CREDITS, Marker(T.INTRO, 1_000, 9_000, ())], "up_to_date"),
        ([INTRO, CREDITS, Marker(T.CREDITS, 1_000_000, 1_100_000, ())], "up_to_date"),
        ([Marker(T.INTRO, 1_000, 9_000, ()), CREDITS], "will_replace"),  # ours isn't served: the job sends it
        ([CREDITS], "will_replace"),
    ],
    ids=["other-intro", "other-credits", "only-others-intro", "intro-missing"],
)
def test_jellyfin_another_providers_segment_beside_ours_is_up_to_date(store, factory, shown, plan):
    # Jellyfin serves every provider's segments side by side; the job reads ours as shown (compare_shown).
    rec = _known_file(store)
    _published(store, rec, "jf", "jf-item", [INTRO, CREDITS], basis_for=[INTRO, CREDITS])
    registry = _registry(server_config("jf", ServerType.JELLYFIN))
    registry.get("jf").get_media_segments.return_value = _jf_rows(*shown)
    assert _row(inspect.item_payload(PATH, registry=registry, store=store), "jf")["plan"] == plan


@pytest.mark.parametrize(
    ("current", "plan"),
    [
        # ends inside the file compare within 1 s; credits that run to the end match anything within 2 s of it
        ([Marker(T.INTRO, 11_900, 37_900, ()), Marker(T.CREDITS, 1_290_500, DURATION - 1_500, ())], "up_to_date"),
        # Jellyfin serves credits that stop 20 s before the end: not what this app sent (lab: a rescan's segments)
        ([Marker(T.INTRO, 11_900, 37_900, ()), Marker(T.CREDITS, 1_290_500, 1_300_000, ())], "will_replace"),
        ([Marker(T.INTRO, 12_100, 37_000, ()), CREDITS], "will_replace"),
        ([Marker(T.INTRO, 11_000, 38_100, ()), CREDITS], "will_replace"),
        ([INTRO], "will_replace"),
    ],
)
def test_comparison_tolerance(store, factory, current, plan):
    _known_file(store)
    registry = _registry(server_config("jf", ServerType.JELLYFIN))
    registry.get("jf").get_media_segments.return_value = _jf_rows(*current)
    assert _row(inspect.item_payload(PATH, registry=registry, store=store), "jf")["plan"] == plan


@pytest.mark.parametrize(
    ("setup", "plan"),
    [
        ("off", "not_enabled"),
        ("nothing_decided", "nothing_to_publish"),
        ("ours_left", "will_remove"),
        ("versions_waiting", "waiting"),
        ("decided", "unknown"),
    ],
)
def test_plans_that_do_not_need_the_live_read_survive_a_failed_read(store, factory, setup, plan):
    none = {t: _none(t) for t in MarkerType}
    rec = _known_file(store, none if setup in ("nothing_decided", "ours_left") else None)
    markers = {"enabled": False, "library_ids": None} if setup == "off" else None
    if setup == "ours_left":
        _published(store, rec, "plex", "rk-1", [INTRO])
    if setup == "versions_waiting":
        _published(store, rec, "plex", "rk-1", [INTRO], basis_for=[INTRO, CREDITS])
    registry = _registry(server_config("plex", ServerType.PLEX, markers=markers))
    registry.get("plex").get_markers.return_value = None
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), "plex")
    assert row["current"] is None
    assert row["plan"] == plan


@pytest.mark.parametrize(
    ("stype", "markers", "keeps"),
    [
        (ServerType.PLEX, {"enabled": True, "plex": {"db_write_confirmed_at": CONFIRMED}}, False),
        (
            ServerType.PLEX,
            {"enabled": True, "plex": {"db_write_confirmed_at": CONFIRMED, "on_plex_redetect": "keep_plex"}},
            True,
        ),
        (ServerType.EMBY, {"enabled": True, "emby": {"on_emby_redetect": "restore"}}, False),
        (ServerType.EMBY, {"enabled": True, "emby": {"on_emby_redetect": "keep_emby"}}, True),
        (ServerType.JELLYFIN, {"enabled": True}, False),  # Jellyfin has no such setting
    ],
    ids=["plex-use-ours", "plex-keep", "emby-use-ours", "emby-keep", "jellyfin"],
)
def test_row_says_whether_the_server_keeps_its_own_markers(store, factory, stype, markers, keeps):
    sid = stype.value
    registry = _registry(server_config(sid, stype, markers={"library_ids": None, **markers}))
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), sid)
    assert row["keeps_server_markers"] is keeps


SEASON_INTRO = Marker(T.INTRO, 11_000, 37_000, ("season_audio",))


def _file_decided_by_a_file_detector(
    store, marker=CREDITS_TEXT, *, age=OLDER, kept=frozenset({T.CREDITS}), server="plex", version=None
):
    """A file whose marker rests on a file detector's answer, last published with Plex's own markers kept."""
    other = T.INTRO if marker.type is T.CREDITS else T.CREDITS
    rec = _known_file(store, {marker.type: _decided(marker), other: _none(other)})
    source = Source(marker.decided_by[-1])
    if source in (Source.CREDITS_TEXT, Source.SEASON_AUDIO):
        stored = version if version is not None else _answer_version(source.value, age)
        answer = Candidate(marker.type, marker.start_ms, marker.end_ms, source)
        store.replace_evidence(rec.id, source, [answer], version=stored)
    _published(store, rec, server, "rk-1", [], basis_for=[marker], message="Keeping Plex's credits", kept=kept)
    return rec


def _left_to_plex(payload, mtype=T.CREDITS):
    decision = payload["decisions"][mtype.value]
    return (decision["status"], decision["reason"], decision["markers"]) == ("disabled", KEPT_REASON, [])


@pytest.mark.parametrize(
    ("age", "redetect", "kept", "left"),
    [
        # Production: "3 Women", "99 Homes" and nine more showed a credits start "saved 2026-09-22" from credit text
        # v3 as today's answer. No run reads the file for a type every server keeps its own of, so nothing refreshes it.
        (OLDER, "keep_plex", {T.CREDITS}, True),
        (CURRENT, "keep_plex", {T.CREDITS}, False),  # today's detector's answer: decided, and Plex keeps its own
        (OLDER, "restore", {T.CREDITS}, False),  # switched to "Use ours": the next run reads the file and sends ours
        (CURRENT, "restore", {T.CREDITS}, False),
        (OLDER, "keep_plex", None, False),  # Plex kept nothing of that type: ours is (or will be) shown
        (CURRENT, "keep_plex", None, False),
        (OLDER, "restore", None, False),
        (CURRENT, "restore", None, False),
    ],
    ids=[
        "older-keeps-kept",
        "current-keeps-kept",
        "older-ours-kept",
        "current-ours-kept",
        "older-keeps-shown",
        "current-keeps-shown",
        "older-ours-shown",
        "current-ours-shown",
    ],
)
def test_an_older_answer_no_run_reads_again_reads_as_left_to_the_server(store, factory, age, redetect, kept, left):
    rec = _file_decided_by_a_file_detector(store, age=age, kept=kept)
    payload = inspect.item_payload(PATH, registry=_keeping_plex(redetect), store=store)
    assert _left_to_plex(payload) is left
    if not left:
        assert payload["decisions"]["credits"]["status"] == "decided"
        assert payload["decisions"]["credits"]["markers"][0]["start_ms"] == CREDITS_TEXT.start_ms
    # Only how the page reads it: the stored decision, its marker and the answer are what a publish goes on using.
    assert store.get_decisions(rec.id)[T.CREDITS].status is DecisionStatus.DECIDED
    assert store.get_markers(rec.id)[T.CREDITS][0].start_ms == CREDITS_TEXT.start_ms
    assert [e["source"] for e in payload["evidence"] if e["type"] == "credits"] == ["credits_text"]


@pytest.mark.parametrize("use_ours", [False, True], ids=["off", "on"])
def test_use_ours_is_in_the_payload_and_stops_the_kept_reading(store, factory, use_ours):
    rec = _file_decided_by_a_file_detector(store, age=OLDER, kept={T.CREDITS})
    store.set_use_ours(rec.id, use_ours)

    payload = inspect.item_payload(PATH, registry=_keeping_plex("keep_plex"), store=store)

    assert payload["use_ours"] is use_ours
    assert _left_to_plex(payload) is not use_ours
    row = _row(payload, "plex")
    assert row["plan"] == ("will_replace" if use_ours else "keeps_plex")
    assert row["plan_reason"] == ("" if use_ours else "Keeping Plex's credits")


def test_the_payload_carries_the_limits_the_page_enforces_and_names(store, factory):
    payload = inspect.item_payload(PATH, registry=_keeping_plex("keep_plex"), store=store)

    assert payload["max_credits_sections"] == 8
    assert payload["share_max_ms"] == {"intro": 300_000, "recap": 1_200_000, "credits": 1_800_000, "preview": 1_800_000}


def test_a_file_markers_db_doesnt_know_has_no_use_ours(store, factory):
    payload = inspect.item_payload(PATH, registry=_keeping_plex("keep_plex"), store=store)
    assert payload["use_ours"] is False


def test_a_file_left_to_the_server_reads_exactly_like_one_stored_that_way(store, factory, tmp_path):
    _file_decided_by_a_file_detector(store)
    stale = inspect.item_payload(PATH, registry=_keeping_plex(), store=store)
    peer_store = MarkerStore(str(tmp_path / "peer.db"), clock=lambda: datetime(2026, 9, 14, tzinfo=UTC))
    try:
        kept = TypeDecision(T.CREDITS, DecisionStatus.DISABLED, (), None, KEPT_REASON)
        rec = _known_file(peer_store, {T.CREDITS: kept, T.INTRO: _none(T.INTRO)})
        _published(peer_store, rec, "plex", "rk-1", [], basis_for=[], message="Keeping Plex's credits")
        peer = inspect.item_payload(PATH, registry=_keeping_plex(), store=peer_store)
    finally:
        peer_store.close()
    assert stale["decisions"] == peer["decisions"]
    row, peer_row = _row(stale, "plex"), _row(peer, "plex")
    assert (row["plan"], row["plan_reason"]) == (peer_row["plan"], peer_row["plan_reason"])
    assert (row["plan"], row["plan_reason"]) == ("keeps_plex", "Keeping Plex's credits")
    assert row["published"] == peer_row["published"] == []


@pytest.mark.parametrize(
    ("shown", "left", "plan"),
    [
        ((PLEX_INTRO, PLEX_CREDITS), True, "keeps_plex"),
        # Plex lost its own credits since that publish: the next job sends ours, so it reads as before the rule.
        ((PLEX_INTRO,), False, "will_add"),
        ((), False, "will_add"),
        (None, False, "unknown"),  # Plex can't be read: nothing says its marker is still there
    ],
    ids=["still-shown", "another-type-shown", "nothing-shown", "unreadable"],
)
def test_only_a_type_the_server_still_shows_reads_as_left_to_it(store, factory, shown, left, plan):
    rec = _file_decided_by_a_file_detector(store)
    registry = _keeping_plex()
    registry.get("plex").get_markers.return_value = None if shown is None else _plex_rows(*shown, final_credits=False)
    payload = inspect.item_payload(PATH, registry=registry, store=store)
    assert _left_to_plex(payload) is left
    assert _row(payload, "plex")["plan"] == plan
    if not left:
        assert payload["decisions"]["credits"]["status"] == "decided"
        assert payload["decisions"]["credits"]["markers"][0]["start_ms"] == CREDITS_TEXT.start_ms
    assert store.get_markers(rec.id)[T.CREDITS][0].start_ms == CREDITS_TEXT.start_ms


def test_season_audios_older_answer_for_a_kept_intro_reads_as_left_to_the_server_too(store, factory):
    _file_decided_by_a_file_detector(store, SEASON_INTRO, kept={T.INTRO})
    assert _left_to_plex(inspect.item_payload(PATH, registry=_keeping_plex(), store=store), T.INTRO)


def test_a_window_the_user_chose_is_not_an_older_credit_text_answer(store, factory):
    # Stored as the version plus the window's seconds above the step (``credits_answer_version``).
    chosen = _answer_version("credits_text", CURRENT) + 600 * 1000
    _file_decided_by_a_file_detector(store, version=chosen)
    assert not _left_to_plex(inspect.item_payload(PATH, registry=_keeping_plex(), store=store))


@pytest.mark.parametrize(
    "decided_by",
    [("chapters",), ("skipdb", "introdb")],
    ids=["chapters", "online"],
)
def test_a_marker_that_doesnt_rest_on_the_older_answer_stays_decided(store, factory, decided_by):
    # Credit text's older answer is stored, but the marker was decided without it: every run still asks those sources.
    marker = Marker(T.CREDITS, 1_290_000, DURATION, decided_by)
    rec = _file_decided_by_a_file_detector(store, marker)
    answer = Candidate(T.CREDITS, 1_290_000, DURATION, Source.CREDITS_TEXT)
    store.replace_evidence(rec.id, Source.CREDITS_TEXT, [answer], version=_answer_version("credits_text", OLDER))
    assert not _left_to_plex(inspect.item_payload(PATH, registry=_keeping_plex(), store=store))


def test_a_marker_the_user_locked_stays_theirs(store, factory):
    rec = _file_decided_by_a_file_detector(store)
    lock_marker(store, rec.id, (Marker(T.CREDITS, 1_290_000, DURATION, ("credits_text",), locked=True),))
    payload = inspect.item_payload(PATH, registry=_keeping_plex(), store=store)
    assert payload["decisions"]["credits"]["markers"][0]["locked"] is True


@pytest.mark.parametrize(
    ("second", "left"),
    [
        ({"enabled": True, "library_ids": None}, False),  # Jellyfin gets ours: the next run reads the file for it
        ({"enabled": False, "library_ids": None}, True),  # Intro & Credits is off there: nothing goes to it
        ({"enabled": True, "library_ids": ["other"]}, True),  # the file's library isn't selected there
    ],
    ids=["second-server-shows-ours", "second-server-off", "second-server-library-off"],
)
def test_every_server_the_markers_go_to_has_to_keep_its_own(store, factory, second, left):
    _file_decided_by_a_file_detector(store)
    registry = _registry(
        server_config("plex", ServerType.PLEX, markers=_plex_markers(enabled=True, redetect="keep_plex")),
        server_config("jf", ServerType.JELLYFIN, markers=second),
    )
    registry.get("plex").get_markers.return_value = _plex_rows(PLEX_CREDITS, final_credits=False)
    assert _left_to_plex(inspect.item_payload(PATH, registry=registry, store=store)) is left


def test_emby_keeping_its_own_names_emby(store, factory):
    _file_decided_by_a_file_detector(store, server="emby")
    markers = {"enabled": True, "library_ids": None, "emby": {"on_emby_redetect": "keep_emby"}}
    registry = _registry(server_config("emby", ServerType.EMBY, markers=markers))
    registry.get("emby").get_chapter_markers.return_value = _emby_rows(PLEX_CREDITS)
    decision = inspect.item_payload(PATH, registry=registry, store=store)["decisions"]["credits"]
    assert (decision["status"], decision["reason"], decision["markers"]) == ("disabled", "kept Emby's own marker", [])


def test_a_file_never_published_keeps_its_decision(store, factory):
    rec = _known_file(store, {T.CREDITS: _decided(CREDITS_TEXT), T.INTRO: _none(T.INTRO)})
    answer = Candidate(T.CREDITS, 1_290_000, DURATION, Source.CREDITS_TEXT)
    store.replace_evidence(rec.id, Source.CREDITS_TEXT, [answer], version=_answer_version("credits_text", OLDER))
    assert not _left_to_plex(inspect.item_payload(PATH, registry=_keeping_plex(), store=store))


def test_a_waiting_plex_item_is_still_read_from_the_stored_decision(store, factory):
    # Another type waits for the item's other versions: that is told from the publish basis of every stored marker,
    # the one left to Plex included.
    intro = Marker(T.INTRO, 11_000, 37_000, ("chapters",))
    rec = _known_file(store, {T.INTRO: _decided(intro), T.CREDITS: _decided(CREDITS_TEXT)})
    answer = Candidate(T.CREDITS, 1_290_000, DURATION, Source.CREDITS_TEXT)
    store.replace_evidence(rec.id, Source.CREDITS_TEXT, [answer], version=_answer_version("credits_text", OLDER))
    _published(store, rec, "plex", "rk-1", [], basis_for=[intro, CREDITS_TEXT], kept={T.CREDITS})
    payload = inspect.item_payload(PATH, registry=_keeping_plex(), store=store)
    assert _left_to_plex(payload)
    assert _row(payload, "plex")["plan"] == "waiting"


INTRO_KEPT = Marker(T.INTRO, 60_000, 90_000, ("chapters",))


INTRO_DECIDED_LATER = Marker(T.INTRO, 60_000, 91_500, ("chapters", "theintrodb"))


def _intro_only(marker):
    return {
        T.INTRO: _decided(marker),
        T.CREDITS: _none(T.CREDITS),
        T.RECAP: _none(T.RECAP),
        T.PREVIEW: _none(T.PREVIEW),
    }


@pytest.mark.parametrize(
    ("stype", "ours", "decided", "current", "plan"),
    [
        # A two-version Plex item (one version: the cells after the Jellyfin and Emby ones). The Plex publisher keeps
        # what is already ours when the versions agree within 2 s: nothing will change.
        (ServerType.PLEX, [INTRO_KEPT], INTRO_DECIDED_LATER, INTRO_KEPT, "up_to_date"),
        # Plex's own marker isn't ours: it is replaced by the decided times.
        (ServerType.PLEX, [], INTRO_DECIDED_LATER, Marker(T.INTRO, 60_000, 93_000, ()), "will_replace"),
        # Ours no longer agrees with the decision (more than 2 s): it is replaced.
        (ServerType.PLEX, [INTRO_KEPT], Marker(T.INTRO, 60_000, 92_500, ()), INTRO_KEPT, "will_replace"),
        # Ours agrees but Plex shows something else now: compared with the decided times as before.
        (ServerType.PLEX, [INTRO_KEPT], INTRO_DECIDED_LATER, Marker(T.INTRO, 75_000, 110_000, ()), "will_replace"),
        # Plex shows the decided times, but the publisher writes the kept ones back: a write will happen.
        (ServerType.PLEX, [INTRO_KEPT], INTRO_DECIDED_LATER, INTRO_DECIDED_LATER, "will_replace"),
        # Jellyfin and Emby write the decided times whatever they had: no keep rule.
        (ServerType.JELLYFIN, [INTRO_KEPT], INTRO_DECIDED_LATER, INTRO_KEPT, "will_replace"),
        (ServerType.EMBY, [INTRO_KEPT], INTRO_DECIDED_LATER, INTRO_KEPT, "will_replace"),
        # A one-version Plex item has nothing to agree with: the publisher writes what was decided.
        ("plex-one-version", [INTRO_KEPT], INTRO_DECIDED_LATER, INTRO_KEPT, "will_replace"),
        ("plex-one-version", [INTRO_KEPT], INTRO_DECIDED_LATER, INTRO_DECIDED_LATER, "up_to_date"),
    ],
    ids=[
        "plex-kept",
        "plex-own-marker",
        "plex-ours-disagrees",
        "plex-shows-other",
        "plex-shows-decided",
        "jellyfin-no-keep",
        "emby-no-keep",
        "plex-one-version-kept-times-replaced",
        "plex-one-version-shows-decided",
    ],
)
def test_plan_mirrors_the_plex_keep_rule(store, factory, stype, ours, decided, current, plan):
    versions = 1 if stype == "plex-one-version" else 2
    stype = ServerType.PLEX if stype == "plex-one-version" else stype
    rec = _known_file(store, _intro_only(decided))
    sid = {ServerType.PLEX: "plex", ServerType.JELLYFIN: "jf", ServerType.EMBY: "emby"}[stype]
    if ours:
        _published(store, rec, sid, "item-1", ours, basis_for=[decided])
    registry = _registry(server_config(sid, stype))
    if stype is ServerType.PLEX:
        registry.get(sid).get_markers.return_value = _plex_rows(current)
        registry.get(sid).get_version_count.return_value = versions
    elif stype is ServerType.EMBY:
        registry.get(sid).get_chapter_markers.return_value = _emby_rows(current)
    else:
        registry.get(sid).get_media_segments.return_value = _jf_rows(current)
    row = _row(inspect.item_payload(PATH, registry=registry, store=store), sid)
    assert (row["plan"], row["plan_reason"]) == (plan, "")
