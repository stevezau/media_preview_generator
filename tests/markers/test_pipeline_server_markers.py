"""Markers already on the servers, read as evidence."""

from __future__ import annotations

import os
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import ANY, call

import pytest

from media_preview_generator.ffprobe import Chapter
from media_preview_generator.markers import (
    pipeline_facts,
    pipeline_lookups,
)
from media_preview_generator.markers.decide_model import DecisionStatus
from media_preview_generator.markers.models import Candidate, Marker, MarkerType, Source
from media_preview_generator.markers.outcomes import (
    FileOutcome,
)
from media_preview_generator.markers.pipeline_context import PipelineContext
from media_preview_generator.markers.publishers.base import (
    Capability,
    CapabilityReport,
)
from media_preview_generator.markers.publishers.jellyfin import SEGMENT_TYPES
from media_preview_generator.markers.sources.online import LookupResult
from media_preview_generator.markers.sources.server_markers import READER_VERSION
from media_preview_generator.servers.base import ServerType
from tests.markers.fakes import (
    ready_publisher,
)
from tests.markers.pipeline_helpers import (
    CHAPTERS_BOTH,
    CREDITS_CH,
    CREDITS_DEFAULTS,
    DUR,
    INTRO_CH,
    INTRO_DEFAULTS,
    INTRO_ONLY,
    TIDB_INTRO,
    T,
    _clients,
    _ctx,
    _probe,
    _registry,
    _run,
    _ticks,
    another_episode,
    short_path_lock_slice,  # noqa: F401 - fixtures
    store_file,
)

_VENDOR_READ = {
    ServerType.PLEX: "get_markers",
    ServerType.JELLYFIN: "get_media_segments",
    ServerType.EMBY: "get_chapter_markers",
}


def _vendor_read(reg, sid):
    """The vendor client call that reads a server's markers."""
    return getattr(reg.get(sid), _VENDOR_READ[reg.get_config(sid).type])


def _serve_intro(reg, sid, start_ms, end_ms):
    """Make a server serve one intro marker of its own through its vendor client."""
    server = reg.get(sid)
    stype = reg.get_config(sid).type
    if stype is ServerType.PLEX:
        server.get_markers.return_value = [{"type": "intro", "start_ms": start_ms, "end_ms": end_ms, "final": False}]
    elif stype is ServerType.JELLYFIN:
        server.get_media_segments.return_value = [
            {"Type": "Intro", "StartTicks": _ticks(start_ms), "EndTicks": _ticks(end_ms)}
        ]
    else:
        server.get_chapter_markers.return_value = [
            {"marker_type": "IntroStart", "start_ms": start_ms, "name": ""},
            {"marker_type": "IntroEnd", "start_ms": end_ms, "name": ""},
        ]


class TestServerMarkers:
    def test_server_markers_confirm_online_source_and_are_read_once_before_publishing(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        _serve_intro(reg, "plex-1", 127_000, 158_000)
        clients = _clients(theintrodb=LookupResult("ok", (TIDB_INTRO,)))
        plex = ready_publisher()
        out, _ = _run(_ctx(store, reg, clients=clients, settings_raw=INTRO_ONLY), media, {"plex-1": plex})
        assert out.outcome_key == FileOutcome.PUBLISHED.value
        reg.get("plex-1").get_markers.assert_called_once_with("item-plex-1", unknown_if_hidden=True, part_durations=ANY)
        _run(_ctx(store, reg, clients=clients, settings_raw=INTRO_ONLY, force=True), media, {"plex-1": plex})
        assert reg.get("plex-1").get_markers.call_count == 1  # never re-read a server we've published to
        assert plex.write.call_args.args[1] == [Marker(T.INTRO, 127_894, 156_824, ("theintrodb", "server_markers"))]

    def test_server_markers_read_from_owner_without_markers_enabled(self, store, media):
        reg = _registry(media, ServerType.PLEX, ServerType.JELLYFIN, ServerType.EMBY)
        reg.configs_by_id["plex-1"].markers.update({"enabled": False})
        publishers = {
            "plex-1": ready_publisher(),
            "jellyfin-1": ready_publisher("jellyfin_bridge"),
            "emby-1": ready_publisher("emby_bridge"),
        }
        _run(_ctx(store, reg), media, publishers)
        for sid in ("plex-1", "jellyfin-1", "emby-1"):
            # Plex's evidence read is unknown while the item's library hides a type (its own setting off).
            hidden = (
                {"unknown_if_hidden": True, "part_durations": ANY}
                if reg.get_config(sid).type is ServerType.PLEX
                else {}
            )
            _vendor_read(reg, sid).assert_called_once_with(f"item-{sid}", **hidden)
        stored = {r.origin for r in store.evidence_rows(store.get_file(media).id) if r.source is Source.SERVER_MARKERS}
        assert stored == {"plex-1", "jellyfin-1", "emby-1"}

    def test_server_markers_alone_never_publish(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        _serve_intro(reg, "plex-1", 127_000, 158_000)
        plex = ready_publisher()
        out, _ = _run(_ctx(store, reg, settings_raw=INTRO_ONLY), media, {"plex-1": plex})
        plex.write.assert_not_called()
        assert out.outcome_key == FileOutcome.NO_MARKERS.value  # a second opinion with nothing to confirm
        decision = store.get_decisions(store.get_file(media).id)[T.INTRO]
        assert decision.status is DecisionStatus.NO_EVIDENCE
        assert (decision.proposed_start_ms, decision.proposed_end_ms) == (127_000, 158_000)

    def test_after_a_file_change_only_servers_we_never_published_to_are_read_again(self, store, media):
        reg = _registry(media, ServerType.PLEX, ServerType.JELLYFIN)
        plex, jf = ready_publisher(), ready_publisher("jellyfin_bridge")
        jf.capability.return_value = CapabilityReport(Capability.NEEDS_PLUGIN, "Install the plugin")
        for sid in ("plex-1", "jellyfin-1"):
            _serve_intro(reg, sid, 127_000, 158_000)
        clients = _clients(theintrodb=LookupResult("ok", (TIDB_INTRO,)))
        ctx = _ctx(store, reg, clients=clients, settings_raw=INTRO_ONLY)
        _run(ctx, media, {"plex-1": plex, "jellyfin-1": jf})
        assert [_vendor_read(reg, sid).call_count for sid in ("plex-1", "jellyfin-1")] == [1, 1]
        os.utime(media, ns=(8, 8))
        _run(ctx, media, {"plex-1": plex, "jellyfin-1": jf})
        assert [_vendor_read(reg, sid).call_count for sid in ("plex-1", "jellyfin-1")] == [1, 2]

    def test_force_reads_again_servers_we_never_published_to(self, store, media):
        reg = _registry(media, ServerType.PLEX, ServerType.JELLYFIN)
        reg.configs_by_id["jellyfin-1"].markers["enabled"] = False
        _run(_ctx(store, reg), media, {"plex-1": ready_publisher()})
        _run(_ctx(store, reg), media, {"plex-1": ready_publisher()})
        # once per server; the stored answers are reused
        assert [_vendor_read(reg, sid).call_count for sid in ("plex-1", "jellyfin-1")] == [1, 1]
        _run(_ctx(store, reg, force=True), media, {"plex-1": ready_publisher()})
        assert [_vendor_read(reg, sid).call_count for sid in ("plex-1", "jellyfin-1")] == [2, 2]

    def test_server_markers_after_an_empty_publish_can_be_read(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        rec = store_file(store, media)
        store.set_publish_state(rec.id, "plex-1", item_id="item-plex-1", markers=[], status="written")
        _run(_ctx(store, reg), media, {"plex-1": ready_publisher()})
        reg.get("plex-1").get_markers.assert_called_once_with("item-plex-1", unknown_if_hidden=True, part_durations=ANY)

    @pytest.mark.parametrize(
        "setup",
        [
            lambda server: setattr(server.get_markers, "return_value", None),
            lambda server: setattr(server.get_markers, "side_effect", RuntimeError("HTTP 500")),
        ],
        ids=["unreadable", "exception"],
    )
    def test_unreadable_server_markers_are_retried_next_run(self, store, media, setup):
        reg = _registry(media, ServerType.PLEX)
        server = reg.get("plex-1")
        setup(server)
        out, _ = _run(_ctx(store, reg), media, {"plex-1": ready_publisher()})
        assert out.outcome_key == FileOutcome.NO_MARKERS.value
        server.get_markers.side_effect, server.get_markers.return_value = None, []
        _run(_ctx(store, reg), media, {"plex-1": ready_publisher()})
        _run(_ctx(store, reg), media, {"plex-1": ready_publisher()})
        assert server.get_markers.call_count == 2

    def test_a_forced_read_that_gets_nothing_usable_says_the_saved_answer_counts(
        self, store, media, loguru_caplog, every_file_logged
    ):
        reg = _registry(media, ServerType.PLEX)
        server = reg.get("plex-1")
        server.get_markers.return_value = []
        _run(_ctx(store, reg), media, {"plex-1": ready_publisher()})
        server.get_markers.return_value = None
        loguru_caplog.clear()

        _run(_ctx(store, reg, force=True), media, {"plex-1": ready_publisher()})

        (line,) = [r.getMessage() for r in loguru_caplog.records if "'s own markers" in r.getMessage()]
        assert "couldn't be used now, using the answer saved " in line

    def test_versions_sharing_an_item_never_read_our_own_plex_or_emby_markers_back(self, store, tmp_path):
        # Plex (and Emby) can't tell our rows from their own and show one set per item, so once version B is
        # published, version A must not count those markers as a second source. Jellyfin's reader skips ours itself.
        folder = tmp_path / "media" / "tv" / "Rick and Morty (2013) {tvdb-275274}" / "Season 01"
        folder.mkdir(parents=True)
        version_a = str(folder / "Rick and Morty (2013) - S01E01 - Pilot - 1080p.mkv")
        version_b = str(folder / "Rick and Morty (2013) - S01E01 - Pilot - 2160p.mkv")
        for path in (version_a, version_b):
            Path(path).write_bytes(b"x" * 10)
        types = (ServerType.PLEX, ServerType.JELLYFIN, ServerType.EMBY)
        reg = _registry(version_a, *types)
        configs = reg.configs_by_id
        for sid in configs:
            reg.get(sid).resolve_remote_path_to_item_id.return_value = "shared-item"
            _serve_intro(reg, sid, 126_771, 157_068)
        reg.get("jellyfin-1").get_bridge_markers.return_value = [
            {"type": "Intro", "startTicks": _ticks(126_771), "endTicks": _ticks(157_068)}
        ]
        rec_b = store_file(store, version_b)
        for sid in configs:
            store.set_publish_state(rec_b.id, sid, item_id="shared-item", markers=[INTRO_CH], status="written")
            store.set_item_publish_state(sid, "shared-item", [INTRO_CH], "written")
        pubs = {
            "plex-1": ready_publisher(),
            "jellyfin-1": ready_publisher("jellyfin_bridge", ("intro", "credits", "recap")),
            "emby-1": ready_publisher("emby_bridge"),
        }
        out, _ = _run(
            _ctx(store, reg, settings_raw={"detect": {"recap": True}}), version_a, pubs, probe=_probe(CHAPTERS_BOTH)
        )
        reg.get("plex-1").get_markers.assert_not_called()
        reg.get("emby-1").get_chapter_markers.assert_not_called()
        reg.get("jellyfin-1").get_media_segments.assert_called_once_with("shared-item")
        reg.get("jellyfin-1").get_bridge_markers.assert_called_once_with("shared-item")  # ours are left out
        stored = [r for r in store.evidence_rows(store.get_file(version_a).id) if r.source is Source.SERVER_MARKERS]
        assert [(r.origin, r.type) for r in stored] == [("jellyfin-1", None)]
        assert out.outcome_key == FileOutcome.PUBLISHED.value

    @pytest.mark.parametrize(
        ("serves_intro", "later", "published_first", "read_again"),
        [
            (False, timedelta(hours=12), False, False),
            (False, timedelta(days=1), False, False),
            (False, timedelta(days=1, seconds=1), False, True),
            (True, timedelta(days=30), False, False),
            (False, timedelta(days=2), True, False),
        ],
        ids=["empty-12h", "empty-exactly-a-day", "empty-after-a-day", "markers-30d", "empty-but-we-published"],
    )
    def test_empty_server_answers_are_read_again_after_a_day(
        self, clocked_store, media, serves_intro, later, published_first, read_again
    ):
        # Plex may detect the intro overnight after the webhook job read nothing.
        store, clock = clocked_store
        reg = _registry(media, ServerType.PLEX)
        if serves_intro:
            _serve_intro(reg, "plex-1", 127_000, 158_000)
        raw = {"detect": {"recap": True}} if published_first else INTRO_ONLY
        probe = _probe(CHAPTERS_BOTH if published_first else ())
        _run(
            _ctx(store, reg, settings_raw=raw, now=clock),
            media,
            {"plex-1": ready_publisher()},
            probe=probe,
        )
        clock.now += later
        _run(_ctx(store, reg, settings_raw=raw, now=clock), media, {"plex-1": ready_publisher()})
        server = reg.get("plex-1")
        assert server.get_markers.call_count == (2 if read_again else 1)
        server.get_markers.assert_called_with("item-plex-1", unknown_if_hidden=True, part_durations=ANY)

    def test_a_sibling_publish_landing_during_the_read_discards_the_answer(self, store, tmp_path):
        folder = tmp_path / "media" / "movies" / "Toy Story (1995) {tmdb-862}"
        folder.mkdir(parents=True)
        version_a, version_b = (
            str(folder / "Toy Story (1995) - 1080p.mkv"),
            str(folder / "Toy Story (1995) - 2160p.mkv"),
        )
        for path in (version_a, version_b):
            Path(path).write_bytes(b"x" * 10)
        reg = _registry(version_a, ServerType.PLEX)
        server = reg.get("plex-1")
        server.resolve_remote_path_to_item_id.return_value = "42"

        def plex_markers(item_id, **_kwargs):
            rec_b = store_file(store, version_b, is_movie=True)
            store.set_publish_state(rec_b.id, "plex-1", item_id="42", markers=[CREDITS_CH], status="written")
            store.set_item_publish_state("plex-1", "42", [CREDITS_CH], "written")
            return [{"type": "credits", "start_ms": 1_295_000, "end_ms": DUR, "final": True}]

        server.get_markers.side_effect = plex_markers
        _run(_ctx(store, reg), version_a, {"plex-1": ready_publisher()})
        server.get_markers.assert_called_once_with("42", unknown_if_hidden=True, part_durations=ANY)
        assert store.evidence_fetched_at(store.get_file(version_a).id, Source.SERVER_MARKERS, "plex-1") is None

    def test_server_without_the_item_is_not_read(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        reg.get("plex-1").resolve_remote_path_to_item_id.return_value = None
        _run(_ctx(store, reg), media, {"plex-1": ready_publisher()})
        reg.get("plex-1").get_markers.assert_not_called()

    @pytest.mark.parametrize(("force", "reads"), [(False, 1), (True, 2)], ids=["next-job", "forced"])
    def test_after_we_published_there_only_a_forced_run_reads_jellyfin_again(self, store, media, force, reads):
        reg = _registry(media, ServerType.JELLYFIN)
        _serve_intro(reg, "jellyfin-1", 127_000, 158_000)
        jf = ready_publisher("jellyfin_bridge")
        clients = _clients(theintrodb=LookupResult("ok", (TIDB_INTRO,)))
        _run(_ctx(store, reg, clients=clients, settings_raw=INTRO_ONLY), media, {"jellyfin-1": jf})
        assert jf.write.call_count == 1
        ctx = _ctx(store, reg, clients=clients, settings_raw=INTRO_ONLY, force=force)
        out, _ = _run(ctx, media, {"jellyfin-1": jf})
        assert reg.get("jellyfin-1").get_media_segments.call_args_list == [call("item-jellyfin-1")] * reads
        assert out.outcome_key == FileOutcome.UP_TO_DATE.value

    @pytest.mark.parametrize("asked_by", ["force", "redo_older"])
    def test_redetecting_drops_an_intro_jellyfin_no_longer_has(self, store, media, asked_by):
        """With credits published there, the intro it had once would contradict the other sources for good."""
        reg = _registry(media, ServerType.JELLYFIN)
        jellyfin, publisher = reg.get("jellyfin-1"), ready_publisher("jellyfin_bridge")
        _serve_intro(reg, "jellyfin-1", 127_000, 158_000)
        _run(_ctx(store, reg), media, {"jellyfin-1": publisher}, probe=_probe(CHAPTERS_BOTH))
        rec = store.get_file(media)
        published = store.get_publish_state(rec.id, "jellyfin-1").markers
        assert MarkerType.CREDITS in {m.type for m in published}

        ours = [(SEGMENT_TYPES[m.type], _ticks(m.start_ms), _ticks(m.end_ms)) for m in published]
        jellyfin.get_media_segments.return_value = [
            {"Type": kind, "StartTicks": start, "EndTicks": end} for kind, start, end in ours
        ]
        jellyfin.get_bridge_markers.return_value = [
            {"type": kind, "startTicks": start, "endTicks": end} for kind, start, end in ours
        ]
        _run(_ctx(store, reg, **{asked_by: True}), media, {"jellyfin-1": publisher}, probe=_probe(CHAPTERS_BOTH))
        stored = [r for r in store.evidence_rows(rec.id) if r.source is Source.SERVER_MARKERS]
        assert [(r.origin, r.type) for r in stored] == [("jellyfin-1", None)]


# A season of Blu-rays: the markers Plex serves (its own detection, prod), IntroDB's
# outro and SkipDB's duration-matched outro (recorded answers), and the credits Plex must be left with. Each file's
# post-credits scene starts where Plex's non-final credits end.
RM_S01 = {
    "S01E06": (
        1_288_928,
        [
            {"type": "credits", "start_ms": 1_192_035, "end_ms": 1_218_035, "final": False},
            {"type": "credits", "start_ms": 1_264_035, "end_ms": 1_288_928, "final": True},
        ],
        (1_191_000, 1_288_000),
        (1_282_000, 1_289_000),
        (1_191_000, 1_218_035),
    ),
    "S01E07": (
        1_321_570,
        [{"type": "credits", "start_ms": 1_239_413, "end_ms": 1_267_413, "final": False}],
        (1_239_000, 1_321_000),
        (1_314_000, 1_321_000),
        (1_239_000, 1_267_413),
    ),
    "S01E08": (
        1_335_752,
        [{"type": "credits", "start_ms": 1_250_176, "end_ms": 1_286_176, "final": False}],
        (1_249_000, 1_335_000),
        (1_329_000, 1_336_000),
        (1_249_000, 1_286_176),
    ),
}


S03E05_BLURAY_MS = 1_444_574


IDB_S03E05_INTRO = LookupResult("ok", (Candidate(T.INTRO, 24_046, 114_105, Source.INTRODB),))


class TestServerMarkersFromVendors:
    """Markers already on servers, read through the vendor clients (no reader patched), all the way to decide()."""

    @pytest.mark.parametrize("episode", list(RM_S01))
    def test_plex_credits_shorten_crowd_credits_that_would_skip_the_post_credits_scene(self, store, media, episode):
        duration, plex_rows, outro, skip_outro, published = RM_S01[episode]
        reg = _registry(media, ServerType.PLEX)
        plex_server = reg.get("plex-1")
        plex_server.get_markers.return_value = plex_rows
        plex_server.get_part_durations.return_value = [duration]
        clients = _clients(
            introdb=LookupResult("ok", (Candidate(T.CREDITS, *outro, Source.INTRODB),)),
            skipdb=LookupResult("ok", (Candidate(T.CREDITS, *skip_outro, Source.SKIPDB),)),
        )
        plex = ready_publisher()
        out, _ = _run(
            _ctx(store, reg, clients=clients, settings_raw=CREDITS_DEFAULTS),
            media,
            {"plex-1": plex},
            probe=_probe(duration=duration),
        )
        # Plex's end cards after the post-credits scene follow as their own credits marker (#449).
        later = [
            Marker(T.CREDITS, r["start_ms"], duration if r["final"] else r["end_ms"], ("server_markers",))
            for r in plex_rows
            if r["start_ms"] > published[1] + 15_000
        ]
        assert plex.write.call_args.args == (
            "item-plex-1",
            [Marker(T.CREDITS, *published, ("introdb", "server_markers")), *later],
        )
        assert out.outcome_key == FileOutcome.PUBLISHED.value
        stored = [c for c in store.get_evidence(store.get_file(media).id) if c.source is Source.SERVER_MARKERS]
        # Plex's final credits run to the end of the file.
        assert [(c.start_ms, c.end_ms) for c in stored] == [
            (r["start_ms"], None if r["final"] else r["end_ms"]) for r in plex_rows
        ]
        plex_server.get_markers.assert_called_once_with("item-plex-1", unknown_if_hidden=True, part_durations=ANY)
        plex_server.get_part_durations.assert_called_once_with("item-plex-1")

    @pytest.mark.parametrize(
        ("stype", "durations", "ours", "shortened"),
        [
            (ServerType.PLEX, [DUR], False, True),
            (ServerType.PLEX, [DUR, DUR - 60_000], False, False),  # another cut of the item: not evidence
            (ServerType.JELLYFIN, None, False, True),
            (ServerType.JELLYFIN, None, True, False),  # the segment is the one our Bridge plugin serves
        ],
        ids=["plex-own", "plex-other-cut", "jellyfin-own", "jellyfin-ours"],
    )
    def test_the_servers_own_credits_shorten_an_early_end_credits_chapter(
        self, store, media, stype, durations, ours, shortened
    ):
        # "End Credits" chapters start on the last story shots, and
        # the server's own credits start later, on the roll.
        reg = _registry(media, stype)
        sid = f"{stype.value}-1"
        server = reg.get(sid)
        if stype is ServerType.PLEX:
            server.get_markers.return_value = [{"type": "credits", "start_ms": 1_255_500, "end_ms": DUR, "final": True}]
            server.get_part_durations.return_value = durations
        else:
            server.get_media_segments.return_value = [
                {"Type": "Outro", "StartTicks": _ticks(1_255_500), "EndTicks": _ticks(DUR)}
            ]
            if ours:
                server.get_bridge_markers.return_value = [
                    {"type": "Outro", "startTicks": _ticks(1_255_500), "endTicks": _ticks(DUR)}
                ]
        pub = ready_publisher() if stype is ServerType.PLEX else ready_publisher("jellyfin_bridge")
        chapters = (Chapter(0, 1_239_000, "Chapter 1"), Chapter(1_239_000, None, "End Credits"))
        _run(_ctx(store, reg, settings_raw=CREDITS_DEFAULTS), media, {sid: pub}, probe=_probe(chapters))
        decision = store.get_decisions(store.get_file(media).id)[T.CREDITS]
        if shortened:
            expected = Marker(T.CREDITS, 1_255_500, DUR, ("chapters", "server_markers"))
            assert decision.reason == f"chapters; start shortened to the server's own marker ({sid})"
        else:
            expected = Marker(T.CREDITS, 1_239_000, DUR, ("chapters",))
            assert decision.reason == "chapters"
        assert pub.write.call_args.args == (f"item-{sid}", [expected])

    @pytest.mark.parametrize(
        ("setup", "marker"),
        [
            # Plex's own credits start 16.5 s after the chapter: the start moves
            (
                "plex-shortens",
                Marker(T.CREDITS, 1_255_500, DUR, ("chapters", "server_markers")),
            ),
            # Plex's own credits and an importer plugin's copy on Jellyfin both agree with the chapter: two groups give
            # the chapter an earlier end, still credited to chapters and server markers only
            (
                "plex-and-imported-copy",
                Marker(T.CREDITS, 1_239_000, 1_290_000, ("chapters", "server_markers", "server_markers_imported")),
            ),
        ],
    )
    def test_chapters_backed_only_by_server_markers_keep_the_search_open(self, clocked_store, media, setup, marker):
        # Server markers never decide alone, so chapters + server markers still count as chapters alone: the free
        # sources are asked again when their "no data" answer is due, TheIntroDB isn't spent on it at Low.
        store, clock = clocked_store
        if setup == "plex-shortens":
            reg = _registry(media, ServerType.PLEX)
            plex_rows = [{"type": "credits", "start_ms": 1_255_500, "end_ms": DUR, "final": True}]
        else:
            reg = _registry(media, ServerType.PLEX, ServerType.JELLYFIN)
            reg.configs_by_id["jellyfin-1"].markers["enabled"] = False
            jellyfin = reg.get("jellyfin-1")
            jellyfin.get_plugin_names.return_value = ["IntroDB"]
            jellyfin.get_media_segments.return_value = [
                {"Type": "Outro", "StartTicks": _ticks(1_240_000), "EndTicks": _ticks(1_290_000)}
            ]
            plex_rows = [{"type": "credits", "start_ms": 1_241_000, "end_ms": 1_300_000, "final": False}]
        reg.get("plex-1").get_markers.return_value = plex_rows
        reg.get("plex-1").get_part_durations.return_value = [DUR]
        clients = _clients()
        raw = {"sources": [{"id": "theintrodb", "enabled": True}], "detect": {"intro": False, "credits": True}}
        chapters = (Chapter(0, 1_239_000, "Chapter 1"), Chapter(1_239_000, None, "End Credits"))
        for _ in range(2):
            ctx = _ctx(store, reg, clients=clients, settings_raw=raw, now=clock)
            ctx.priority = lambda: 3
            _run(ctx, media, {"plex-1": ready_publisher()}, probe=_probe(chapters))
            assert store.get_markers(store.get_file(media).id)[T.CREDITS][0] == marker
            clock.now += pipeline_lookups.no_data_retry(store.get_file(media).id) + timedelta(seconds=1)
        assert (len(clients["introdb"].calls), len(clients["skipdb"].calls)) == (2, 2)
        assert clients["theintrodb"].calls == []

    @pytest.mark.parametrize(
        ("recheck", "later", "first_answer", "read_again"),
        [
            (False, timedelta(days=2), "empty", False),
            (True, timedelta(days=2), "empty", True),
            (True, timedelta(hours=12), "empty", False),
            (True, timedelta(days=1), "empty", False),
            (True, timedelta(days=2), "unusable", True),
            (True, timedelta(hours=12), "unusable", False),
            (True, timedelta(days=2), "has-markers", False),
        ],
        ids=[
            "normal-job", "check-servers", "check-servers-12h", "check-servers-exactly-a-day", "check-servers-unusable",
            "check-servers-unusable-12h", "check-servers-markers-stored",
        ],
    )  # fmt: skip
    def test_check_servers_asks_a_decided_files_server_again_once_its_empty_answer_is_a_day_old(
        self, clocked_store, media, recheck, later, first_answer, read_again
    ):
        # A webhook import is checked before Plex's own credits detection runs. Check servers reads Plex again a day
        # later, and Plex's credits then shorten the decided start (rule 7); a normal run never asks again.
        store, clock = clocked_store
        reg = _registry(media, ServerType.PLEX, ServerType.JELLYFIN)
        reg.configs_by_id["plex-1"].markers["enabled"] = False  # Plex only lends evidence
        plex_server = reg.get("plex-1")
        plex_server.get_part_durations.return_value = [DUR]
        plex_credits = [{"type": "credits", "start_ms": 1_255_500, "end_ms": DUR, "final": True}]
        plex_server.get_markers.return_value = {"empty": [], "unusable": None, "has-markers": plex_credits}[
            first_answer
        ]
        jellyfin = ready_publisher("jellyfin_bridge")
        clients = _clients(
            introdb=LookupResult("ok", (Candidate(T.CREDITS, 1_239_000, None, Source.INTRODB),)),
            skipdb=LookupResult("ok", (Candidate(T.CREDITS, 1_241_000, None, Source.SKIPDB),)),
        )
        ctx = _ctx(store, reg, clients=clients, settings_raw=CREDITS_DEFAULTS, now=clock)
        _run(ctx, media, {"jellyfin-1": jellyfin})
        first = store.get_markers(store.get_file(media).id)[T.CREDITS][0]
        clock.now += later
        plex_server.get_markers.return_value = plex_credits  # Plex detected its credits since
        ctx = _ctx(store, reg, clients=clients, settings_raw=CREDITS_DEFAULTS, now=clock)
        ctx.recheck_empty_server_markers = recheck
        _run(ctx, media, {"jellyfin-1": jellyfin})
        assert plex_server.get_markers.call_count == (2 if read_again else 1)
        credits = store.get_markers(store.get_file(media).id)[T.CREDITS][0]
        if read_again:
            assert first.start_ms < 1_255_500 and credits.start_ms == 1_255_500
            assert "server_markers" in credits.decided_by
            assert jellyfin.write.call_args.args[1] == [credits]  # published through the pipeline
        else:
            assert credits == first

    @pytest.mark.parametrize("recheck", [False, True], ids=["normal-job", "check-servers"])
    @pytest.mark.parametrize(("first_answer", "read_again"), [("unusable", True), ("empty", False)])
    def test_with_a_type_still_undecided_check_servers_reads_a_server_like_a_normal_job(
        self, clocked_store, media, recheck, first_answer, read_again
    ):
        # No source knows the credits, so they stay undecided. An unusable answer is read again on every run; an
        # empty one only once it is a day old, whatever the job.
        store, clock = clocked_store
        reg = _registry(media, ServerType.PLEX, ServerType.JELLYFIN)
        reg.configs_by_id["plex-1"].markers["enabled"] = False  # Plex only lends evidence
        plex_server = reg.get("plex-1")
        plex_server.get_part_durations.return_value = [DUR]
        plex_server.get_markers.return_value = {"empty": [], "unusable": None}[first_answer]
        jellyfin = ready_publisher("jellyfin_bridge")
        ctx = _ctx(store, reg, clients=_clients(), settings_raw=CREDITS_DEFAULTS, now=clock)
        _run(ctx, media, {"jellyfin-1": jellyfin})
        assert next(iter(store.get_markers(store.get_file(media).id).get(T.CREDITS, ())), None) is None
        clock.now += timedelta(hours=12)
        ctx = _ctx(store, reg, clients=_clients(), settings_raw=CREDITS_DEFAULTS, now=clock)
        ctx.recheck_empty_server_markers = recheck
        _run(ctx, media, {"jellyfin-1": jellyfin})
        assert plex_server.get_markers.call_count == (2 if read_again else 1)
        # Only Check servers counts a re-read that failed; a normal job's reads never move its backoff.
        counted = recheck and first_answer == "unusable"
        due = store.server_recheck_due(
            store.get_file(media).id, "plex-1", now=clock.now + timedelta(hours=25), after=pipeline_facts.RECHECK_AFTER
        )
        assert due is not counted  # a counted re-read moves the next one two days out

    @pytest.mark.parametrize(
        ("recheck", "read_again"), [(False, True), (True, False)], ids=["normal-job", "check-servers"]
    )
    def test_with_a_type_still_undecided_an_empty_answer_read_again_once_waits_for_the_backoff_on_check_servers(
        self, clocked_store, media, recheck, read_again
    ):
        # One re-read already counted, so Check servers' next step is 2 days; the answer is 36 h old. A normal job's
        # empty-answer retry (1 day) reads it.
        store, clock = clocked_store
        reg = _registry(media, ServerType.PLEX, ServerType.JELLYFIN)
        reg.configs_by_id["plex-1"].markers["enabled"] = False
        plex_server = reg.get("plex-1")
        plex_server.get_part_durations.return_value = [DUR]
        plex_server.get_markers.return_value = []
        jellyfin = ready_publisher("jellyfin_bridge")
        _run(_ctx(store, reg, clients=_clients(), settings_raw=CREDITS_DEFAULTS, now=clock), media,
             {"jellyfin-1": jellyfin})  # fmt: skip
        rec = store.get_file(media)
        store.replace_evidence(rec.id, Source.SERVER_MARKERS, [], origin="plex-1", version=READER_VERSION)  # read again
        clock.now += timedelta(hours=36)
        ctx = _ctx(store, reg, clients=_clients(), settings_raw=CREDITS_DEFAULTS, now=clock)
        ctx.recheck_empty_server_markers = recheck
        _run(ctx, media, {"jellyfin-1": jellyfin})
        assert plex_server.get_markers.call_count == (2 if read_again else 1)

    @pytest.mark.parametrize("cause", ["read-always-fails", "other-cut-on-the-item"])
    def test_check_servers_stops_asking_a_server_whose_read_never_works_after_five_re_reads(
        self, clocked_store, media, cause
    ):
        # Sixty daily Check servers runs: each takes the file only when its backoff is due, and the pipeline's failed
        # re-read counts. Then Plex serves usable markers and a forced run reads them: the count starts again.
        store, clock = clocked_store
        reg = _registry(media, ServerType.PLEX, ServerType.JELLYFIN)
        reg.configs_by_id["plex-1"].markers["enabled"] = False  # Plex only lends evidence
        plex_server = reg.get("plex-1")
        plex_credits = [{"type": "credits", "start_ms": 1_255_500, "end_ms": DUR, "final": True}]
        if cause == "read-always-fails":
            plex_server.get_part_durations.return_value = [DUR]
            plex_server.get_markers.return_value = None
        else:
            plex_server.get_part_durations.return_value = [DUR, DUR - 60_000]
            plex_server.get_markers.return_value = plex_credits
        jellyfin = ready_publisher("jellyfin_bridge")
        clients = _clients(
            introdb=LookupResult("ok", (Candidate(T.CREDITS, 1_239_000, None, Source.INTRODB),)),
            skipdb=LookupResult("ok", (Candidate(T.CREDITS, 1_241_000, None, Source.SKIPDB),)),
        )

        def run(**kwargs):
            ctx = _ctx(store, reg, clients=clients, settings_raw=CREDITS_DEFAULTS, now=clock, **kwargs)
            ctx.recheck_empty_server_markers = not kwargs
            _run(ctx, media, {"jellyfin-1": jellyfin})

        run(force=True)  # the webhook run: credits decided, Plex's answer unusable
        rec = store.get_file(media)
        [answer] = [r for r in store.evidence_rows(rec.id) if r.origin == "plex-1"]
        assert answer.detail == pipeline_facts.UNUSABLE_SERVER_MARKERS_DETAIL
        reads = plex_server.get_markers.call_count
        passes = []
        for day in range(1, 61):
            clock.now = datetime(2026, 9, 13, tzinfo=UTC) + timedelta(days=day, minutes=day)
            due = store.server_rechecks_due(
                ["plex-1", "jellyfin-1"], now=clock.now, after=pipeline_facts.RECHECK_AFTER, limit=10
            )
            if due:
                passes.append(day)
                run()
                store.mark_server_rechecks_taken(due)  # as Check servers does once the file ran
        assert passes == [1, 3, 7, 15, 31]
        assert plex_server.get_markers.call_count == reads + 5
        assert [r for r in store.evidence_rows(rec.id) if r.origin == "plex-1"] == [answer]  # the answer is kept
        plex_server.get_part_durations.return_value = [DUR]
        plex_server.get_markers.return_value = plex_credits
        run(force=True)
        # The count started again: an empty answer is due after the first step, which it never is after five re-reads.
        store.replace_evidence(rec.id, Source.SERVER_MARKERS, [], origin="plex-1", version=READER_VERSION)
        assert store.server_recheck_due(
            rec.id, "plex-1", now=clock.now + timedelta(days=1, seconds=1), after=pipeline_facts.RECHECK_AFTER
        )

    def test_an_unusable_answer_replaces_an_older_readers_answer_so_the_backoff_applies(self, store, media):
        # A library that hides a type answers None. An answer stored by an older reader (the "none" a hidden library
        # used to give) is replaced by the unusable one at this version, so a run with everything decided doesn't ask
        # again on every run while the library stays hidden.
        reg = _registry(media, ServerType.PLEX, ServerType.JELLYFIN)
        reg.configs_by_id["plex-1"].markers["enabled"] = False  # Plex only lends evidence
        plex_server = reg.get("plex-1")
        plex_server.get_part_durations.return_value = [DUR]
        jellyfin = ready_publisher("jellyfin_bridge")
        clients = _clients(
            introdb=LookupResult("ok", (Candidate(T.CREDITS, 1_239_000, None, Source.INTRODB),)),
            skipdb=LookupResult("ok", (Candidate(T.CREDITS, 1_241_000, None, Source.SKIPDB),)),
        )

        def run(**kwargs):
            _run(
                _ctx(store, reg, clients=clients, settings_raw=CREDITS_DEFAULTS, **kwargs),
                media,
                {"jellyfin-1": jellyfin},
            )

        run(force=True)  # credits decided; Plex answered "none"
        rec = store.get_file(media)
        store.replace_evidence(rec.id, Source.SERVER_MARKERS, [], origin="plex-1", version=READER_VERSION - 1)
        plex_server.get_markers.return_value = None  # its library now hides a type
        reads = plex_server.get_markers.call_count

        run()  # the older reader's answer is due: read again, unusable
        run()  # everything decided: an unusable answer at this version waits for Check servers' backoff

        rows = [r for r in store.evidence_rows(rec.id) if r.origin == "plex-1"]
        assert [(r.source, r.type, r.detail) for r in rows] == [
            (Source.SERVER_MARKERS, None, pipeline_facts.UNUSABLE_SERVER_MARKERS_DETAIL)
        ]
        assert store.evidence_version(rec.id, Source.SERVER_MARKERS, "plex-1") == READER_VERSION
        assert plex_server.get_markers.call_count == reads + 1

    def test_a_pipeline_context_doesnt_ask_servers_again_unless_the_job_checks_servers(self):
        assert (
            PipelineContext(
                registry=None, config=None, settings=None, store=None, priority=lambda: 3, ffprobe="ffprobe"
            ).recheck_empty_server_markers
            is False
        )

    @pytest.mark.parametrize("case", ["plex-cant-publish", "other-cut-item", "published-server"])
    def test_with_everything_decided_a_server_is_read_only_the_first_time(self, clocked_store, media, case):
        # Credits decided by IntroDB + SkipDB before the servers come up. Runs two days apart, so the empty-answer
        # retry (1 day) would be due every time: a decided file reads each server once, whatever it answered.
        store, clock = clocked_store
        types = (ServerType.PLEX,) if case != "other-cut-item" else (ServerType.PLEX, ServerType.JELLYFIN)
        reg = _registry(media, *types)
        plex_server = reg.get("plex-1")
        plex = ready_publisher()
        publishers = {"plex-1": plex}
        if case == "plex-cant-publish":
            plex.capability.return_value = CapabilityReport(Capability.NEEDS_LOCAL_DB, "Plex's database isn't local")
        elif case == "other-cut-item":
            # Plex only lends evidence here; its item has a second version 60 s shorter, so its markers aren't used.
            reg.configs_by_id["plex-1"].markers["enabled"] = False
            plex_server.get_markers.return_value = [
                {"type": "credits", "start_ms": 1_255_500, "end_ms": DUR, "final": True}
            ]
            plex_server.get_part_durations.return_value = [DUR, DUR - 60_000]
            publishers = {"jellyfin-1": ready_publisher("jellyfin_bridge")}
        clients = _clients(
            introdb=LookupResult("ok", (Candidate(T.CREDITS, 1_239_000, None, Source.INTRODB),)),
            skipdb=LookupResult("ok", (Candidate(T.CREDITS, 1_241_000, None, Source.SKIPDB),)),
        )
        reads = []
        for _ in range(4):
            before = plex_server.get_markers.call_count
            ctx = _ctx(store, reg, clients=clients, settings_raw=CREDITS_DEFAULTS, now=clock)
            _run(ctx, media, publishers)
            reads.append(plex_server.get_markers.call_count - before)
            decision = store.get_decisions(store.get_file(media).id)[T.CREDITS]
            assert decision.status is DecisionStatus.DECIDED
            clock.now += timedelta(days=2)
        assert reads == [1, 0, 0, 0]
        if case == "published-server":
            plex.write.assert_called_once()
        else:
            plex.write.assert_not_called()

    @pytest.mark.parametrize(
        ("stype", "durations", "expected"),
        [
            (ServerType.PLEX, [S03E05_BLURAY_MS], DecisionStatus.DECIDED),
            (ServerType.PLEX, [S03E05_BLURAY_MS, S03E05_BLURAY_MS - 1_500], DecisionStatus.DECIDED),
            (ServerType.PLEX, [S03E05_BLURAY_MS, S03E05_BLURAY_MS - 60_000], DecisionStatus.NO_EVIDENCE),
            (ServerType.PLEX, None, DecisionStatus.NO_EVIDENCE),
            # Each Emby version is its own item with its own markers: no duration check, so one row covers
            # Emby (the versions an item lists are test_emby_markers_count_only_for_this_files_own_version's).
            (ServerType.EMBY, None, DecisionStatus.DECIDED),
        ],
        ids=["plex-one-version", "plex-same-cut", "plex-other-cut", "plex-unreadable", "emby"],
    )
    def test_item_wide_markers_are_evidence_only_when_every_version_is_this_cut(
        self, store, media, stype, durations, expected
    ):
        # Plex's intro was detected on the WEB version; this file is the Blu-ray with a longer cold open.
        reg = _registry(media, stype)
        sid = f"{stype.value}-1"
        server = reg.get(sid)
        if stype is ServerType.PLEX:
            server.get_markers.return_value = [{"type": "intro", "start_ms": 24_500, "end_ms": 113_900, "final": False}]
            server.get_part_durations.return_value = durations
        else:
            server.get_chapter_markers.return_value = [
                {"marker_type": "IntroStart", "start_ms": 24_500, "name": ""},
                {"marker_type": "IntroEnd", "start_ms": 113_900, "name": ""},
            ]
        clients = _clients(introdb=IDB_S03E05_INTRO)
        ctx = _ctx(store, reg, clients=clients, settings_raw=INTRO_DEFAULTS)
        _run(ctx, media, {sid: ready_publisher()}, probe=_probe(duration=S03E05_BLURAY_MS))
        rec = store.get_file(media)
        decision = store.get_decisions(rec.id)[T.INTRO]
        assert decision.status is expected
        stored = [c for c in store.get_evidence(rec.id) if c.source is Source.SERVER_MARKERS]
        if expected is DecisionStatus.DECIDED:
            assert store.get_markers(rec.id)[T.INTRO][0] == Marker(
                T.INTRO, 24_500, 114_105, ("introdb", "server_markers")
            )
            assert stored == [Candidate(T.INTRO, 24_500, 113_900, Source.SERVER_MARKERS, origin=sid)]
        else:
            # No marker is stored, only the note that the answer couldn't be used: a run that still needs
            # evidence reads the server again.
            assert stored == []
            assert decision.reason == "only IntroDB has the intro; an online answer needs a check against the file"
            assert store.get_markers(rec.id) == {}
        if stype is ServerType.PLEX:
            server.get_part_durations.assert_called_once_with(f"item-{sid}")

    def test_an_emby_item_listing_another_cut_is_read_once_not_on_every_run(self, store, media):
        # Under user-id auth Emby lists every version with the item. Its markers used to be stored as "unusable" and
        # read again on every run that still needed evidence; now they are the item's own answer, read once.
        reg = _registry(media, ServerType.EMBY)
        server = reg.get("emby-1")
        server.get_chapter_markers.return_value = [
            {"marker_type": "IntroStart", "start_ms": 24_500, "name": ""},
            {"marker_type": "IntroEnd", "start_ms": 113_900, "name": ""},
        ]
        other_cut = media.replace("Pilot", "Pilot - Extended")
        server.get_chapters_and_versions.side_effect = lambda item_id: (
            server.get_chapter_markers(item_id),
            [(other_cut, "99"), (media, "item-emby-1")],
        )
        ctx = _ctx(store, reg, settings_raw=INTRO_DEFAULTS)  # nothing else answers: the intro stays undecided
        for _ in range(3):
            pubs = {"emby-1": ready_publisher("emby_bridge")}
            out, _ = _run(ctx, media, pubs, probe=_probe(duration=S03E05_BLURAY_MS))
            assert out.outcome_key == FileOutcome.NO_MARKERS.value
        assert server.get_chapter_markers.call_count == 1
        rec = store.get_file(media)
        assert [c for c in store.get_evidence(rec.id) if c.source is Source.SERVER_MARKERS] == [
            Candidate(T.INTRO, 24_500, 113_900, Source.SERVER_MARKERS, origin="emby-1")
        ]

    @pytest.mark.parametrize(
        ("versions", "expected"),
        [
            # The path resolved to this file's own version item: its markers agree with IntroDB and decide.
            ("own", DecisionStatus.DECIDED),
            # Emby's fallback search returned another version's item: Emby lists this file as item 99.
            ("another", DecisionStatus.NO_EVIDENCE),
            # Several versions and none of them is this file: can't tell whose markers these are.
            ("unknown", DecisionStatus.NO_EVIDENCE),
        ],
    )
    def test_emby_markers_count_only_for_this_files_own_version(self, store, media, versions, expected):
        other = media.replace("Pilot", "Pilot - Extended")
        listed = {
            "own": [(other, "99"), (media, "item-emby-1")],
            "another": [(other, "item-emby-1"), (media, "99")],
            "unknown": [(other, "item-emby-1"), (other + ".bak", "98")],
        }[versions]
        reg = _registry(media, ServerType.EMBY)
        server = reg.get("emby-1")
        rows = [
            {"marker_type": "IntroStart", "start_ms": 24_500, "name": ""},
            {"marker_type": "IntroEnd", "start_ms": 113_900, "name": ""},
        ]
        server.get_chapters_and_versions.side_effect = None
        server.get_chapters_and_versions.return_value = (rows, listed)
        ctx = _ctx(store, reg, clients=_clients(introdb=IDB_S03E05_INTRO), settings_raw=INTRO_DEFAULTS)
        _run(ctx, media, {"emby-1": ready_publisher("emby_bridge")}, probe=_probe(duration=S03E05_BLURAY_MS))
        rec = store.get_file(media)
        decision = store.get_decisions(rec.id)[T.INTRO]
        assert decision.status is expected
        server.get_chapters_and_versions.assert_called_once_with("item-emby-1")
        stored = [c for c in store.get_evidence(rec.id) if c.source is Source.SERVER_MARKERS]
        if expected is DecisionStatus.DECIDED:
            assert store.get_markers(rec.id)[T.INTRO][0] == Marker(
                T.INTRO, 24_500, 114_105, ("introdb", "server_markers")
            )
            assert stored == [Candidate(T.INTRO, 24_500, 113_900, Source.SERVER_MARKERS, origin="emby-1")]
        else:
            # The other cut's markers never reach decide(): nothing is stored for them, and the read counts as one
            # that couldn't be done (asked again while the file still needs evidence).
            assert stored == []
            rows_stored = [r for r in store.evidence_rows(rec.id) if r.origin == "emby-1"]
            assert [(r.type, r.detail) for r in rows_stored] == [(None, pipeline_facts.UNUSABLE_SERVER_MARKERS_DETAIL)]
            assert decision.reason == "only IntroDB has the intro; an online answer needs a check against the file"

    @pytest.mark.parametrize(
        ("stype", "plugins", "source", "expected"),
        [
            (ServerType.JELLYFIN, ["Media Preview Bridge", "TheIntroDB"], Source.SERVER_MARKERS_IMPORTED, "review"),
            (ServerType.JELLYFIN, ["IntroDB"], Source.SERVER_MARKERS_IMPORTED, "review"),
            (ServerType.JELLYFIN, ["Intro Skipper"], Source.SERVER_MARKERS, "decided"),
            (ServerType.JELLYFIN, [], Source.SERVER_MARKERS, "decided"),
            (ServerType.JELLYFIN, None, None, "review"),
            (ServerType.JELLYFIN, ConnectionError("plugin list timed out"), None, "review"),
            (ServerType.EMBY, ["TheIntroDB"], Source.SERVER_MARKERS_IMPORTED, "review"),
            (ServerType.EMBY, ["Trakt"], Source.SERVER_MARKERS, "decided"),
            (ServerType.EMBY, [], Source.SERVER_MARKERS, "decided"),
            (ServerType.EMBY, None, None, "review"),
            (ServerType.EMBY, ConnectionError("plugin list timed out"), None, "review"),
        ],
        ids=[
            "jf-theintrodb",
            "jf-introdb",
            "jf-intro-skipper",
            "jf-none",
            "jf-unreadable",
            "jf-plugin-list-raises",
            "emby-theintrodb",
            "emby-other",
            "emby-none",
            "emby-unreadable",
            "emby-plugin-list-raises",
        ],
    )
    def test_markers_an_importer_plugin_wrote_count_with_the_crowd_source(
        self, store, media, stype, plugins, source, expected
    ):
        # An IntroDB answer and its copy on a server with an importer plugin are one source, not two.
        reg = _registry(media, ServerType.PLEX, stype)
        reg.configs_by_id[f"{stype.value}-1"].markers["enabled"] = False
        sid = f"{stype.value}-1"
        server = reg.get(sid)
        if stype is ServerType.JELLYFIN:
            server.get_media_segments.return_value = [
                {"Type": "Intro", "StartTicks": _ticks(24_046), "EndTicks": _ticks(114_105)}
            ]
        else:
            server.get_chapter_markers.return_value = [
                {"marker_type": "IntroStart", "start_ms": 24_046, "name": ""},
                {"marker_type": "IntroEnd", "start_ms": 114_105, "name": ""},
            ]
        if isinstance(plugins, Exception):
            server.get_plugin_names.side_effect = plugins
        else:
            server.get_plugin_names.return_value = plugins
        plex = ready_publisher()
        clients = _clients(introdb=IDB_S03E05_INTRO)
        out, _ = _run(
            _ctx(store, reg, clients=clients, settings_raw=INTRO_DEFAULTS),
            media,
            {"plex-1": plex},
            probe=_probe(duration=S03E05_BLURAY_MS),
        )
        rec = store.get_file(media)
        rows = [r for r in store.evidence_rows(rec.id) if r.origin == sid]
        if source is None:
            # The plugin list couldn't be read: the markers don't count, and the server is read again like an empty one.
            assert [(r.source, r.type, r.detail) for r in rows] == [
                (Source.SERVER_MARKERS, None, "Couldn't read this server's plugins, so its markers aren't used")
            ]
        else:
            imported = source is Source.SERVER_MARKERS_IMPORTED
            detail = (
                f"Markers on this server look imported from {plugins[-1]}; not a second opinion for that database"
                if imported
                else ""
            )
            assert [(r.source, r.type, r.start_ms, r.end_ms, r.detail) for r in rows] == [
                (source, T.INTRO, 24_046, 114_105, detail)
            ]
            assert store.evidence_version(rec.id, source, sid) == READER_VERSION
        if expected == "decided":
            assert plex.write.call_args.args[1] == [Marker(T.INTRO, 24_046, 114_105, ("introdb", "server_markers"))]
        else:
            plex.write.assert_not_called()
            assert out.outcome_key == FileOutcome.NO_MARKERS.value
            assert store.get_decisions(rec.id)[T.INTRO].status is DecisionStatus.NO_EVIDENCE
        server.get_plugin_names.assert_called_once_with()

    @pytest.mark.parametrize(
        ("plugins", "reason"),
        [
            # SkipDB and its copy are one source, and SkipDB alone never decides
            (
                ["SkipDB"],
                "only SkipDB and a server's imported marker have the intro; an online answer needs a check "
                "against the file",
            ),  # fmt: skip
            (["TheIntroDB"], "sources agree: skipdb, server_markers_imported"),
            (["AniSkip"], "sources agree: skipdb, server_markers_imported"),
            # importers of two databases: which one wrote the markers can't be told, so they count as IntroDB's copy
            (["SkipDB", "TheIntroDB"], "sources agree: skipdb, server_markers_imported"),
        ],
        ids=["skipdb-importer", "theintrodb-importer", "aniskip-importer", "two-databases"],
    )
    def test_a_skipdb_importers_copy_is_skipdb_again(self, store, media, plugins, reason):
        # Ruling 2026-09-16 (rule 8): an imported copy belongs to the group of the database it was imported from.
        reg = _registry(media, ServerType.PLEX, ServerType.JELLYFIN)
        reg.configs_by_id["jellyfin-1"].markers["enabled"] = False
        server = reg.get("jellyfin-1")
        server.get_media_segments.return_value = [
            {"Type": "Intro", "StartTicks": _ticks(24_046), "EndTicks": _ticks(114_105)}
        ]
        server.get_plugin_names.return_value = plugins
        plex = ready_publisher()
        skipdb = LookupResult("ok", (Candidate(T.INTRO, 24_046, 114_105, Source.SKIPDB),))
        out, _ = _run(
            _ctx(store, reg, clients=_clients(skipdb=skipdb), settings_raw=INTRO_DEFAULTS),
            media,
            {"plex-1": plex},
            probe=_probe(duration=S03E05_BLURAY_MS),
        )
        rec = store.get_file(media)
        copies = [c for c in store.get_evidence(rec.id) if c.source is Source.SERVER_MARKERS_IMPORTED]
        assert [c.origin for c in copies] == ["jellyfin-1"]
        assert store.get_decisions(rec.id)[T.INTRO].reason == reason
        if plugins == ["SkipDB"]:
            assert out.outcome_key == FileOutcome.NO_MARKERS.value
            assert store.get_decisions(rec.id)[T.INTRO].status is DecisionStatus.NO_EVIDENCE
            plex.write.assert_not_called()
        else:
            assert out.outcome_key == FileOutcome.PUBLISHED.value
            published = [Marker(T.INTRO, 24_046, 114_105, ("skipdb", "server_markers_imported"))]
            assert plex.write.call_args.args[1] == published

    def test_a_row_naming_one_of_two_importers_is_read_again_and_its_database_becomes_unknown(self, store, media):
        # Reader version 1 stored only the first importer plugin: ["SkipDB", "TheIntroDB"] read as a SkipDB copy, which
        # let IntroDB and that copy agree. Version 2 reads the server again; both names make the database unknown, so
        # the copy counts with IntroDB/TheIntroDB again and IntroDB needs another source.
        reg = _registry(media, ServerType.PLEX, ServerType.JELLYFIN)
        reg.configs_by_id["jellyfin-1"].markers["enabled"] = False
        server = reg.get("jellyfin-1")
        server.get_media_segments.return_value = [
            {"Type": "Intro", "StartTicks": _ticks(24_046), "EndTicks": _ticks(114_105)}
        ]
        server.get_plugin_names.return_value = ["SkipDB", "TheIntroDB"]
        rec = store_file(store, media, duration_ms=S03E05_BLURAY_MS)
        old = Candidate(T.INTRO, 24_046, 114_105, Source.SERVER_MARKERS, origin="jellyfin-1")
        store.replace_evidence(
            rec.id,
            Source.SERVER_MARKERS_IMPORTED,
            [old],
            origin="jellyfin-1",
            detail="Markers on this server look imported from SkipDB; not used as a second opinion",
            version=1,
            also_replaces=(Source.SERVER_MARKERS,),
        )
        assert [c.copied_from for c in store.get_evidence(rec.id)] == ["skipdb"]
        ctx = _ctx(store, reg, clients=_clients(introdb=IDB_S03E05_INTRO), settings_raw=INTRO_DEFAULTS)
        assert READER_VERSION > 1
        assert pipeline_facts.server_markers_due(ctx, rec, "jellyfin-1", first_read_only=False)
        plex = ready_publisher()

        out, _ = _run(ctx, media, {"plex-1": plex}, probe=_probe(duration=S03E05_BLURAY_MS))

        server.get_media_segments.assert_called()
        rows = [r for r in store.evidence_rows(rec.id) if r.origin == "jellyfin-1"]
        assert [(r.source, r.detail) for r in rows] == [
            (
                Source.SERVER_MARKERS_IMPORTED,
                "Markers on this server look imported from SkipDB, TheIntroDB; not a second opinion for that database",
            )
        ]
        assert store.evidence_version(rec.id, Source.SERVER_MARKERS_IMPORTED, "jellyfin-1") == READER_VERSION
        copies = [c for c in store.get_evidence(rec.id) if c.source is Source.SERVER_MARKERS_IMPORTED]
        assert [(c.start_ms, c.end_ms, c.copied_from) for c in copies] == [(24_046, 114_105, "")]
        plex.write.assert_not_called()
        assert out.outcome_key == FileOutcome.NO_MARKERS.value
        assert store.get_decisions(rec.id)[T.INTRO].status is DecisionStatus.NO_EVIDENCE
        assert store.get_decisions(rec.id)[T.INTRO].reason == (
            "only IntroDB and a server's imported marker have the intro; an online answer needs a check against the file"
        )

    def test_markers_stored_before_the_plugin_check_are_dropped_when_the_plugins_cant_be_read(self, store, media):
        # A store from before this check holds the copy as independent server markers; they must not keep counting.
        reg = _registry(media, ServerType.PLEX, ServerType.JELLYFIN)
        reg.configs_by_id["jellyfin-1"].markers["enabled"] = False
        server = reg.get("jellyfin-1")
        server.get_media_segments.return_value = [
            {"Type": "Intro", "StartTicks": _ticks(24_046), "EndTicks": _ticks(114_105)}
        ]
        server.get_plugin_names.return_value = None
        rec = store_file(store, media, duration_ms=S03E05_BLURAY_MS)
        old = Candidate(T.INTRO, 24_046, 114_105, Source.SERVER_MARKERS, origin="jellyfin-1")
        store.replace_evidence(rec.id, Source.SERVER_MARKERS, [old], origin="jellyfin-1")  # no reader version yet
        plex = ready_publisher()
        clients = _clients(introdb=IDB_S03E05_INTRO)
        out, _ = _run(
            _ctx(store, reg, clients=clients, settings_raw=INTRO_DEFAULTS),
            media,
            {"plex-1": plex},
            probe=_probe(duration=S03E05_BLURAY_MS),
        )
        assert [c for c in store.get_evidence(rec.id) if c.origin == "jellyfin-1"] == []
        plex.write.assert_not_called()
        assert out.outcome_key == FileOutcome.NO_MARKERS.value
        decision = store.get_decisions(rec.id)[T.INTRO]
        assert (decision.status, decision.reason) == (
            DecisionStatus.NO_EVIDENCE,
            "only IntroDB has the intro; an online answer needs a check against the file",
        )

    @pytest.mark.parametrize("server_markers_on", [True, False], ids=["server-markers-on", "server-markers-off"])
    def test_an_imported_copy_still_confirms_a_source_outside_the_crowd(self, store, media, server_markers_on):
        # A copy of crowd data is still a second opinion for SkipDB (a different group); it follows the server-markers
        # switch like any marker already on a server.
        reg = _registry(media, ServerType.PLEX, ServerType.JELLYFIN)
        reg.configs_by_id["jellyfin-1"].markers["enabled"] = False
        server = reg.get("jellyfin-1")
        server.get_media_segments.return_value = [
            {"Type": "Intro", "StartTicks": _ticks(24_046), "EndTicks": _ticks(114_105)}
        ]
        server.get_plugin_names.return_value = ["TheIntroDB"]
        clients = _clients(skipdb=LookupResult("ok", (Candidate(T.INTRO, 25_000, 113_000, Source.SKIPDB),)))
        order = ("chapters", "theintrodb", "introdb", "skipdb", "season_audio", "credits_text", "server_markers")
        sources = [{"id": sid, "enabled": server_markers_on if sid == "server_markers" else True} for sid in order]
        raw = {"sources": sources, **INTRO_DEFAULTS}
        plex = ready_publisher()
        out, _ = _run(
            _ctx(store, reg, clients=clients, settings_raw=raw),
            media,
            {"plex-1": plex},
            probe=_probe(duration=S03E05_BLURAY_MS),
        )
        # SkipDB never decides alone: with the copy counted the two agree and publish; without it
        # SkipDB waits for a second source.
        if server_markers_on:
            published = [Marker(T.INTRO, 25_000, 113_000, ("skipdb", "server_markers_imported"))]
            assert plex.write.call_args.args[1] == published
            assert out.outcome_key == FileOutcome.PUBLISHED.value
        else:
            plex.write.assert_not_called()
            assert out.outcome_key == FileOutcome.NO_MARKERS.value
            decision = store.get_decisions(store.get_file(media).id)[T.INTRO]
            assert (decision.status, decision.reason) == (
                DecisionStatus.NO_EVIDENCE,
                "only SkipDB has the intro; an online answer needs a check against the file",
            )

    def test_a_server_with_no_markers_is_not_asked_for_its_plugins(self, store, media):
        reg = _registry(media, ServerType.JELLYFIN)
        _run(_ctx(store, reg), media, {"jellyfin-1": ready_publisher("jellyfin_bridge")})
        reg.get("jellyfin-1").get_media_segments.assert_called_once_with("item-jellyfin-1")
        reg.get("jellyfin-1").get_plugin_names.assert_not_called()

    def test_plugins_are_asked_once_per_server_per_job(self, store, media):
        other = another_episode(media)
        reg = _registry(media, ServerType.JELLYFIN)
        server = reg.get("jellyfin-1")
        server.get_media_segments.return_value = [
            {"Type": "Intro", "StartTicks": _ticks(24_046), "EndTicks": _ticks(114_105)}
        ]
        server.get_plugin_names.return_value = ["TheIntroDB"]
        pubs = {"jellyfin-1": ready_publisher("jellyfin_bridge")}
        ctx = _ctx(store, reg, settings_raw=INTRO_DEFAULTS)
        for path in (media, other):
            _run(ctx, path, pubs, probe=_probe(duration=S03E05_BLURAY_MS))
        assert server.get_plugin_names.call_count == 1
        third = another_episode(media, 3)
        _run(_ctx(store, reg, settings_raw=INTRO_DEFAULTS), third, pubs, probe=_probe(duration=S03E05_BLURAY_MS))
        assert server.get_plugin_names.call_count == 2  # the next job asks again

    def test_plugins_are_fetched_once_when_many_checks_start_together(self, store, media):
        reg = _registry(media, ServerType.JELLYFIN)
        server = reg.get("jellyfin-1")
        ctx = _ctx(store, reg)
        started, release = threading.Barrier(4), threading.Event()

        def slow_plugins():
            release.wait(timeout=5)
            return ["TheIntroDB"]

        server.get_plugin_names.side_effect = slow_plugins
        owner = pipeline_facts.Owning(server, reg.get_config("jellyfin-1"), ())
        answers = []

        def ask():
            started.wait(timeout=5)
            answers.append(pipeline_facts._importer_plugin(ctx, owner))

        threads = [threading.Thread(target=ask) for _ in range(4)]
        for t in threads:
            t.start()
        time.sleep(0.05)
        release.set()
        for t in threads:
            t.join(timeout=5)
        assert answers == [(True, "TheIntroDB")] * 4
        assert server.get_plugin_names.call_count == 1

    def test_an_importer_plugin_installed_later_replaces_the_earlier_answer(self, clocked_store, media):
        store, clock = clocked_store
        reg = _registry(media, ServerType.JELLYFIN)
        server = reg.get("jellyfin-1")
        pubs = {"jellyfin-1": ready_publisher("jellyfin_bridge")}
        _run(_ctx(store, reg, settings_raw=INTRO_DEFAULTS, now=clock), media, pubs)
        clock.now += timedelta(days=2)
        server.get_media_segments.return_value = [
            {"Type": "Intro", "StartTicks": _ticks(24_046), "EndTicks": _ticks(114_105)}
        ]
        server.get_plugin_names.return_value = ["TheIntroDB"]
        _run(_ctx(store, reg, settings_raw=INTRO_DEFAULTS, now=clock), media, pubs)
        rows = [(r.source, r.type) for r in store.evidence_rows(store.get_file(media).id) if r.origin == "jellyfin-1"]
        assert rows == [(Source.SERVER_MARKERS_IMPORTED, T.INTRO)]
